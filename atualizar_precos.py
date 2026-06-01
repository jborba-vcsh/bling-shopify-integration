# Script para atualizar preços de produtos no Bling via API V3
# Lê o CSV "novos_precos_bling.csv", agrupa por código base (sem tamanho),
# e tenta atualizar os tamanhos 33 a 42 para cada produto base.
# Cada tamanho é um produto independente no Bling (ex: S5430001-33).
# Tamanhos não cadastrados são ignorados silenciosamente.

import dotenv
import json
import os
import logging
import pandas as pd
import requests
import cloudscraper
import time as t
from google.cloud import secretmanager

# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

dotenv.load_dotenv()

SECRET_ID = os.getenv('GCP_BLING_SECRET')
PROJECT_ID = os.getenv('GCP_PROJECT_ID')

base_url = 'https://www.bling.com.br/Api/v3'
REQUEST_TIMEOUT = (10, 30)

CSV_PATH = os.path.join(os.path.dirname(__file__), 'novos_precos_bling.csv')

# Faixa de tamanhos a tentar para cada produto base
TAMANHOS = range(33, 43)  # 33 ao 42 inclusive

# ---------------------------------------------------------------------------
# Sessão e autenticação (igual ao contas_pagar.py)
# ---------------------------------------------------------------------------

def criar_session():
    return cloudscraper.create_scraper(
        browser={'browser': 'chrome', 'platform': 'windows', 'desktop': True},
    )


session = criar_session()


def pegar_tokens(secret_id, project_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(name=name)
    token_json = response.payload.data.decode("UTF-8")
    return json.loads(token_json)


def refresh_access_token():
    global ACCESS_TOKEN, REFRESH_TOKEN

    token_antigo = ACCESS_TOKEN
    tokens_data = pegar_tokens(SECRET_ID, PROJECT_ID)
    novo_token = tokens_data.get("access_token", "")

    if novo_token and novo_token != token_antigo:
        ACCESS_TOKEN = novo_token
        REFRESH_TOKEN = tokens_data.get("refresh_token", REFRESH_TOKEN)
        logger.info("Token recarregado do Secret Manager (renovado externamente)")
        return

    client_id = tokens_data.get("client_id", os.getenv("BLING_CLIENT_ID", ""))
    client_secret = tokens_data.get("client_secret", os.getenv("BLING_CLIENT_SECRET", ""))
    refresh_token = tokens_data.get("refresh_token", REFRESH_TOKEN)

    if client_id and client_secret:
        from base64 import b64encode
        credentials = b64encode(f"{client_id}:{client_secret}".encode()).decode()

        r = session.post(
            "https://www.bling.com.br/Api/v3/oauth/token",
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            timeout=REQUEST_TIMEOUT,
        )

        if r.status_code == 200:
            new_tokens = r.json()
            ACCESS_TOKEN = new_tokens["access_token"]
            REFRESH_TOKEN = new_tokens["refresh_token"]
            _salvar_tokens_no_secret(new_tokens, tokens_data)
            logger.info("Token renovado via OAuth com sucesso")
            return
        else:
            logger.warning(f"OAuth refresh falhou ({r.status_code}), aguardando renovação externa...")
    else:
        logger.warning("client_id/client_secret ausentes — aguardando renovação externa...")

    # Aguardar renovação externa no Secret Manager
    for tentativa in range(1, 11):
        logger.info(f"  Aguardando novo token no Secret Manager ({tentativa}/10)...")
        t.sleep(30)
        tokens_data = pegar_tokens(SECRET_ID, PROJECT_ID)
        novo_token = tokens_data.get("access_token", "")
        if novo_token and novo_token != token_antigo:
            ACCESS_TOKEN = novo_token
            REFRESH_TOKEN = tokens_data.get("refresh_token", REFRESH_TOKEN)
            logger.info(f"Token recarregado após {tentativa} tentativa(s)")
            return

    raise RuntimeError("Impossível obter novo token após múltiplas tentativas")


def _salvar_tokens_no_secret(new_tokens, old_data):
    old_data["access_token"] = new_tokens["access_token"]
    old_data["refresh_token"] = new_tokens["refresh_token"]
    client = secretmanager.SecretManagerServiceClient()
    parent = f"projects/{PROJECT_ID}/secrets/{SECRET_ID}"
    payload = json.dumps(old_data).encode("UTF-8")
    client.add_secret_version(request={"parent": parent, "payload": {"data": payload}})
    logger.info("Novos tokens salvos no Secret Manager")


tokens = pegar_tokens(SECRET_ID, PROJECT_ID)
ACCESS_TOKEN = tokens["access_token"]
REFRESH_TOKEN = tokens["refresh_token"]

# ---------------------------------------------------------------------------
# Helpers HTTP com retry automático
# ---------------------------------------------------------------------------

def _fazer_get(url, params=None):
    """GET com retry para 429, 401 e 403."""
    global ACCESS_TOKEN
    retry_delay = 3
    while True:
        headers = {
            'Authorization': f'Bearer {ACCESS_TOKEN}',
            'accept': 'application/json',
        }
        try:
            r = session.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            logger.warning(f"Erro de conexão GET {url}: {e}. Retentando em {retry_delay}s...")
            t.sleep(retry_delay)
            continue

        if r.status_code == 429:
            logger.warning(f"429 Rate Limit — aguardando {retry_delay}s...")
            t.sleep(retry_delay)
            continue
        if r.status_code == 401:
            logger.warning("401 — renovando token...")
            refresh_access_token()
            continue
        if r.status_code == 403:
            logger.warning(f"403 Cloudflare — aguardando {retry_delay}s...")
            t.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
            continue
        return r


def _fazer_patch(url, payload):
    """PATCH parcial com retry para 429, 401 e 403."""
    global ACCESS_TOKEN
    retry_delay = 3
    while True:
        headers = {
            'Authorization': f'Bearer {ACCESS_TOKEN}',
            'Content-Type': 'application/json',
            'accept': 'application/json',
        }
        try:
            r = session.patch(url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            logger.warning(f"Erro de conexão PATCH {url}: {e}. Retentando em {retry_delay}s...")
            t.sleep(retry_delay)
            continue

        if r.status_code == 429:
            logger.warning(f"429 Rate Limit — aguardando {retry_delay}s...")
            t.sleep(retry_delay)
            continue
        if r.status_code == 401:
            logger.warning("401 — renovando token...")
            refresh_access_token()
            continue
        if r.status_code == 403:
            logger.warning(f"403 Cloudflare — aguardando {retry_delay}s...")
            t.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
            continue
        return r

# ---------------------------------------------------------------------------
# Funções de negócio
# ---------------------------------------------------------------------------

def buscar_produto_por_codigo(codigo):
    """Busca produto pelo código exato. Retorna o primeiro resultado ou None."""
    r = _fazer_get(f'{base_url}/produtos', params={'codigo': codigo, 'limite': 10})
    if r.status_code == 200:
        dados = r.json().get('data', [])
        return dados[0] if dados else None
    if r.status_code == 404:
        return None
    logger.error(f"Erro ao buscar produto '{codigo}': HTTP {r.status_code} — {r.text[:300]}")
    return None


def atualizar_preco(id_produto, codigo_produto, novo_preco):
    """Atualiza apenas o preço de um produto via PATCH parcial."""
    r = _fazer_patch(f'{base_url}/produtos/{id_produto}', {'preco': float(novo_preco)})
    if r.status_code in (200, 204):
        logger.info(f"    ✓ {codigo_produto} (ID {id_produto}) → R$ {novo_preco:.2f}")
        return True
    logger.error(f"    ✗ {codigo_produto} (ID {id_produto}): HTTP {r.status_code} — {r.text[:300]}")
    return False

# ---------------------------------------------------------------------------
# Processamento principal
# ---------------------------------------------------------------------------

def carregar_csv(caminho):
    """Lê o CSV e retorna dict {codigo_base: preco}."""
    df = pd.read_csv(caminho)
    df.columns = ['codigo', 'novo_preco']
    df['codigo_base'] = df['codigo'].str.split('-').str[0].str.strip()
    df['novo_preco'] = pd.to_numeric(df['novo_preco'], errors='coerce')

    # Todos os tamanhos do mesmo produto têm o mesmo preço — pegar o primeiro
    precos = df.groupby('codigo_base')['novo_preco'].first().to_dict()
    logger.info(f"CSV carregado: {len(precos)} produto(s) base com novos preços")
    return precos


def processar():
    precos_por_base = carregar_csv(CSV_PATH)

    resultados = {
        'sucesso': [],
        'erro': [],
        'nao_encontrado': [],
    }

    total = len(precos_por_base)
    for idx, (codigo_base, novo_preco) in enumerate(precos_por_base.items(), 1):
        logger.info(f"\n[{idx}/{total}] {codigo_base} → R$ {novo_preco:.2f}")

        encontrados = 0
        for tamanho in TAMANHOS:
            codigo_completo = f"{codigo_base}-{tamanho}"

            produto = buscar_produto_por_codigo(codigo_completo)
            t.sleep(0.3)

            if produto is None:
                # Tamanho não cadastrado — ignorar silenciosamente
                logger.debug(f"  {codigo_completo}: não encontrado, ignorando")
                resultados['nao_encontrado'].append(codigo_completo)
                continue

            encontrados += 1
            id_produto = produto['id']
            ok = atualizar_preco(id_produto, codigo_completo, novo_preco)
            t.sleep(0.3)

            if ok:
                resultados['sucesso'].append(codigo_completo)
            else:
                resultados['erro'].append(codigo_completo)

        if encontrados == 0:
            logger.warning(f"  Nenhum tamanho encontrado para '{codigo_base}'")

    # ---------------------------------------------------------------------------
    # Resumo final
    # ---------------------------------------------------------------------------
    logger.info("\n" + "=" * 60)
    logger.info("RESUMO FINAL")
    logger.info("=" * 60)
    logger.info(f"  Atualizados com sucesso : {len(resultados['sucesso'])}")
    logger.info(f"  Com erro de atualização : {len(resultados['erro'])}")
    logger.info(f"  Tamanhos não encontrados: {len(resultados['nao_encontrado'])}")

    if resultados['erro']:
        logger.warning(f"  Erros: {resultados['erro']}")

    return resultados


if __name__ == '__main__':
    processar()

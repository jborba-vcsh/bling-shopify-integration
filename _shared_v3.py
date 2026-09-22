# -*- coding: utf-8 -*-
"""
Módulo compartilhado para integração Shopify → Bling (v3)
Importado por shopify_ecommerce_bling_v3.py, shopify_iglu_bling_v3.py e retry_pedidos_falhos.py

Uso local (testes): crie um arquivo .env na mesma pasta com SHOPIFY e, opcionalmente,
BLING_ACCESS_TOKEN. Veja .env.example para o formato.
"""

import os
import json
import re
import time as t
import datetime as dt
import uuid
import requests
import pandas as pd
from typing import Optional
from zoneinfo import ZoneInfo
from google.cloud import secretmanager, bigquery
from dotenv import load_dotenv

# Carrega .env se existir (transparente em produção — variáveis já vêm do Cloud Run env)
load_dotenv()

# ============================================
# CONSTANTES
# ============================================
PROJECT_ID = os.getenv('GCP_PROJECT_ID', 'ninth-expanse-285514')
LOJA_ID = '203378015'
BASE_URL_BLING = 'https://api.bling.com.br/Api/v3'
SAO_PAULO_TZ = ZoneInfo('America/Sao_Paulo')

CORREIOS_PAC_CONTATO_ID   = 18137860961
CORREIOS_SEDEX_CONTATO_ID = 18137862858
GOL_CONTATO_ID            = 3001632100
AZUL_CONTATO_ID           = 10776049350
JADLOG_CONTATO_ID         = 2458396396

BLING_MAX_RETRIES    = 5
BLING_BASE_DELAY     = 1.0
BLING_MAX_DELAY      = 30.0
BLING_REQUEST_DELAY  = 0.4

BQ_PROJECT           = 'ninth-expanse-285514'
BQ_DATASET           = 'bling_v3'
BQ_TABLE_INTEGRADOS  = f'`{BQ_PROJECT}.{BQ_DATASET}.pedidos_integrados`'
BQ_TABLE_FALHOS      = f'`{BQ_PROJECT}.{BQ_DATASET}.pedidos_falhos`'

# ============================================
# ESTADO GLOBAL (inicializado em main())
# ============================================
_bq_client: Optional[bigquery.Client] = None
_bling_token: Optional[str] = None
_discord_webhook: Optional[str] = None
_run_falhos: list = []   # acumula (shopify_name, tipo_erro) durante a execução


def get_bq_client() -> bigquery.Client:
    global _bq_client
    if _bq_client is None:
        _bq_client = bigquery.Client(project=PROJECT_ID)
    return _bq_client


# ============================================
# GERENCIAMENTO DE CREDENCIAIS
# ============================================

def get_secret(secret_id: str, project_id: str = 'ninth-expanse-285514') -> Optional[str]:
    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
        resp = client.access_secret_version(request={"name": name})
        return resp.payload.data.decode('UTF-8')
    except Exception as e:
        print(f"[WARN] Secret Manager '{secret_id}': {e}")
        return None


def get_bling_token() -> Optional[str]:
    """
    Ordem de prioridade:
    1. Variável de ambiente BLING_ACCESS_TOKEN (override direto, raramente usado)
    2. Secret Manager — nome do secret via GCP_BLING_SECRET (padrão: 'bling-tokens')
    """
    override = os.getenv('BLING_ACCESS_TOKEN')
    if override:
        print("🔑 Token Bling: variável de ambiente local")
        return override

    secret_name = os.getenv('GCP_BLING_SECRET', 'bling-tokens')
    print(f"🔑 Buscando token Bling no Secret Manager (secret: {secret_name})...")
    raw = get_secret(secret_name)
    if not raw:
        print("❌ Secret 'bling-tokens' não encontrado")
        return None
    try:
        token = json.loads(raw).get("access_token")
        if token:
            preview = f"{token[:10]}...{token[-10:]}" if len(token) > 20 else token
            print(f"✅ Token Bling obtido: {preview}")
        return token
    except json.JSONDecodeError as e:
        print(f"❌ Erro ao parsear bling-tokens: {e}")
        return None


def set_bling_token(token: str):
    global _bling_token
    _bling_token = token


def bling_headers() -> dict:
    return {'Authorization': f'Bearer {_bling_token}'}


def _renovar_bling_token() -> bool:
    """Tenta renovar o token Bling. Retorna True se conseguiu."""
    novo = get_bling_token()
    if novo:
        set_bling_token(novo)
        return True
    return False


def get_shopify_credentials() -> tuple:
    """
    Retorna (access_token, domain, graphql_url).
    Busca em:  env SHOPIFY  →  Secret Manager 'shopify'
    """
    raw = os.getenv('SHOPIFY') or get_secret('shopify')
    if not raw:
        raise ValueError("Credenciais Shopify não encontradas (env SHOPIFY ou secret 'shopify')")
    dados = json.loads(raw)
    token  = dados.get('SHOPIFY_BR_ACCESS_TOKEN')
    domain = dados.get('SHOPIFY_BR_DOMAIN')
    url    = f'https://{domain}.myshopify.com/admin/api/2025-07/graphql.json' if domain else None
    return token, domain, url


def init_discord():
    global _discord_webhook
    raw = os.getenv('DISCORD_WEBHOOK_URL') or get_secret('DISCORD_WEBHOOK_URL')
    _discord_webhook = raw.strip('\ufeff').strip() if raw else None


def enviar_discord(msg: str):
    if not _discord_webhook or _discord_webhook in ('None', ''):
        return
    try:
        r = requests.post(_discord_webhook, json={"content": msg[:2000]}, timeout=10)
        if r.status_code not in (200, 204):
            print(f"⚠️  Discord HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"[WARN] Discord: {e}")


# ============================================
# NORMALIZAÇÃO DE DADOS
# ============================================

def limpar_documento(documento) -> str:
    if not documento:
        return ''
    return re.sub(r'\D', '', str(documento))


def validar_cpf_cnpj(documento) -> bool:
    if not documento:
        return False
    doc = limpar_documento(documento)
    if len(doc) == 11:
        if doc == doc[0] * 11:
            return False
        soma = sum(int(doc[i]) * (10 - i) for i in range(9))
        d1 = (soma * 10 % 11) % 10
        if int(doc[9]) != d1:
            return False
        soma = sum(int(doc[i]) * (11 - i) for i in range(10))
        d2 = (soma * 10 % 11) % 10
        return int(doc[10]) == d2
    elif len(doc) == 14:
        if doc == doc[0] * 14:
            return False
        m1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
        soma = sum(int(doc[i]) * m1[i] for i in range(12))
        d1 = (soma % 11); d1 = 0 if d1 < 2 else 11 - d1
        if int(doc[12]) != d1:
            return False
        m2 = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
        soma = sum(int(doc[i]) * m2[i] for i in range(13))
        d2 = (soma % 11); d2 = 0 if d2 < 2 else 11 - d2
        return int(doc[13]) == d2
    return False


def normalizar_telefone(telefone) -> Optional[str]:
    if not telefone:
        return None
    raw = str(telefone).strip()
    # Descarta números com código de país estrangeiro (ex: +33, +1, +44...)
    # Aceita apenas +55 (Brasil) ou números sem código de país explícito.
    if raw.startswith('+') and not raw.startswith('+55'):
        print(f"   ⚠️  Telefone estrangeiro descartado: {telefone}")
        return None
    digitos = ''.join(filter(str.isdigit, raw))
    if len(digitos) >= 13 and digitos.startswith('55'):
        digitos = digitos[2:]
    elif len(digitos) == 12:
        if digitos.startswith('55') and digitos[2] in '01':
            digitos = digitos[2:]
        elif digitos.startswith('0'):
            digitos = digitos[1:]
    if len(digitos) == 12 and digitos.startswith('0'):
        digitos = digitos[1:]
    if not (10 <= len(digitos) <= 11):
        print(f"   ⚠️  Telefone inválido: {telefone} → {digitos} ({len(digitos)} dígitos)")
        return None
    return digitos


def _buscar_viacep(cep) -> Optional[dict]:
    """Retorna dict ViaCEP com localidade e uf, ou None se falhar."""
    if not cep:
        return None
    try:
        cep_limpo = ''.join(filter(str.isdigit, str(cep)))
        if len(cep_limpo) != 8:
            return None
        r = requests.get(f"https://viacep.com.br/ws/{cep_limpo}/json/", timeout=5)
        if r.status_code == 200:
            dados = r.json()
            if not dados.get('erro'):
                return dados
    except Exception as e:
        print(f"   ⚠️  ViaCEP {cep}: {e}")
    return None


def buscar_cidade_por_cep(cep) -> Optional[str]:
    dados = _buscar_viacep(cep)
    return dados.get('localidade') if dados else None


def buscar_uf_por_cep(cep) -> Optional[str]:
    dados = _buscar_viacep(cep)
    return dados.get('uf') if dados else None


def normalizar_cidade(cidade, cep=None) -> Optional[str]:
    if not cidade:
        return buscar_cidade_por_cep(cep) if cep else None
    limpa = cidade.strip()
    limpa = re.sub(r'\.(\s)', r'\1', limpa)
    limpa = re.sub(r'\.\s*$', '', limpa)
    limpa = re.sub(r'\s+', ' ', limpa).strip()
    invalidas = ['engordadouro', 'vila', 'centro', 'jardim', 'parque', 'conjunto']
    if (limpa.isdigit() or len(limpa) < 3 or limpa.lower() in invalidas) and cep:
        corrigida = buscar_cidade_por_cep(cep)
        if corrigida:
            print(f"   ℹ️  Cidade corrigida via CEP: '{limpa}' → '{corrigida}'")
            return corrigida
    return limpa


_UF_NOME_PARA_SIGLA: dict = {
    'acre': 'AC', 'alagoas': 'AL', 'amapa': 'AP', 'amazonas': 'AM',
    'bahia': 'BA', 'ceara': 'CE', 'distrito federal': 'DF', 'espirito santo': 'ES',
    'goias': 'GO', 'maranhao': 'MA', 'mato grosso do sul': 'MS', 'mato grosso': 'MT',
    'minas gerais': 'MG', 'para': 'PA', 'paraiba': 'PB', 'parana': 'PR',
    'pernambuco': 'PE', 'piaui': 'PI', 'rio de janeiro': 'RJ',
    'rio grande do norte': 'RN', 'rio grande do sul': 'RS', 'rondonia': 'RO',
    'roraima': 'RR', 'santa catarina': 'SC', 'sao paulo': 'SP', 'sergipe': 'SE',
    'tocantins': 'TO',
}

def normalizar_uf(uf: str) -> str:
    """Converte nome completo do estado para sigla de 2 letras.
    Já em sigla → retorna uppercase. Desconhecido → retorna como veio."""
    if not uf:
        return ''
    s = uf.strip()
    if len(s) == 2:
        return s.upper()
    import unicodedata
    s_norm = unicodedata.normalize('NFD', s.lower())
    s_ascii = ''.join(c for c in s_norm if unicodedata.category(c) != 'Mn')
    sigla = _UF_NOME_PARA_SIGLA.get(s_ascii)
    if sigla:
        return sigla
    print(f"   ⚠️  UF desconhecida: '{uf}' — enviando como está")
    return s


def pegar_descontos(desconto: float) -> dict:
    return {"valor": round(float(desconto), 2), "unidade": "REAL"}


def split_endereco_rua(endereco_completo: str) -> tuple:
    """Separa 'Rua Exemplo, 123' em ('Rua Exemplo', '123')."""
    if not endereco_completo or not endereco_completo.strip():
        return ('', '')
    s = endereco_completo.strip()
    if ',' in s:
        partes = s.split(',', 1)
        return (partes[0].strip(), partes[1].strip())
    return (s, '')


def calcular_data_prevista() -> str:
    hoje = dt.date.today() + dt.timedelta(days=2)
    if hoje.weekday() == 5:
        hoje += dt.timedelta(days=2)
    elif hoje.weekday() == 6:
        hoje += dt.timedelta(days=1)
    data_prev = hoje + dt.timedelta(days=8)
    if data_prev.weekday() == 5:
        data_prev += dt.timedelta(days=2)
    elif data_prev.weekday() == 6:
        data_prev += dt.timedelta(days=1)
    return data_prev.strftime("%Y-%m-%d")


# ============================================
# BIGQUERY — DEDUPLICAÇÃO E AUDITORIA
# ============================================

def check_bq_integrado(numero_loja: str, loja_id: str) -> bool:
    """Verifica se o pedido já está registrado em pedidos_integrados."""
    bq = get_bq_client()
    query = f"""
    SELECT COUNT(1) AS cnt
    FROM {BQ_TABLE_INTEGRADOS}
    WHERE numero_loja = @numero_loja
      AND loja_id     = @loja_id
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("numero_loja", "STRING", str(numero_loja)),
        bigquery.ScalarQueryParameter("loja_id",     "STRING", str(loja_id)),
    ])
    try:
        rows = list(bq.query(query, job_config=job_config).result())
        return rows[0].cnt > 0
    except Exception as e:
        print(f"   ⚠️  Erro BQ check (assumindo NÃO integrado): {e}")
        return False


def register_integrado(numero_loja: str, bling_pedido_id: str, shopify_order_name: str,
                       loja_id: str, script_origem: str, customer_email: str = ''):
    """Registra pedido integrado com sucesso. Tenta 3x em caso de falha."""
    bq = get_bq_client()
    query = f"""
    INSERT INTO {BQ_TABLE_INTEGRADOS}
    (numero_loja, bling_pedido_id, shopify_order_name, loja_id, script_origem, customer_email, data_integracao)
    VALUES (@numero_loja, @bling_pedido_id, @shopify_order_name, @loja_id, @script_origem, @customer_email, CURRENT_TIMESTAMP())
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("numero_loja",         "STRING", str(numero_loja)),
        bigquery.ScalarQueryParameter("bling_pedido_id",     "STRING", str(bling_pedido_id)),
        bigquery.ScalarQueryParameter("shopify_order_name",  "STRING", str(shopify_order_name)),
        bigquery.ScalarQueryParameter("loja_id",             "STRING", str(loja_id)),
        bigquery.ScalarQueryParameter("script_origem",       "STRING", str(script_origem)),
        bigquery.ScalarQueryParameter("customer_email",      "STRING", str(customer_email or '')),
    ])
    for tentativa in range(3):
        try:
            bq.query(query, job_config=job_config).result()
            print(f"   📝 BQ integrados: {numero_loja} → Bling {bling_pedido_id}")
            return
        except Exception as e:
            if tentativa < 2:
                print(f"   ⚠️  BQ write falhou (tentativa {tentativa+1}/3): {e}")
                t.sleep(2)
            else:
                print(f"   ❌ BQ write falhou definitivamente para {numero_loja}: {e}")


def register_falho(numero_loja: str, shopify_order_name: str, shopify_order_id: str,
                   loja_id: str, script_origem: str, customer_email: str,
                   customer_name: str, erro_mensagem: str, erro_status_code: int) -> bool:
    """
    Registra/atualiza pedido que falhou ao integrar em pedidos_falhos.
    Se já existir entrada PENDENTE para o pedido, incrementa tentativas.
    Retorna True se foi uma inserção nova (primeira falha), False se foi atualização.
    """
    bq = get_bq_client()

    # Verifica se já existe entrada pendente
    check_q = f"""
    SELECT id FROM {BQ_TABLE_FALHOS}
    WHERE numero_loja = @numero_loja AND loja_id = @loja_id AND status = 'PENDENTE'
    LIMIT 1
    """
    check_cfg = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("numero_loja", "STRING", str(numero_loja)),
        bigquery.ScalarQueryParameter("loja_id",     "STRING", str(loja_id)),
    ])
    try:
        existing = list(bq.query(check_q, job_config=check_cfg).result())
    except Exception as e:
        print(f"   ⚠️  Erro ao verificar pedidos_falhos: {e}")
        existing = []

    if existing:
        row_id = existing[0].id
        upd_q = f"""
        UPDATE {BQ_TABLE_FALHOS}
        SET tentativas           = tentativas + 1,
            data_ultima_tentativa = CURRENT_TIMESTAMP(),
            erro_mensagem        = @erro_mensagem,
            erro_status_code     = @erro_status_code
        WHERE id = @id
        """
        upd_cfg = bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("id",               "STRING", row_id),
            bigquery.ScalarQueryParameter("erro_mensagem",    "STRING", str(erro_mensagem)[:500]),
            bigquery.ScalarQueryParameter("erro_status_code", "INT64",  int(erro_status_code or 0)),
        ])
        try:
            bq.query(upd_q, job_config=upd_cfg).result()
            print(f"   ♻️  Falho atualizado: {numero_loja} (tentativas++)")
        except Exception as e:
            print(f"   ⚠️  Erro ao atualizar pedidos_falhos: {e}")
        return False
    else:
        ins_q = f"""
        INSERT INTO {BQ_TABLE_FALHOS}
        (id, numero_loja, shopify_order_name, shopify_order_id, loja_id, script_origem,
         customer_email, customer_name, erro_mensagem, erro_status_code,
         tentativas, data_primeira_falha, data_ultima_tentativa, status)
        VALUES
        (@id, @numero_loja, @shopify_order_name, @shopify_order_id, @loja_id, @script_origem,
         @customer_email, @customer_name, @erro_mensagem, @erro_status_code,
         1, CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), 'PENDENTE')
        """
        ins_cfg = bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("id",                 "STRING", str(uuid.uuid4())),
            bigquery.ScalarQueryParameter("numero_loja",        "STRING", str(numero_loja)),
            bigquery.ScalarQueryParameter("shopify_order_name", "STRING", str(shopify_order_name)),
            bigquery.ScalarQueryParameter("shopify_order_id",   "STRING", str(shopify_order_id)),
            bigquery.ScalarQueryParameter("loja_id",            "STRING", str(loja_id)),
            bigquery.ScalarQueryParameter("script_origem",      "STRING", str(script_origem)),
            bigquery.ScalarQueryParameter("customer_email",     "STRING", str(customer_email or '')),
            bigquery.ScalarQueryParameter("customer_name",      "STRING", str(customer_name or '')),
            bigquery.ScalarQueryParameter("erro_mensagem",      "STRING", str(erro_mensagem)[:500]),
            bigquery.ScalarQueryParameter("erro_status_code",   "INT64",  int(erro_status_code or 0)),
        ])
        try:
            bq.query(ins_q, job_config=ins_cfg).result()
            print(f"   ❌ Falho registrado: {numero_loja} | {str(erro_mensagem)[:80]}")
            return True
        except Exception as e:
            print(f"   ⚠️  Erro ao inserir pedidos_falhos: {e}")
            return False


def resolve_falho(numero_loja: str, loja_id: str, resolucao: str = ''):
    """Marca pedido falho como RESOLVIDO."""
    bq = get_bq_client()
    query = f"""
    UPDATE {BQ_TABLE_FALHOS}
    SET status                = 'RESOLVIDO',
        data_ultima_tentativa = CURRENT_TIMESTAMP(),
        resolucao             = @resolucao
    WHERE numero_loja = @numero_loja AND loja_id = @loja_id AND status = 'PENDENTE'
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("numero_loja", "STRING", str(numero_loja)),
        bigquery.ScalarQueryParameter("loja_id",     "STRING", str(loja_id)),
        bigquery.ScalarQueryParameter("resolucao",   "STRING", str(resolucao)[:500]),
    ])
    try:
        bq.query(query, job_config=job_config).result()
    except Exception as e:
        print(f"   ⚠️  Erro ao resolver falho BQ: {e}")


def carregar_integrados_bq(loja_id: str, script_origem: str) -> Optional[set]:
    """
    Carrega todos os numero_loja já integrados em memória (1 query BQ por run).
    Substitui as N queries individuais de check_bq_integrado durante o loop.

    Retorna set de numero_loja strings, ou None em caso de erro (fallback para BQ por pedido).
    """
    bq = get_bq_client()
    query = f"""
    SELECT numero_loja
    FROM {BQ_TABLE_INTEGRADOS}
    WHERE loja_id = @loja_id AND script_origem = @script_origem
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("loja_id",       "STRING", loja_id),
        bigquery.ScalarQueryParameter("script_origem", "STRING", script_origem),
    ])
    try:
        rows = list(bq.query(query, job_config=job_config).result())
        resultado = {r.numero_loja for r in rows}
        print(f"   📋 {len(resultado)} pedidos integrados carregados em memória")
        return resultado
    except Exception as e:
        print(f"⚠️  Erro ao carregar integrados BQ: {e} — fallback para check por pedido")
        return None


def get_pedidos_falhos(script_origem: Optional[str] = None) -> list:
    """Retorna lista de pedidos PENDENTES em pedidos_falhos."""
    bq = get_bq_client()
    if script_origem:
        query = f"""
        SELECT * FROM {BQ_TABLE_FALHOS}
        WHERE status = 'PENDENTE' AND script_origem = @script_origem
        ORDER BY data_primeira_falha ASC
        """
        job_config = bigquery.QueryJobConfig(query_parameters=[
            bigquery.ScalarQueryParameter("script_origem", "STRING", script_origem),
        ])
    else:
        query = f"""
        SELECT * FROM {BQ_TABLE_FALHOS}
        WHERE status = 'PENDENTE'
        ORDER BY data_primeira_falha ASC
        """
        job_config = bigquery.QueryJobConfig()
    try:
        return [dict(row) for row in bq.query(query, job_config=job_config).result()]
    except Exception as e:
        print(f"⚠️  Erro ao buscar pedidos_falhos: {e}")
        return []


def expirar_pedido_falho(falho_id: str, motivo: str = 'Expirado automaticamente') -> None:
    """Marca um registro de pedidos_falhos como EXPIRADO para evitar retry futuro."""
    bq = get_bq_client()
    query = f"""
    UPDATE {BQ_TABLE_FALHOS}
    SET status = 'EXPIRADO', resolucao = @motivo
    WHERE id = @falho_id
    """
    job_config = bigquery.QueryJobConfig(query_parameters=[
        bigquery.ScalarQueryParameter("motivo",   "STRING", motivo),
        bigquery.ScalarQueryParameter("falho_id", "STRING", falho_id),
    ])
    try:
        bq.query(query, job_config=job_config).result()
    except Exception as e:
        print(f"⚠️  Erro ao expirar pedido_falho {falho_id}: {e}")


# ============================================
# BLING API — VERIFICAÇÃO POR PEDIDO (Narrow Search)
# ============================================

def check_bling_narrow(numero_loja: str, loja_id: str, data_pedido: dt.date) -> Optional[str]:
    """
    Busca direcionada no Bling para um pedido específico.
    Janela: data_pedido ±1 dia. Máximo 5 páginas (500 pedidos/dia).

    Correção do bug v2: 429 agora faz retry correto (não cai em return False).

    Returns:
        bling_id (str) se encontrado
        None se certamente não existe (all pages exhausted)
        None com aviso se inconclusivo (esgotou tentativas) — caller deve tentar criar
    """
    data_inicial = (data_pedido - dt.timedelta(days=1)).strftime('%Y-%m-%d')
    data_final   = (data_pedido + dt.timedelta(days=1)).strftime('%Y-%m-%d')

    pagina = 1
    while pagina <= 5:
        params = {
            'pagina':      pagina,
            'limite':      100,
            'dataInicial': data_inicial,
            'dataFinal':   data_final,
        }
        # Retry loop para erros transientes (429, 5xx, timeout)
        sucesso_pagina = False
        for tentativa in range(BLING_MAX_RETRIES):
            try:
                r = requests.get(
                    f'{BASE_URL_BLING}/pedidos/vendas',
                    headers=bling_headers(),
                    params=params,
                    timeout=30,
                )

                if r.status_code == 200:
                    pedidos = r.json().get('data', [])
                    if not pedidos:
                        return None  # sem mais pedidos na janela
                    for pedido in pedidos:
                        if (str(pedido.get('numeroLoja', '')) == str(numero_loja) and
                                str(pedido.get('loja', {}).get('id', '')) == str(loja_id)):
                            bling_id = str(pedido.get('id'))
                            print(f"   ✅ Bling: {numero_loja} encontrado (ID: {bling_id})")
                            return bling_id
                    if len(pedidos) < 100:
                        return None  # última página, não encontrado
                    sucesso_pagina = True
                    break  # avança para próxima página

                elif r.status_code == 401:
                    print(f"   ⚠️  Token expirado. Renovando...")
                    if not _renovar_bling_token():
                        print(f"   ⚠️  Não foi possível renovar — abortando busca Bling")
                        return None
                    # retry mesma tentativa com novo token

                elif r.status_code == 429:
                    delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
                    print(f"   ⚠️  Rate limit (429). Tentativa {tentativa+1}/{BLING_MAX_RETRIES}. Aguardando {delay:.1f}s...")
                    t.sleep(delay)
                    # loop continua para próxima tentativa (não sai para return False!)

                elif r.status_code >= 500:
                    delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
                    print(f"   ⚠️  Erro {r.status_code} Bling. Tentativa {tentativa+1}/{BLING_MAX_RETRIES}. Aguardando {delay:.1f}s...")
                    t.sleep(delay)

                else:
                    print(f"   ⚠️  Erro inesperado {r.status_code} na busca Bling")
                    return None

            except requests.exceptions.Timeout:
                delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
                print(f"   ⚠️  Timeout. Tentativa {tentativa+1}/{BLING_MAX_RETRIES}. Aguardando {delay:.1f}s...")
                t.sleep(delay)

            except requests.exceptions.RequestException as e:
                delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
                print(f"   ⚠️  Conexão: {str(e)[:60]}. Tentativa {tentativa+1}/{BLING_MAX_RETRIES}...")
                t.sleep(delay)

        if not sucesso_pagina:
            # Esgotou tentativas nesta página — inconclusivo
            print(f"   ⚠️  Busca Bling inconclusiva para {numero_loja} (esgotou tentativas)")
            return None

        pagina += 1

    print(f"   ℹ️  {numero_loja} não encontrado no Bling (5 páginas × ±1 dia)")
    return None


# ============================================
# BLING API — CRIAÇÃO DE PEDIDO
# ============================================

def _is_bling_duplicate_error(status_code: int, response_text: str) -> bool:
    """Detecta se o erro do Bling indica numeroLoja duplicado."""
    if status_code not in (400, 422):
        return False
    lower = response_text.lower()
    keywords = [
        'número de loja', 'numero de loja', 'numeroloja',
        'já utilizado', 'ja utilizado', 'already exists',
        'duplicado', 'duplicate', 'já existe', 'ja existe',
    ]
    return any(kw in lower for kw in keywords)


def create_pedido_bling(payload: dict) -> tuple:
    """
    Cria pedido no Bling com retry automático.

    Returns:
        (bling_id, error_type, error_msg)
        error_type: None (sucesso), 'duplicate', 'fatal'
    """
    for tentativa in range(BLING_MAX_RETRIES):
        try:
            r = requests.post(
                f'{BASE_URL_BLING}/pedidos/vendas',
                headers=bling_headers(),
                json=payload,
                timeout=30,
            )

            if r.status_code in (200, 201):
                bling_id = str(r.json().get('data', {}).get('id', ''))
                return bling_id, None, None

            elif r.status_code == 401:
                print(f"   ⚠️  Token expirado ao criar pedido. Renovando...")
                if _renovar_bling_token():
                    continue
                return None, 'fatal', 'Token expirado e não renovado'

            elif r.status_code == 429:
                delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
                print(f"   ⚠️  Rate limit (429). Tentativa {tentativa+1}/{BLING_MAX_RETRIES}. Aguardando {delay:.1f}s...")
                t.sleep(delay)
                continue

            elif _is_bling_duplicate_error(r.status_code, r.text):
                print(f"   ⚠️  Bling retornou erro de duplicata: {r.status_code}")
                return None, 'duplicate', r.text[:300]

            elif r.status_code >= 500:
                delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
                print(f"   ⚠️  Erro servidor {r.status_code}. Tentativa {tentativa+1}/{BLING_MAX_RETRIES}. Aguardando {delay:.1f}s...")
                t.sleep(delay)
                continue

            else:
                return None, 'fatal', f"HTTP {r.status_code}: {r.text[:300]}"

        except requests.exceptions.Timeout:
            delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
            print(f"   ⚠️  Timeout. Tentativa {tentativa+1}/{BLING_MAX_RETRIES}. Aguardando {delay:.1f}s...")
            t.sleep(delay)

        except requests.exceptions.RequestException as e:
            delay = min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY)
            print(f"   ⚠️  Conexão: {str(e)[:80]}. Tentativa {tentativa+1}/{BLING_MAX_RETRIES}...")
            t.sleep(delay)

    return None, 'fatal', f'Esgotou {BLING_MAX_RETRIES} tentativas ao criar pedido'


# ============================================
# BLING — GERENCIAMENTO DE CONTATOS
# ============================================

def extrair_contato_bling(email: str) -> Optional[str]:
    for tentativa in range(BLING_MAX_RETRIES):
        try:
            r = requests.get(
                f'{BASE_URL_BLING}/contatos',
                headers=bling_headers(),
                params={'pagina': 1, 'limite': 10, 'pesquisa': email},
                timeout=15,
            )
            if r.status_code == 200:
                data = r.json().get('data', [])
                return str(data[0]['id']) if data else None
            elif r.status_code == 429:
                t.sleep(min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY))
            elif r.status_code == 401:
                _renovar_bling_token()
            else:
                print(f"   ❌ Busca contato {email}: HTTP {r.status_code}")
                return None
        except Exception as e:
            print(f"   ❌ Busca contato: {e}")
            return None
    return None


def buscar_dados_contato_bling(id_contato: str) -> Optional[dict]:
    for tentativa in range(BLING_MAX_RETRIES):
        try:
            r = requests.get(
                f'{BASE_URL_BLING}/contatos/{id_contato}',
                headers=bling_headers(),
                timeout=15,
            )
            if r.status_code == 200:
                contato = r.json().get('data', {})
                telefone = None
                if contato.get('telefone'):
                    telefone = str(contato['telefone']).strip() or None
                elif isinstance(contato.get('telefones'), list) and contato['telefones']:
                    primeiro = contato['telefones'][0]
                    telefone = str(primeiro.get('numero', '') if isinstance(primeiro, dict) else primeiro).strip() or None
                return {'telefone': telefone, 'dados_completos': contato}
            elif r.status_code == 429:
                t.sleep(min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY))
            elif r.status_code == 401:
                _renovar_bling_token()
            else:
                return None
        except Exception as e:
            print(f"   ❌ Dados contato {id_contato}: {e}")
            return None
    return None


def atualizar_contato_bling(id_contato: str, row: dict) -> bool:
    if not validar_cpf_cnpj(row.get('customer_document', '')):
        return False
    dados = buscar_dados_contato_bling(id_contato)
    tel = dados.get('telefone') if dados else None
    if not tel:
        tel = normalizar_telefone(row.get('customer_telefone', ''))
    cidade_norm = normalizar_cidade(row.get('customer_cidade'), row.get('customer_cep'))
    payload = {
        'nome':            row['customer_name'],
        'numeroDocumento': limpar_documento(row['customer_document']),
        'email':           row['customer_email'],
        'situacao':        'A',
        'tipo':            'F',
        'endereco': {
            'geral':    _endereco_payload(row, cidade_norm),
            'cobranca': _endereco_payload(row, cidade_norm),
        },
        'tiposContato': {'id': 286535045},
    }
    if tel:
        payload['telefone'] = tel
    for tentativa in range(BLING_MAX_RETRIES):
        try:
            r = requests.put(f'{BASE_URL_BLING}/contatos/{id_contato}', headers=bling_headers(), json=payload, timeout=15)
            if r.status_code in (200, 201, 204):
                return True
            elif r.status_code == 429:
                t.sleep(min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY))
            elif r.status_code == 401:
                _renovar_bling_token()
            else:
                print(f"   ⚠️  Atualizar contato {id_contato}: HTTP {r.status_code}")
                return False
        except Exception as e:
            print(f"   ❌ Atualizar contato: {e}")
            return False
    return False


def _post_contato_bling(payload: dict) -> Optional[str]:
    """Envia POST /contatos ao Bling. Retorna (contato_id, r) para que o chamador
    possa inspecionar o erro e decidir sobre retry com dados alternativos."""
    for tentativa in range(BLING_MAX_RETRIES):
        try:
            r = requests.post(f'{BASE_URL_BLING}/contatos', headers=bling_headers(),
                              json=payload, timeout=15)
            if r.status_code in (200, 201, 204):
                contato_id = r.json().get('data', {}).get('id')
                return str(contato_id) if contato_id else None, None
            elif r.status_code == 429:
                t.sleep(min(BLING_BASE_DELAY * (2 ** tentativa), BLING_MAX_DELAY))
            elif r.status_code == 401:
                _renovar_bling_token()
            else:
                return None, r   # erro não-retriável — retorna resposta para diagnóstico
        except Exception as e:
            print(f"   ❌ Criar contato: {e}")
            return None, None
    return None, None


def criar_contato_bling(name, email, document, rua, numero, complemento,
                        bairro, cidade, uf, cep, telefone='') -> Optional[str]:
    """
    Cria contato no Bling. CPF/CNPJ é opcional: se ausente/inválido, cria sem
    numeroDocumento (contato sem CPF é aceito pelo Bling).

    Estratégia de UF:
      1. Tenta com os dados originais (city + uf fornecidos)
      2. Se Bling retornar erro de validação de cidade, faz retry com
         UF corrigida via CEP (ViaCEP) — cobre caso de cliente que digitou
         o estado errado mas tem CEP correto.
    """
    tel        = normalizar_telefone(telefone)
    cidade_norm = normalizar_cidade(cidade, cep)
    doc_valido = validar_cpf_cnpj(document)
    doc        = limpar_documento(document) if doc_valido else None

    def _montar_payload(uf_usar, cidade_usar):
        row_fake = {'customer_rua': rua, 'customer_numero': numero,
                    'customer_complemento': complemento, 'customer_bairro': bairro,
                    'customer_cep': cep, 'customer_uf': uf_usar}
        p = {
            'nome':            name,
            'situacao':        'A',
            'tipo':            'F' if (not doc or len(doc) <= 11) else 'J',
            'email':           email,
            'emailNotaFiscal': email,
            'endereco': {
                'geral':    _endereco_payload(row_fake, cidade_usar),
                'cobranca': _endereco_payload(row_fake, cidade_usar),
            },
            'tiposContato': {'id': 286535045},
        }
        if doc:
            p['numeroDocumento'] = doc
        if tel:
            p['telefone'] = tel
        return p

    # Tentativa 1: dados originais
    cid, resp = _post_contato_bling(_montar_payload(uf, cidade_norm))
    if cid:
        return cid

    # Tentativa 2: se erro de cidade, corrige via CEP e tenta de novo
    _CIDADE_ERR = '"element":"cidade'   # matches "cidade", "cidadeCobranca", "cidadeEntrega"
    if resp is not None and resp.status_code == 400 and _CIDADE_ERR in resp.text:
        uf_cep     = buscar_uf_por_cep(cep)
        cidade_cep = buscar_cidade_por_cep(cep)
        # Retry sempre que CEP retornar dados diferentes (UF OU cidade mudou)
        uf_mudou     = uf_cep and uf_cep != uf
        cidade_mudou = cidade_cep and cidade_cep.strip().lower() != cidade_norm.strip().lower()
        if uf_mudou or cidade_mudou:
            print(f"   ℹ️  Retry com dados via CEP: '{uf}'/'{cidade_norm}' → '{uf_cep}'/'{cidade_cep}' (CEP {cep})")
            cid2, resp2 = _post_contato_bling(
                _montar_payload(uf_cep or uf, cidade_cep or cidade_norm))
            if cid2:
                return cid2
            if resp2:
                print(f"   ❌ Criar contato (retry CEP): HTTP {resp2.status_code} | {resp2.text[:400]}")
        else:
            print(f"   ❌ Criar contato: HTTP {resp.status_code} | {resp.text[:400]}")
    elif resp is not None:
        print(f"   ❌ Criar contato: HTTP {resp.status_code} | {resp.text[:400]}")

    return None


def _endereco_payload(row: dict, cidade_norm: str) -> dict:
    return {
        'endereco':    row.get('customer_rua', ''),
        'cep':         row.get('customer_cep', ''),
        'bairro':      row.get('customer_bairro', ''),
        'municipio':   cidade_norm,
        'uf':          row.get('customer_uf', ''),
        'numero':      row.get('customer_numero', ''),
        'complemento': row.get('customer_complemento', ''),
    }


def extrair_info_cliente(row: dict) -> Optional[str]:
    """
    Busca ou cria contato no Bling para o pedido.
    Returns: contato_id (str) ou None se falhou.
    """
    email = row.get('customer_email')
    doc   = row.get('customer_document', '')

    if not email:
        print(f"   ⚠️  Email não disponível para {row.get('customer_name')}")
        return None
    cpf_valido = validar_cpf_cnpj(doc)

    if not cpf_valido:
        # Sem CPF válido: tenta achar contato por email
        print(f"   ⚠️  CPF ausente/inválido para {email}: '{doc}' — buscando por email")
        id_contato = extrair_contato_bling(email)
        if id_contato:
            print(f"   ✅ Contato encontrado por email (sem CPF): ID {id_contato}")
            return id_contato
        # Último recurso: cria contato sem CPF (Bling aceita; NF não emitida)
        print(f"   🆕 Criando contato sem CPF para {email}...")
        id_novo = criar_contato_bling(
            row.get('customer_name', ''), email, '',   # doc vazio → sem numeroDocumento
            row.get('customer_rua', ''), row.get('customer_numero', ''),
            row.get('customer_complemento', ''), row.get('customer_bairro', ''),
            row.get('customer_cidade', ''), row.get('customer_uf', ''),
            row.get('customer_cep', ''), row.get('customer_telefone', ''),
        )
        if id_novo:
            print(f"   ✅ Contato criado (sem CPF): ID {id_novo}")
        else:
            print(f"   ❌ Falha ao criar contato sem CPF para {email}")
        return id_novo

    id_contato = extrair_contato_bling(email)
    if id_contato:
        print(f"   ✅ Contato encontrado por email: ID {id_contato}")
        atualizar_contato_bling(id_contato, row)
        return id_contato

    # Fallback: busca por CPF sem formatação
    doc_clean = limpar_documento(doc)
    id_contato = extrair_contato_bling(doc_clean)
    if id_contato:
        print(f"   ✅ Contato encontrado por CPF (sem fmt): ID {id_contato}")
        atualizar_contato_bling(id_contato, row)
        return id_contato

    # Fallback: busca por CPF com formatação (Bling pode guardar formatado)
    if len(doc_clean) == 11:
        doc_fmt = f"{doc_clean[:3]}.{doc_clean[3:6]}.{doc_clean[6:9]}-{doc_clean[9:]}"
    elif len(doc_clean) == 14:
        doc_fmt = f"{doc_clean[:2]}.{doc_clean[2:5]}.{doc_clean[5:8]}/{doc_clean[8:12]}-{doc_clean[12:]}"
    else:
        doc_fmt = None

    if doc_fmt:
        id_contato = extrair_contato_bling(doc_fmt)
        if id_contato:
            print(f"   ✅ Contato encontrado por CPF (formatado): ID {id_contato}")
            atualizar_contato_bling(id_contato, row)
            return id_contato

    print(f"   🆕 Criando contato para {email}...")
    id_novo = criar_contato_bling(
        row.get('customer_name', ''), email, doc,
        row.get('customer_rua', ''), row.get('customer_numero', ''),
        row.get('customer_complemento', ''), row.get('customer_bairro', ''),
        row.get('customer_cidade', ''), row.get('customer_uf', ''),
        row.get('customer_cep', ''), row.get('customer_telefone', ''),
    )
    if id_novo:
        print(f"   ✅ Contato criado: ID {id_novo}")
    else:
        print(f"   ❌ Falha ao criar contato para {email}")
    return id_novo


# ============================================
# MAPEAMENTO DE PRODUTOS
# ============================================

def carregar_mapping_produtos() -> pd.DataFrame:
    bq = get_bq_client()
    query = 'SELECT product_sku, product_title, bling_product_id FROM `mapa_ids.produtos`'
    return bq.query(query).to_dataframe()


def transform_item(item_dict: dict, mapping: pd.DataFrame) -> Optional[dict]:
    """Mapeia um line item Shopify para o formato Bling.

    Estratégia de SKU (em ordem):
    1. sku do line item (frozen no momento da venda)
    2. variant_sku (SKU atual da variante no Shopify) — cobre SKUs atualizados após a venda
    3. sku-base + tamanho extraído de variant_title — cobre SKUs migrados sem sufixo de tamanho
       Ex: sku='Q4390013', variant_title='Avocado / 36' → tenta 'Q4390013-36'
    """
    sku           = item_dict.get('sku')
    variant_sku   = item_dict.get('variant_sku')
    variant_title = item_dict.get('variant_title') or ''
    qty           = item_dict.get('quantity')

    if not qty:
        return None

    def _build(sku_usar, match_row):
        return {
            "codigo":     sku_usar,
            "unidade":    "UN",
            "quantidade": qty,
            "valor":      item_dict.get('original_unit_price'),
            "descricao":  match_row['product_title'].values[0],
            "produto":    {"id": str(match_row['bling_product_id'].values[0])},
        }

    # 1. SKU do line item
    if sku:
        m = mapping[mapping['product_sku'] == sku]
        if not m.empty:
            return _build(sku, m)

    # 2. SKU atual da variante
    if variant_sku and variant_sku != sku:
        m = mapping[mapping['product_sku'] == variant_sku]
        if not m.empty:
            print(f"   ℹ️  SKU {sku!r} → fallback variant_sku {variant_sku!r}")
            return _build(variant_sku, m)

    # 3. sku-base + tamanho de variant_title (ex: 'Q4390013' + 'Avocado / 36' → 'Q4390013-36')
    if sku and not re.search(r'-\d{2}$', sku) and variant_title:
        size_match = re.search(r'\b(\d{2})\s*(?:/|$)', variant_title)
        if size_match:
            sku_com_tam = f"{sku}-{size_match.group(1)}"
            m = mapping[mapping['product_sku'] == sku_com_tam]
            if not m.empty:
                print(f"   ℹ️  SKU {sku!r} → fallback com tamanho {sku_com_tam!r} (title: {variant_title!r})")
                return _build(sku_com_tam, m)

    print(f"   ⚠️  SKU não mapeado: {sku!r} (variant_sku={variant_sku!r}, variant_title={variant_title!r})")
    return None


def transform_and_validate_items(items_list: list, mapping: pd.DataFrame) -> Optional[list]:
    """Retorna lista de itens transformados, ou None se qualquer SKU não estiver mapeado."""
    if not isinstance(items_list, list) or not items_list:
        return None
    resultado = []
    nao_mapeados = []
    for item in items_list:
        transformed = transform_item(item, mapping)
        if transformed:
            resultado.append(transformed)
        else:
            nao_mapeados.append(item.get('sku') or 'SEM_SKU')
    if nao_mapeados:
        print(f"   ⚠️  SKUs não mapeados: {', '.join(nao_mapeados)}")
        return None
    return resultado if resultado else None


# ============================================
# LOOP PRINCIPAL DE INTEGRAÇÃO (compartilhado)
# ============================================

def processar_pedido(row: dict, mapping: pd.DataFrame, data_prevista: str,
                     script_origem: str, fn_preparar_payload,
                     integrados_set: Optional[set] = None) -> str:
    """
    Processa um único pedido através do pipeline completo de integração.

    Args:
        row:               dicionário com dados do pedido Shopify
        mapping:           DataFrame de mapeamento de produtos
        data_prevista:     data prevista de entrega fallback
        script_origem:     'ecommerce' ou 'iglu'
        fn_preparar_payload: função que monta o payload Bling para este script
        integrados_set:    set de numero_loja já integrados (carregado em memória
                           via carregar_integrados_bq). Se None, faz query BQ por pedido.

    Returns:
        'ja_integrado_bq', 'ja_no_bling', 'criado', 'duplicata_confirmada',
        'falho_preparacao', 'falho_bling', 'falho_duplicata_nao_confirmada'
    """
    numero_loja = str(row['numero_loja'])
    loja_id     = str(row.get('loja_id', LOJA_ID))
    email       = row.get('customer_email', '')
    nome        = row.get('customer_name', '')
    shopify_name = str(row.get('order_name', numero_loja))
    shopify_id   = str(row.get('shopify_order_id', ''))
    global _run_falhos

    print(f"\n--- {numero_loja} | {shopify_name} | {email} ---")

    # ─── CAMADA 1: deduplicação ──────────────────────────────────────────────
    # In-memory quando set disponível (1 query BQ por run), fallback por pedido
    if integrados_set is not None:
        if numero_loja in integrados_set:
            print(f"   ✅ Já integrado (mem) → pulando")
            return 'ja_integrado_bq'
    elif check_bq_integrado(numero_loja, loja_id):
        print(f"   ✅ Já integrado (BQ) → pulando")
        return 'ja_integrado_bq'

    # ─── CAMADA 2: Bling narrow check ───────────────────────────────────────
    data_pedido = row['created_at'].date() if pd.notna(row.get('created_at')) else dt.date.today()
    bling_id = check_bling_narrow(numero_loja, loja_id, data_pedido)
    if bling_id:
        print(f"   ✅ Já existe no Bling (ID: {bling_id}) → registrando no BQ")
        register_integrado(numero_loja, bling_id, shopify_name, loja_id, script_origem, email)
        if integrados_set is not None:
            integrados_set.add(numero_loja)
        resolve_falho(numero_loja, loja_id, f'Encontrado no Bling ID {bling_id}')
        t.sleep(BLING_REQUEST_DELAY)
        return 'ja_no_bling'

    # ─── CAMADA 2b: re-check BQ em tempo real (guarda contra execução concorrente) ─
    # integrados_set é local por instância; duas instâncias simultâneas podem ambas
    # passar pelas camadas 1 e 2. Uma query BQ direta aqui fecha essa janela.
    if check_bq_integrado(numero_loja, loja_id):
        print(f"   ✅ Já integrado (BQ real-time) → pulando")
        if integrados_set is not None:
            integrados_set.add(numero_loja)
        return 'ja_integrado_bq'

    # ─── CAMADA 3: Preparar payload e criar no Bling ────────────────────────
    try:
        payload = fn_preparar_payload(row, mapping, data_prevista)
    except Exception as e:
        erro = str(e)
        print(f"   ❌ Falha na preparação: {erro}")
        novo = register_falho(numero_loja, shopify_name, shopify_id, loja_id,
                              script_origem, email, nome, erro, 0)
        _run_falhos.append((shopify_name, 'preparação', str(erro)[:120]))
        if novo:
            enviar_discord(
                f"🔴 [{script_origem}] Pedido não integrado: **{shopify_name}**\n"
                f"• Cliente: {nome} | {email}\n"
                f"• Erro (preparação): {str(erro)[:300]}"
            )
        return 'falho_preparacao'

    bling_id, error_type, error_msg = create_pedido_bling(payload)
    t.sleep(BLING_REQUEST_DELAY)

    if bling_id:
        register_integrado(numero_loja, bling_id, shopify_name, loja_id, script_origem, email)
        if integrados_set is not None:
            integrados_set.add(numero_loja)
        resolve_falho(numero_loja, loja_id, f'Criado no Bling ID {bling_id}')
        print(f"   ✅ Criado no Bling (ID: {bling_id})")
        return 'criado'

    elif error_type == 'duplicate':
        # Bling aceita duplicatas — confirma se realmente existe
        print(f"   ⚠️  Bling reportou duplicata. Confirmando via busca...")
        bling_id_conf = check_bling_narrow(numero_loja, loja_id, data_pedido)
        if bling_id_conf:
            register_integrado(numero_loja, bling_id_conf, shopify_name, loja_id, script_origem, email)
            if integrados_set is not None:
                integrados_set.add(numero_loja)
            resolve_falho(numero_loja, loja_id, f'Duplicata confirmada Bling ID {bling_id_conf}')
            print(f"   ✅ Duplicata confirmada e registrada (Bling ID: {bling_id_conf})")
            return 'duplicata_confirmada'
        else:
            msg = f"Bling retornou duplicata mas pedido não confirmado na busca: {error_msg}"
            novo = register_falho(numero_loja, shopify_name, shopify_id, loja_id,
                                  script_origem, email, nome, msg, 422)
            _run_falhos.append((shopify_name, 'duplicata', str(msg)[:120]))
            if novo:
                enviar_discord(
                    f"🔴 [{script_origem}] Pedido não integrado: **{shopify_name}**\n"
                    f"• Cliente: {nome} | {email}\n"
                    f"• Erro (duplicata não confirmada): {str(msg)[:300]}"
                )
            print(f"   ❌ Duplicata não confirmada → registrado como falho")
            return 'falho_duplicata_nao_confirmada'

    else:
        novo = register_falho(numero_loja, shopify_name, shopify_id, loja_id,
                              script_origem, email, nome, error_msg or 'Erro desconhecido', 0)
        _run_falhos.append((shopify_name, 'Bling', str(error_msg or 'Erro desconhecido')[:120]))
        if novo:
            enviar_discord(
                f"🔴 [{script_origem}] Pedido não integrado: **{shopify_name}**\n"
                f"• Cliente: {nome} | {email}\n"
                f"• Erro (Bling): {str(error_msg or 'Erro desconhecido')[:300]}"
            )
        print(f"   ❌ Falhou: {(error_msg or '')[:100]}")
        return 'falho_bling'


def montar_parcelas(subtotal: float, metodo: str, forma_pg_id: int, n_parcelas: int) -> list:
    """
    Gera a lista de parcelas no formato correto da API Bling v3.
    - Pix/dinheiro/link: 1 parcela com vencimento hoje
    - Crédito/débito: N parcelas com vencimento +30, +60... dias
    """
    n = max(1, int(n_parcelas or 1))
    lista = []
    for i in range(n):
        if metodo in ('credit', 'credit_card', 'appmax', 'debit', 'debit_card'):
            vencimento = (dt.date.today() + dt.timedelta(days=30 * (i + 1))).strftime('%Y-%m-%d')
        else:
            vencimento = dt.date.today().strftime('%Y-%m-%d')
        # Última parcela absorve diferença de arredondamento
        if i == n - 1:
            valor = round(subtotal - round(subtotal / n, 2) * (n - 1), 2)
        else:
            valor = round(subtotal / n, 2)
        lista.append({
            "formaPagamento": {"id": forma_pg_id},
            "valor":           valor,
            "dataVencimento":  vencimento,
        })
    return lista


def montar_transporte_simples(transportadora_id: int, row: dict, servico: str = None) -> dict:
    """
    Monta o objeto transporte no formato correto da API Bling v3.
    fretePorConta=0 (emitente), etiqueta com endereço de entrega.
    servico: alias da transportadora (ex: 'FRENET_E-GOLLOG'), inclui volumes quando informado.
    """
    shipping_price = float(row.get('shipping_price', 0) or 0)
    frete_por_conta = 1  # sempre FOB — frete cobrado do destinatário
    cidade_norm = normalizar_cidade(row.get('customer_cidade'), row.get('customer_cep'))
    etiqueta = {
        "nome":        row.get('customer_name', ''),
        "endereco":    row.get('customer_rua', ''),
        "numero":      row.get('customer_numero', ''),
        "complemento": row.get('customer_complemento', ''),
        "municipio":   cidade_norm,
        "uf":          row.get('customer_uf', ''),
        "cep":         row.get('customer_cep', ''),
        "bairro":      row.get('customer_bairro', ''),
    }
    result = {
        "fretePorConta": frete_por_conta,
        "frete":         shipping_price,
        "etiqueta":      etiqueta,
        "contato":       {"id": transportadora_id},
    }
    if servico:
        result["volumes"] = [{"servico": servico}]
    return result


def resumir_e_notificar(contadores: dict, total_shopify: int,
                        dias_busca: int, script_tag: str):
    """Imprime resumo e envia para Discord."""
    global _run_falhos
    print("\n" + "=" * 60)
    print("RESUMO")
    print("=" * 60)
    for chave, valor in contadores.items():
        print(f"  {chave:<35} {valor}")

    tem_erro = contadores.get('falho_bling', 0) + contadores.get('falho_preparacao', 0) > 0
    icone = "🔴" if tem_erro else "✅"

    msg = (
        f"{icone} [{script_tag}] Execução concluída\n"
        f"• Shopify: {total_shopify} pedidos ({dias_busca}d)\n"
        f"• Já integrado (BQ): {contadores.get('ja_integrado_bq', 0)} | "
        f"Já no Bling: {contadores.get('ja_no_bling', 0)}\n"
        f"• Criados: {contadores.get('criado', 0)} | "
        f"Duplicatas confirmadas: {contadores.get('duplicata_confirmada', 0)}\n"
        f"• Falhos (Bling): {contadores.get('falho_bling', 0)} | "
        f"Falhos (preparação): {contadores.get('falho_preparacao', 0)}"
    )

    if _run_falhos:
        linhas = [f"  ❌ {nome} ({tipo}) — {erro}" for nome, tipo, erro in _run_falhos]
        msg += "\n• Pedidos com falha:\n" + "\n".join(linhas)

    print(f"\n{msg}")
    enviar_discord(msg[:2000])
    _run_falhos = []  # limpa para a próxima execução

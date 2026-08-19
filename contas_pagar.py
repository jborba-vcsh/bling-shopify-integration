# Importar bibliotecas

import dotenv
import json
import os
import logging
import pandas as pd
import pandas_gbq
import requests
import cloudscraper
import time as t
import datetime as dt
from google.cloud import bigquery, secretmanager
from flatten_json import flatten

# Configurar logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Carregar ambiente
dotenv.load_dotenv()

## GCP - Em produção, o Cloud Run já tem as credenciais configuradas
# Em desenvolvimento local, você pode usar:
# os.environ['GOOGLE_APPLICATION_CREDENTIALS'] = 'path/to/credentials.json'
SECRET_ID = os.getenv('GCP_BLING_SECRET')
PROJECT_ID = os.getenv('GCP_PROJECT_ID')
BLING_DATASET = os.getenv('BLING_DATASET', 'bling_v3')
WEBHOOK_URL = os.getenv('DISCORD_WEBHOOK_URL')

# Salvar link base para as chamadas API no Bling V3
base_url = 'https://api.bling.com.br/Api/v3'

# Timeout padrão para requisições (connect, read) em segundos
REQUEST_TIMEOUT = (10, 30)

# Máximo de tentativas para erros de API (429, 403, conexão) — evita loops infinitos no Cloud Run
MAX_TENTATIVAS_ERRO = 5

# Período de extração — últimos 3 meses (filtro por dataEmissao).
# Contas com emissão anterior à janela não são lidas nem apagadas: ficam
# congeladas na fatos com o último valor extraído.
DIAS_EXTRACAO = 90

# Coluna de controle: quando o detalhe daquela conta foi conferido pela última vez
COLUNA_CONTROLE = 'detalheAtualizadoEm'

# Quantas contas "inalteradas" são reconferidas no 2o nível por execução.
# A listagem não devolve competencia/historico/categoria/portador, então mudanças
# nesses campos são invisíveis na comparação e a linha antiga seria reescrita para
# sempre. Reconferindo as N mais antigas a cada execução, toda a janela se
# auto-corrige em poucos ciclos (~2.6k contas / 900 = 3 execuções ~ 1 semana, já
# que o job roda Dom/Ter/Qui). Subir para 2600 faz refresh total toda execução.
REFRESH_POR_EXECUCAO = int(os.getenv('CP_REFRESH_POR_EXECUCAO', '900'))


def criar_session():
    """Cria uma sessão cloudscraper para contornar Cloudflare."""
    session = cloudscraper.create_scraper(
        browser={'browser': 'chrome', 'platform': 'windows', 'desktop': True},
    )
    return session


session = criar_session()


def pegar_tokens(secret_id, project_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(name=name)
    token_json = response.payload.data.decode("UTF-8")
    return json.loads(token_json)


def refresh_access_token():
    """Renova o access_token.

    1. Recarrega do Secret Manager — se outro processo já renovou, basta usar.
    2. Se o token continua igual, tenta OAuth refresh (se tiver credenciais).
    3. Se não tiver credenciais, fica re-lendo o Secret Manager a cada 30s
       até que um token diferente apareça (máx 10 tentativas = ~5 min).
    """
    global ACCESS_TOKEN, REFRESH_TOKEN

    token_antigo = ACCESS_TOKEN

    # --- Passo 1: tentar recarregar do Secret Manager ---
    tokens_data = pegar_tokens(SECRET_ID, PROJECT_ID)
    novo_token = tokens_data.get("access_token", "")

    if novo_token and novo_token != token_antigo:
        ACCESS_TOKEN = novo_token
        REFRESH_TOKEN = tokens_data.get("refresh_token", REFRESH_TOKEN)
        logger.info("Token recarregado do Secret Manager (renovado externamente)")
        return

    # --- Passo 2: tentar OAuth refresh ---
    client_id = tokens_data.get("client_id", os.getenv("BLING_CLIENT_ID", ""))
    client_secret = tokens_data.get("client_secret", os.getenv("BLING_CLIENT_SECRET", ""))
    refresh_token = tokens_data.get("refresh_token", REFRESH_TOKEN)

    if client_id and client_secret:
        from base64 import b64encode
        credentials = b64encode(f"{client_id}:{client_secret}".encode()).decode()

        r = session.post(
            "https://api.bling.com.br/Api/v3/oauth/token",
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
            salvar_tokens_no_secret(new_tokens, tokens_data)
            logger.info("Token renovado via OAuth com sucesso")
            return
        else:
            logger.warning(f"OAuth refresh falhou ({r.status_code}), aguardando renovação externa...")
    else:
        logger.warning("client_id/client_secret ausentes — aguardando renovação externa do token...")

    # --- Passo 3: aguardar renovação externa no Secret Manager ---
    max_tentativas = 10
    intervalo = 30  # segundos
    for tentativa in range(1, max_tentativas + 1):
        logger.info(f"  Aguardando novo token no Secret Manager ({tentativa}/{max_tentativas})...")
        t.sleep(intervalo)
        tokens_data = pegar_tokens(SECRET_ID, PROJECT_ID)
        novo_token = tokens_data.get("access_token", "")
        if novo_token and novo_token != token_antigo:
            ACCESS_TOKEN = novo_token
            REFRESH_TOKEN = tokens_data.get("refresh_token", REFRESH_TOKEN)
            logger.info(f"Token recarregado do Secret Manager após {tentativa} tentativa(s)")
            return

    raise RuntimeError("Impossível obter novo token após múltiplas tentativas")


def salvar_tokens_no_secret(new_tokens, old_data):
    """Atualiza o secret no Secret Manager com os novos tokens."""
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


# ============================================================
#  1o NÍVEL — Lista resumida de TODAS as contas da janela
#  Busca por dataEmissao E por dataVencimento para capturar
#  contas com competência/vencimento alterados após a emissão.
# ============================================================

def _gerar_periodos(total_dias):
    """Gera intervalos de no máximo 365 dias cobrindo os últimos N dias."""
    max_intervalo = 365  # Bling V3 limita filtro de data a 366 dias
    periodos = []
    # A janela precisa terminar HOJE, alinhada ao DELETE de substituir_fatos
    # (dataEmissao >= hoje - N). Terminando ontem, as contas emitidas em hoje-N-1
    # eram buscadas e inseridas sem estarem no alcance do DELETE — e duplicavam a
    # cada execução.
    cursor = dt.date.today()
    dias_cobertos = 0
    while dias_cobertos < total_dias:
        fim = cursor - dt.timedelta(days=dias_cobertos)
        dias_chunk = min(max_intervalo, total_dias - dias_cobertos)
        inicio = fim - dt.timedelta(days=dias_chunk)
        periodos.append((inicio, fim))
        dias_cobertos += dias_chunk
    return periodos


def _extrair_por_filtro_data(filtro_tipo, periodos, situacoes, limite=100):
    """
    Extrai contas usando um filtro de data específico.
    filtro_tipo: 'dataEmissao' ou 'dataVencimento'
    """
    global ACCESS_TOKEN

    contas = []
    retry_delay = 3

    param_ini = f'{filtro_tipo}Inicial'
    param_fim = f'{filtro_tipo}Final'

    for situacao in situacoes:
        for dt_inicio, dt_fim in periodos:
            pagina = 1

            logger.info(f"[{filtro_tipo}] Situação {situacao} | {dt_inicio} a {dt_fim}")

            tentativas_erro = 0
            while True:
                headers = {
                    'Authorization': f'Bearer {ACCESS_TOKEN}',
                    'accept': 'application/json',
                }

                params = {
                    'pagina': str(pagina),
                    'limite': str(limite),
                    param_ini: str(dt_inicio),
                    param_fim: str(dt_fim),
                    'situacao': str(situacao),
                }

                try:
                    r = session.get(f'{base_url}/contas/pagar', headers=headers, params=params, timeout=REQUEST_TIMEOUT)
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                    tentativas_erro += 1
                    if tentativas_erro >= MAX_TENTATIVAS_ERRO:
                        logger.error(f"Máximo de tentativas ({MAX_TENTATIVAS_ERRO}) atingido na página {pagina}. Pulando período.")
                        break
                    logger.warning(f"Erro de conexão ({tentativas_erro}/{MAX_TENTATIVAS_ERRO}): {e}. Retentando em {retry_delay}s...")
                    t.sleep(retry_delay)
                    continue

                if r.status_code == 429:
                    tentativas_erro += 1
                    if tentativas_erro >= MAX_TENTATIVAS_ERRO:
                        logger.error(f"Máximo de tentativas ({MAX_TENTATIVAS_ERRO}) atingido (429). Pulando período.")
                        break
                    espera = min(retry_delay * (2 ** (tentativas_erro - 1)), 60)
                    logger.warning(f"429 - Tentativa {tentativas_erro}/{MAX_TENTATIVAS_ERRO}. Aguardando {espera}s...")
                    t.sleep(espera)
                    continue

                if r.status_code == 401:
                    logger.warning("401 no 1o nível — renovando token...")
                    try:
                        refresh_access_token()
                        continue
                    except Exception as e:
                        logger.error(f"Falha ao renovar token: {e}")
                        raise

                if r.status_code == 403:
                    tentativas_erro += 1
                    if tentativas_erro >= MAX_TENTATIVAS_ERRO:
                        logger.error(f"Máximo de tentativas ({MAX_TENTATIVAS_ERRO}) atingido (403). Pulando período.")
                        break
                    logger.warning(f"403 (Cloudflare) — Tentativa {tentativas_erro}/{MAX_TENTATIVAS_ERRO}. Aguardando {retry_delay}s...")
                    t.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, 60)
                    continue

                if r.status_code != 200:
                    logger.error(f"Erro inesperado: HTTP {r.status_code} — {r.text[:500]}")
                    break

                tentativas_erro = 0  # reset após resposta bem-sucedida
                data = r.json()

                if len(data.get('data', [])) > 0:
                    registros = data['data']
                    logger.info(f"  Página {pagina}: {len(registros)} contas")
                    flatten_data = [flatten(d) for d in registros]
                    contas.extend(flatten_data)
                    pagina += 1
                    t.sleep(0.5)
                else:
                    if pagina == 1:
                        logger.debug(f"  Sem dados para situação {situacao} neste período")
                    break

    return contas


def extrair_contas_primeiro_nivel(total_dias):
    """Extrai todas as contas de todas as situações (1-5) dos últimos N dias.

    Filtra exclusivamente por dataEmissao (últimos 12 meses).
    """
    situacoes = [1, 2, 3, 4, 5]
    periodos = _gerar_periodos(total_dias)

    logger.info("=== Varredura por dataEmissao ===")
    contas_emissao = _extrair_por_filtro_data('dataEmissao', periodos, situacoes)
    logger.info(f"Varredura por dataEmissao: {len(contas_emissao)} registros")

    df = pd.DataFrame(contas_emissao)
    if not df.empty:
        df = df.drop_duplicates(subset='id', keep='last')

    logger.info(f"1o nível concluído: {len(df)} contas únicas extraídas da API")
    return df


# ============================================================
#  2o NÍVEL — Detalhes completos por conta
# ============================================================

def extrair_detalhes(ids):
    """Busca detalhes completos para uma lista de IDs. Retorna detalhes e lista de IDs com 404."""
    global ACCESS_TOKEN

    detalhes = []
    cancelados = []
    retry_delay = 3
    max_retries = MAX_TENTATIVAS_ERRO
    total = len(ids)

    logger.info(f"Iniciando 2o nível para {total} contas")

    for idx, id in enumerate(ids, 1):
        if idx % 100 == 0:
            logger.info(f"  Progresso: {idx}/{total}")

        tentativas = 0
        sucesso = False

        while tentativas < max_retries:
            headers = {'Authorization': f'Bearer {ACCESS_TOKEN}'}

            try:
                r = session.get(f'{base_url}/contas/pagar/{id}', headers=headers, timeout=REQUEST_TIMEOUT)

                if r.status_code == 429:
                    tentativas += 1
                    # Exponencial: o Bling limita por segundo e uma espera fixa de 3s
                    # não sai do limite depois que ele já acumulou penalidade
                    espera = min(retry_delay * (2 ** (tentativas - 1)), 60)
                    logger.warning(f"429 ID {id} ({tentativas}/{max_retries}). Aguardando {espera}s...")
                    t.sleep(espera)
                    continue

                if r.status_code == 403:
                    tentativas += 1
                    logger.warning(f"403 (Cloudflare) ID {id} ({tentativas}/{max_retries})")
                    t.sleep(retry_delay * tentativas)
                    continue

                if r.status_code == 401:
                    logger.warning("401 no 2o nível — renovando token...")
                    refresh_access_token()
                    continue

                sucesso = True
                break

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                tentativas += 1
                logger.warning(f"Timeout ID {id} ({tentativas}/{max_retries})")
                t.sleep(retry_delay * tentativas)

        if not sucesso:
            logger.error(f"ID {id} falhou após {max_retries} tentativas, pulando")
            continue

        if r.status_code == 404:
            cancelados.append(id)
            t.sleep(0.5)

        elif r.status_code == 200:
            try:
                data = r.json()
                if 'data' in data:
                    detalhes.append(data['data'])
                    t.sleep(0.5)
            except ValueError:
                logger.error(f"JSON inválido para ID {id}")

        else:
            logger.error(f"Erro ID {id}: {r.status_code}")

    logger.info(f"2o nível concluído: {len(detalhes)} detalhados, {len(cancelados)} removidos (404)")
    return detalhes, cancelados


# ============================================================
#  COMPARAÇÃO — O que mudou desde a última execução?
# ============================================================

def carregar_fatos_periodo(total_dias):
    """Carrega os IDs e campos-chave da fatos_contasPagar dos últimos N dias."""

    query = f"""
    SELECT
        CAST(id AS STRING) AS id,
        CAST(situacao AS STRING) AS situacao,
        CAST(valor AS FLOAT64) AS valor,
        LEFT(CAST(vencimento AS STRING), 10) AS vencimento,
        {COLUNA_CONTROLE}
    FROM
        `{PROJECT_ID}.{BLING_DATASET}.fatos_contasPagar`
    WHERE
        dataEmissao >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {total_dias} DAY))
    """

    df = pandas_gbq.read_gbq(query, project_id=PROJECT_ID)
    logger.info(f"Fatos carregada: {len(df)} registros no período de {total_dias} dias")
    return df


def identificar_mudancas(df_api, df_fatos):
    """
    Compara dados da API (1o nível) com a fatos atual.
    Retorna:
        - ids_novos: contas que não existem na fatos
        - ids_alterados: contas que mudaram (situação, valor ou vencimento)
        - ids_desaparecidos: contas na fatos que não vieram da API (excluídas no Bling)
        - ids_inalterados: contas idênticas, não precisam de 2o nível
    """

    # Normalizar para comparação (apenas campos disponíveis no 1o nível)
    campos_chave = ['id', 'situacao', 'valor', 'vencimento']
    api = df_api[campos_chave].copy()
    api['id'] = api['id'].astype(str)
    api['situacao'] = api['situacao'].astype(str)
    api['valor'] = pd.to_numeric(api['valor'], errors='coerce')
    api['vencimento'] = api['vencimento'].astype(str).str[:10]

    fatos = df_fatos[campos_chave].copy()
    fatos['id'] = fatos['id'].astype(str)
    fatos['situacao'] = fatos['situacao'].astype(str)
    fatos['valor'] = pd.to_numeric(fatos['valor'], errors='coerce')
    fatos['vencimento'] = fatos['vencimento'].astype(str).str[:10]

    ids_api = set(api['id'])
    ids_fatos = set(fatos['id'])

    # Novos: na API mas não na fatos
    ids_novos = ids_api - ids_fatos

    # Desaparecidos: na fatos mas não na API
    ids_desaparecidos = ids_fatos - ids_api

    # Presentes em ambos — verificar se mudaram
    ids_comuns = ids_api & ids_fatos
    api_comuns = api[api['id'].isin(ids_comuns)].drop_duplicates(subset='id', keep='last').set_index('id')
    fatos_comuns = fatos[fatos['id'].isin(ids_comuns)].drop_duplicates(subset='id', keep='last').set_index('id')

    # Alinhar e comparar
    api_comuns, fatos_comuns = api_comuns.align(fatos_comuns, join='inner')
    diff = (api_comuns != fatos_comuns).any(axis=1)
    ids_alterados = set(diff[diff].index)
    ids_inalterados = set(diff[~diff].index)

    logger.info(f"Comparação: {len(ids_novos)} novos | {len(ids_alterados)} alterados | {len(ids_inalterados)} inalterados | {len(ids_desaparecidos)} desaparecidos")
    return list(ids_novos), list(ids_alterados), list(ids_desaparecidos), list(ids_inalterados)


def selecionar_fatia_refresh(ids_inalterados, df_fatos, limite=None):
    """Escolhe quais contas "inalteradas" serão reconferidas no 2o nível.

    O 1o nível só devolve id/situacao/valor/vencimento. Competencia, historico,
    categoria e portador mudam no Bling sem alterar nenhum desses campos, então a
    comparação nunca acusa diferença e a linha antiga é reescrita indefinidamente.

    A fatia é a das contas conferidas há mais tempo (nunca conferidas primeiro) —
    e não um sorteio por dia do calendário: o job roda Dom/Ter/Qui, e um slot do
    tipo `dia % N` cairia sempre nos mesmos restos, deixando o resto do universo
    eternamente de fora.
    """

    limite = REFRESH_POR_EXECUCAO if limite is None else limite

    if not ids_inalterados or limite <= 0:
        return []

    candidatos = df_fatos[df_fatos['id'].astype(str).isin(set(ids_inalterados))]

    if COLUNA_CONTROLE in candidatos.columns:
        candidatos = candidatos.sort_values(COLUNA_CONTROLE, na_position='first')
    else:
        logger.warning(f"Coluna {COLUNA_CONTROLE} ausente — refresh rotativo sem ordem de antiguidade")

    ids = candidatos['id'].astype(str).drop_duplicates().tolist()[:limite]
    logger.info(f"Refresh rotativo: {len(ids)} de {len(ids_inalterados)} contas inalteradas serão reconferidas")
    return ids


def garantir_coluna_controle():
    """Cria a coluna de controle na fatos se ainda não existir (idempotente)."""

    bq = bigquery.Client(project=PROJECT_ID)
    sql = f"""
    ALTER TABLE `{PROJECT_ID}.{BLING_DATASET}.fatos_contasPagar`
    ADD COLUMN IF NOT EXISTS {COLUNA_CONTROLE} TIMESTAMP
    """
    bq.query(sql).result()


# ============================================================
#  PROCESSAMENTO — Montar dataset final e substituir no BQ
# ============================================================

def processar_detalhes(detalhes_raw):
    """Flatten + transformações de tipos no resultado do 2o nível."""

    flatten_data = [flatten(d) for d in detalhes_raw]
    df = pd.DataFrame(flatten_data)

    if df.empty:
        return df

    df['dataEmissao'] = pd.to_datetime(df['dataEmissao'])
    df['vencimento'] = pd.to_datetime(df['vencimento'])
    df['vencimentoOriginal'] = pd.to_datetime(df['vencimentoOriginal'])
    df['competencia'] = pd.to_datetime(df['competencia'])

    df.drop(df.filter(regex='borderos|ocorrencia').columns, axis=1, inplace=True)

    convert_df = {
        "id": "string",
        "situacao": "string",
        "valor": float,
        "contato_id": "string",
        "formaPagamento_id": "string",
        "saldo": float,
        "numeroDocumento": "string",
        "historico": "string",
        "numeroBanco": "string",
        "portador_id": "string",
        "categoria_id": "string",
    }

    for col, dtype in convert_df.items():
        if col in df.columns:
            df[col] = df[col].astype(dtype)

    df = df.drop_duplicates(subset='id', keep='last')
    df[COLUNA_CONTROLE] = pd.Timestamp.now(tz='UTC')
    return df


def carregar_fatos_detalhes_inalterados(ids_inalterados):
    """Carrega os registros completos das contas inalteradas para reutilizar."""

    if not ids_inalterados:
        return pd.DataFrame()

    batch_size = 5000
    dfs = []

    for i in range(0, len(ids_inalterados), batch_size):
        batch = ids_inalterados[i:i + batch_size]
        ids_str = ", ".join([f"'{id}'" for id in batch])

        query = f"""
        SELECT *
        FROM `{PROJECT_ID}.{BLING_DATASET}.fatos_contasPagar`
        WHERE CAST(id AS STRING) IN ({ids_str})
        """
        df = pandas_gbq.read_gbq(query, project_id=PROJECT_ID)
        dfs.append(df)

    result = pd.concat(dfs, ignore_index=True) if dfs else pd.DataFrame()

    if not result.empty:
        result = result.drop_duplicates(subset='id', keep='last')

    logger.info(f"{len(result)} registros inalterados carregados da fatos")
    return result


def substituir_fatos(df_final, total_dias):
    """
    Remove TODOS os registros do período na fatos e insere os dados frescos.
    Contas que não vieram da API (deletadas do Bling) são automaticamente removidas.
    """

    bq = bigquery.Client(project=PROJECT_ID)

    # 1. Deletar registros do período (emissão dentro da janela)
    sql_delete = f"""
    DELETE FROM `{PROJECT_ID}.{BLING_DATASET}.fatos_contasPagar`
    WHERE dataEmissao >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {total_dias} DAY))
    """
    query = bq.query(sql_delete)
    query.result()
    logger.info(f"Registros do período de {total_dias} dias removidos da fatos")

    # 2. Inserir dados frescos
    if not df_final.empty:
        pandas_gbq.to_gbq(
            df_final,
            f'{BLING_DATASET}.fatos_contasPagar',
            project_id=PROJECT_ID,
            if_exists='append',
        )
        logger.info(f"{len(df_final)} registros inseridos na fatos")
    else:
        logger.warning("Nenhum registro para inserir na fatos")


# ============================================================
#  DISCORD
# ============================================================

def enviar_msg_discord(template):
    webhook_url = WEBHOOK_URL

    if not webhook_url:
        logger.warning("DISCORD_WEBHOOK_URL não configurada, pulando notificação.")
        return

    try:
        session.post(webhook_url, json={"content": template}, timeout=REQUEST_TIMEOUT)
    except Exception as e:
        logger.error(f"Erro ao enviar para Discord: {str(e)}")


# ============================================================
#  MAIN
# ============================================================

def main(request):
    try:
        logger.info("=" * 60)
        logger.info("Iniciando extração de contas a pagar do Bling")
        logger.info("=" * 60)

        # 1. Extrair TODAS as contas do 1o nível (situações 1-5)
        df_api = extrair_contas_primeiro_nivel(DIAS_EXTRACAO)

        if df_api.empty:
            logger.warning("Nenhuma conta retornada pela API. Abortando.")
            return "Nenhum dado"

        # 2. Carregar fatos atual do BQ para comparação incremental
        garantir_coluna_controle()
        try:
            df_fatos = carregar_fatos_periodo(DIAS_EXTRACAO)
        except Exception as e:
            logger.warning(f"Não foi possível carregar fatos do BQ: {e}. Buscando tudo da API.")
            df_fatos = pd.DataFrame()

        # 3. Identificar o que mudou — só busca 2o nível para novos e alterados
        if df_fatos.empty:
            ids_para_detalhar = df_api['id'].astype(str).tolist()
            ids_inalterados = []
            logger.info(f"Sem dados no BQ — buscando 2o nível para todos os {len(ids_para_detalhar)} IDs")
        else:
            ids_novos, ids_alterados, ids_desaparecidos, ids_inalterados = identificar_mudancas(df_api, df_fatos)

            # Parte dos "inalterados" é reconferida mesmo assim — o 1o nível não
            # enxerga competencia, historico, categoria nem portador
            ids_refresh = selecionar_fatia_refresh(ids_inalterados, df_fatos)
            em_refresh = set(ids_refresh)
            ids_inalterados = [i for i in ids_inalterados if i not in em_refresh]

            ids_para_detalhar = ids_novos + ids_alterados + ids_refresh
            logger.info(
                f"Buscando 2o nível para {len(ids_para_detalhar)} IDs "
                f"({len(ids_novos)} novos + {len(ids_alterados)} alterados + {len(ids_refresh)} refresh rotativo)")

        # 4. Buscar 2o nível apenas para novos e alterados
        if ids_para_detalhar:
            detalhes_raw, cancelados_404 = extrair_detalhes(ids_para_detalhar)
            df_detalhados = processar_detalhes(detalhes_raw)
            if cancelados_404:
                logger.info(f"{len(cancelados_404)} contas retornaram 404 (removidas/canceladas)")
        else:
            df_detalhados = pd.DataFrame()
            cancelados_404 = []
            logger.info("Nenhum ID novo ou alterado — pulando 2o nível")

        # 5. Carregar registros inalterados do BQ para reutilizar
        df_inalterados = carregar_fatos_detalhes_inalterados(ids_inalterados)

        # 6. Montar dataset final
        df_final = pd.concat([df_detalhados, df_inalterados], ignore_index=True)
        if not df_final.empty:
            df_final = df_final.drop_duplicates(subset='id', keep='last')

        logger.info(f"Dataset final: {len(df_final)} contas ({len(df_detalhados)} da API + {len(df_inalterados)} reutilizadas do BQ)")

        # 7. Substituir na fatos — DELETE período + INSERT tudo
        substituir_fatos(df_final, DIAS_EXTRACAO)

        logger.info("=" * 60)
        logger.info("Extração concluída com sucesso!")
        logger.info("=" * 60)

        enviar_msg_discord("✅ Script [bling-v3-contaspagar] rodou com sucesso")
        return "Sucesso"

    except Exception as e:
        logger.error(f"Erro: {str(e)}", exc_info=True)
        enviar_msg_discord(f"🔴 Script [bling-v3-contaspagar] falhou: {str(e)}")
        return "Erro"


if __name__ == "__main__":
    main(None)
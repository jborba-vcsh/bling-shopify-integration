# Importar bibliotecas

import dotenv
import json
import os
import logging
import pandas as pd
import pandas_gbq
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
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
base_url = 'https://www.bling.com.br/Api/v3'

# Timeout padrão para requisições (connect, read) em segundos
REQUEST_TIMEOUT = (10, 30)


def criar_session():
    """Cria uma sessão requests com retry automático e connection pooling."""
    session = requests.Session()
    retry_strategy = Retry(
        total=3,
        backoff_factor=2,  # 2s, 4s, 8s
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# Session global reutilizada por todas as funções
session = criar_session()


def pegar_tokens(secret_id, project_id):
    client = secretmanager.SecretManagerServiceClient()

    # Acessa a última versão do segredo
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(name=name)

    # Converte os dados do segredo de volta para JSON
    token_json = response.payload.data.decode("UTF-8")
    token_data = json.loads(token_json)

    # Retorna os tokens como um dicionário
    return token_data


# Exemplo de uso
tokens = pegar_tokens(SECRET_ID, PROJECT_ID)
ACCESS_TOKEN = tokens["access_token"]
REFRESH_TOKEN = tokens["refresh_token"]

# 1o Nível de extração

def pegar_contas_pagar_abertos(anos):

    contas_pagar = []
    limite = 100 # Máximo de registros permitidos por página
    situacao = 1
    retry_delay = 3

    try:
        logger.info(f"Começando extração de contas a pagar abertos ({anos} ano(s))")

        for i in range(anos):

            pagina = 1 # Resetar a cada loop para a primeira página

            if i == 0:
                dataEmissaoFinal = dt.date.today() - dt.timedelta(days=1)
                dataEmissaoInicial = dataEmissaoFinal - dt.timedelta(days=365)
            else: 
                dataEmissaoFinal = dt.date.today() - dt.timedelta(days=1) - dt.timedelta(days=365*i)
                dataEmissaoInicial = dataEmissaoFinal - dt.timedelta(days=365)
            
            logger.info(f"Extraindo dados de {dataEmissaoInicial} a {dataEmissaoFinal}")

            while True:

                headers = {
                    'Authorization': f'Bearer {ACCESS_TOKEN}',
                    "accept": "application/json",
                }

                params = {
                    'pagina': f'{pagina}',
                    'limite': f'{limite}',
                    'dataEmissaoInicial': f'{dataEmissaoInicial}', 
                    'dataEmissaoFinal': f'{dataEmissaoFinal}',
                    'situacao': f'{situacao}'
                }

                r = session.get(f'{base_url}/contas/pagar', headers=headers, params=params, timeout=REQUEST_TIMEOUT)
                data = r.json()

                # Lidar com possíveis retornos de erros
                if r.status_code == 429:
                    logger.warning(f"Muitas solicitações. Aguardando {retry_delay} segundos...")
                    t.sleep(retry_delay)

                elif len(data['data']) > 0:
                    data = data['data']
                    logger.info(f"Página {pagina} com {len(data)} contas extraída com sucesso!") 
                    flatten_data = [flatten(d) for d in data]
                    contas_pagar.extend(flatten_data)
                    pagina += 1
                    t.sleep(0.5) # Limite de 2 requisições por segundo

                else:
                    break

    except Exception as e:
        logger.error(f"Erro na extração de contas abertas: {str(e)}")

    return contas_pagar

def pegar_contas_pagar_pagos(anos):

    contas_pagar = []
    limite = 100 # Máximo de registros permitidos por página
    situacoes = [2, 3, 4, 5]
    retry_delay = 3

    try:
        
        for situacao in situacoes:

            for i in range(anos):

                pagina = 1 # Resetar a cada loop para a primeira página

                if i == 0:
                    dataEmissaoFinal = dt.date.today() - dt.timedelta(days=1)
                    dataEmissaoInicial = dataEmissaoFinal - dt.timedelta(days=365)
                else: 
                    dataEmissaoFinal = dt.date.today() - dt.timedelta(days=1) - dt.timedelta(days=365*i)
                    dataEmissaoInicial = dataEmissaoFinal - dt.timedelta(days=365)
                
                logger.info(f"Extraindo contas de situação {situacao} no período de {dataEmissaoInicial} a {dataEmissaoFinal}")

                while True:

                    headers = {
                        'Authorization': f'Bearer {ACCESS_TOKEN}',
                        "accept": "application/json",
                    }

                    params = {
                        'pagina': f'{pagina}',
                        'limite': f'{limite}',
                        'dataEmissaoInicial': f'{dataEmissaoInicial}', 
                        'dataEmissaoFinal': f'{dataEmissaoFinal}',
                        'situacao': f'{situacao}'
                    }

                    r = session.get(f'{base_url}/contas/pagar', headers=headers, params=params, timeout=REQUEST_TIMEOUT)
                    data = r.json()

                    # Lidar com possíveis retornos de erros
                    if r.status_code == 429:
                        logger.warning(f"Muitas solicitações. Aguardando {retry_delay} segundos...")
                        t.sleep(retry_delay)

                    elif len(data['data']) > 0:
                        data = data['data']
                        logger.info(f"Página {pagina} com {len(data)} contas extraída com sucesso!") 
                        flatten_data = [flatten(d) for d in data]
                        contas_pagar.extend(flatten_data)
                        pagina += 1
                        t.sleep(0.5) # Limite de 2 requisições por segundo

                    else:
                        break

    except Exception as e:
        logger.error(f"Erro na extração de contas pagas: {str(e)}")

    return contas_pagar

# Esse envio é para fazer a remoção de IDs extraídos que já existam na fatos_contasPagar, assim garantindo dados atualizados
def enviar_tempContas(data):

    pandas_gbq.to_gbq(data,
                    'bling_v3.temp_contasPagar',
                    project_id=PROJECT_ID,
                    if_exists='replace',
                    )
    
    logging.info("Dados enviados para o BigQuery com sucesso.")

    return "Sucesso!"

# 2o Nível de extração
def pegar_infos_contasPagarAbertas(df):
    detalhes_contasPagar = []
    contasPagar_cancelados = []
    retry_delay = 3
    max_retries = 3

    headers = {
        'Authorization': f'Bearer {ACCESS_TOKEN}'
    }

    total = len(df)
    logger.info(f"Iniciando 2o nível de extração para {total} contas")

    for idx, id in enumerate(df['id'], 1):
        
        if idx % 50 == 0:
            logger.info(f"Progresso: {idx}/{total} contas processadas")

        tentativas = 0
        sucesso = False

        while tentativas < max_retries:
            try:
                r = session.get(f'{base_url}/contas/pagar/{id}', headers=headers, timeout=REQUEST_TIMEOUT)
                
                if r.status_code == 429:
                    logger.warning(f"429 - Aguardando {retry_delay} segundos...")
                    t.sleep(retry_delay)
                    continue  # 429 NÃO conta como tentativa falha

                sucesso = True
                break

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                tentativas += 1
                logger.warning(f"Timeout/Conexão para ID {id} (tentativa {tentativas}/{max_retries}): {str(e)}")
                t.sleep(retry_delay * tentativas)  # Backoff progressivo

        if not sucesso:
            logger.error(f"ID {id} falhou após {max_retries} tentativas, pulando...")
            continue

        if r.status_code == 404:
            contasPagar_cancelados.append(id)
            logger.info(f'ID {id} não localizado (404) - será removido da fatos')
            t.sleep(0.5)

        elif r.status_code == 200 and r.content:

            try:
                data = r.json()

                if 'data' in data:
                    data = data['data']
                    detalhes_contasPagar.append(data)
                    t.sleep(0.5) # Limite de 2 requisições por segundo
                else:
                    logger.warning(f"ID {id} não retornou a chave 'data'.")

            except ValueError:
                logger.error(f"Resposta JSON inválida para ID {id}.")

        else:
            logger.error(f"Erro ao buscar ID {id}: {r.status_code} - {r.text}")

    logger.info(f"2o nível concluído: {len(detalhes_contasPagar)} detalhados, {len(contasPagar_cancelados)} cancelados/removidos")
    return detalhes_contasPagar, contasPagar_cancelados

# Envio de nova tabela temporária para aproveitar processamento do BQ e evitar SQL Injection caso fosse construído a query com iteração
def enviar_tempDetalhesContas(data):

    pandas_gbq.to_gbq(data,
                    'bling_v3.temp_contasPagar2',
                    project_id=PROJECT_ID,
                    if_exists='replace',
                    )
    
    logging.info("Dados enviados para o BigQuery com sucesso.")

    return "Sucesso!"

# Query para remover do fatos aquelas contas que acabamos de extrair, assim tendo uma atualização definitiva dos dados
def removerContasExtraidas():

    bq = bigquery.Client(project=PROJECT_ID)

    sql = f'''
    DELETE 
    FROM 
        `ninth-expanse-285514.bling_v3.fatos_contasPagar`
    WHERE id IN (
        SELECT id FROM `ninth-expanse-285514.bling_v3.temp_contasPagar2`
    );
    '''

    query = bq.query(sql)
    logging.info(f'Iniciando a query como {query.job_id}')
    query.result()

    return logging.info('Finalizada a remoção, seguindo para inclusão dos dados extraídos recentemente')

# Enviar para o BQ

def enviar_bq(data):

    pandas_gbq.to_gbq(data,
                    'bling_v3.fatos_contasPagar',
                    project_id=PROJECT_ID,
                    if_exists='append',
                    )
    
    logging.info("Dados enviados para o BigQuery com sucesso.")

    return "Sucesso!"

def enviar_msg_discord(template):

    #URL do Canal 'acomp_scripts'
    webhook_url = WEBHOOK_URL

    if not webhook_url:
        logger.warning("DISCORD_WEBHOOK_URL não configurada, pulando notificação Discord.")
        return "Webhook não configurado"
    
    data = {
        "content": template,
    }
    
    try:
        r = session.post(webhook_url, json=data, timeout=REQUEST_TIMEOUT)
        return "POST enviado para o Webhook do Discord"
    except Exception as e:
        logger.error(f"Erro ao enviar para Discord: {str(e)}")
        return "Erro ao enviar para Discord"

def main(request):
    try:
        # Extrair primeiro nível do contas a pagar até 3 anos atrás
        df_contasPagar_abertos = pd.DataFrame(pegar_contas_pagar_abertos(3))
        df_contasPagar_pagos = pd.DataFrame(pegar_contas_pagar_pagos(3))

        # Juntar os dois dataframes, remover IDs que possam estar duplicados por questão de período e transformar em string para evitar erros no envio para BQ
        df_contasPagar = pd.concat([df_contasPagar_pagos, df_contasPagar_abertos]).drop_duplicates('id')
        df_contasPagar = df_contasPagar.astype('str')

        # Gerar tabela com atualização diária das contas que foram extraídas na chamada API. Este envio que é essencial para a query_faltantes + query_alterados
        enviar_tempContas(df_contasPagar)

        # Gerar um dataframe com contas que não foram encontradas na fatos_contasPagar, mas nesta extração apareceu (Podem ser alterações ou até erros de entregabilidade da API)
        query_faltantes = f"""
        SELECT 
            id
        FROM 
            `ninth-expanse-285514.bling_v3.temp_contasPagar`
        WHERE 
            id NOT IN 
                (SELECT id
                FROM `ninth-expanse-285514.bling_v3.fatos_contasPagar`)
        """

        df_contasFaltantes = pandas_gbq.read_gbq(query_faltantes, project_id='ninth-expanse-285514')

        # Esta query serve para comparar as contasPagar da fatos com a extraída agora em relação de valor, vencimento. 
        ## Além disso a sua ultima condição garante que aquelas contas que estejam abertas ainda sejam reextraídas para lidar com provisões de impostos ou casos similares.
        query_alterados = f"""
        SELECT 
            main.id AS id,
            main.situacao AS old_situacao, temp.situacao AS new_situacao,
            main.valor AS old_valor, CAST(temp.valor AS float64) AS new_valor,
            LEFT(CAST(main.vencimento AS string),10) AS old_vencimento, LEFT(temp.vencimento,10) AS new_vencimento
        FROM 
            `ninth-expanse-285514.bling_v3.fatos_contasPagar` AS main
        JOIN 
            `ninth-expanse-285514.bling_v3.temp_contasPagar` AS temp
        ON 
            main.id = temp.id
        WHERE 
            main.situacao != temp.situacao
            OR main.valor != CAST(temp.valor AS float64)
            OR LEFT(CAST(main.vencimento AS string),10) != LEFT(temp.vencimento,10)
            #OR main.competencia >= '2024-01-01' AND main.situacao = '1'
        """

        df_contasAlteradas = pandas_gbq.read_gbq(query_alterados, project_id='ninth-expanse-285514')

        # Coletar aquelas contas que estão abertas, mas a competencia já passou

        query_abertosVencidos = f"""
        SELECT 
            id
        FROM 
            `ninth-expanse-285514.bling_v3.fatos_contasPagar`
        WHERE 
            situacao = '1'
            AND CURRENT_TIMESTAMP() > competencia
        """

        df_contasAbertasVencidas = pandas_gbq.read_gbq(query_abertosVencidos, project_id='ninth-expanse-285514')

        # Detectar contas que existem na fatos mas DESAPARECERAM da API (excluídas/removidas no Bling)
        # Limitado aos últimos 12 meses para evitar reprocessar histórico antigo
        query_desaparecidas = f"""
        SELECT 
            id
        FROM 
            `ninth-expanse-285514.{BLING_DATASET}.fatos_contasPagar`
        WHERE 
            CAST(id AS STRING) NOT IN 
                (SELECT CAST(id AS STRING)
                FROM `ninth-expanse-285514.{BLING_DATASET}.temp_contasPagar`)
            AND dataEmissao >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL 12 MONTH))
        """

        df_contasDesaparecidas = pandas_gbq.read_gbq(query_desaparecidas, project_id='ninth-expanse-285514')
        logger.info(f"Contas na fatos que não apareceram na API: {len(df_contasDesaparecidas)}")

        # Junta os resultados da query_faltantes + query_alterados + abertosVencidos + desaparecidas e retira duplicados
        df_contasPagar_alteradosVencidos = pd.concat([df_contasFaltantes, df_contasAlteradas, df_contasAbertasVencidas, df_contasDesaparecidas]).drop_duplicates('id')

        # Extrair segundo nível do contas a pagar -- maiores detalhes das contas
        df_detalhesContasPagar, df_contasPagar_cancelados = pegar_infos_contasPagarAbertas(df_contasPagar_alteradosVencidos)

        # Retirar aninhações
        flatten_df = [flatten(d) for d in df_detalhesContasPagar]

        # Gerar dataframe
        df = pd.DataFrame(flatten_df)
        df_cancelados = pd.DataFrame(df_contasPagar_cancelados, columns=['id'])

        # Transformações dtypes + normalização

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

        df = df.astype(convert_df)

        # Juntar IDs de contas com informação que sofreu atualização e canceladas
        df_concatCanceladosAlterados = pd.concat([df, df_cancelados])

        # Gerar tabela temporaria para fazer remoção de forma rápida pelo processamento do BQ
        # O objetivo dessa tabela vai ser dar base para a próxima query
        enviar_tempDetalhesContas(df_concatCanceladosAlterados)

        # Remover registros de contas pagar antigos pelo ID dos que foram extraídos
        removerContasExtraidas()

        # Deduplicar antes do append para evitar registros duplicados na fatos
        df = df.drop_duplicates(subset='id', keep='last')
        logger.info(f"Total de {len(df)} contas a enviar para a fatos (após deduplicação)")

        # Append dos dados extraídos no momento mais atualizado
        enviar_bq(df)

        # Remover tabelas temporárias
        cleanup_query = "DROP TABLE IF EXISTS `bling_v3.temp_contasPagar`"
        result = pandas_gbq.read_gbq(cleanup_query, project_id=PROJECT_ID)
        print(result)

        cleanup_query = "DROP TABLE IF EXISTS `bling_v3.temp_contasPagar2`"
        result = pandas_gbq.read_gbq(cleanup_query, project_id=PROJECT_ID)
        print(result)

        template = f"✅ Script [bling-v3-contaspagar] rodou com sucesso"
        enviar_msg_discord(template)
        return "Todas as etapas dessa função foram concluídas com sucesso"

    except Exception as e:
        print(f"Um erro aconteceu: {str(e)}")
        template = f"🔴 Script [bling-v3-contaspagar]. \nUm erro aconteceu ao rodar o script: {str(e)}"
        enviar_msg_discord(template)
        return "Erro"

if __name__ == "__main__":
    main(None)
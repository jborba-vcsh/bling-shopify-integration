import dotenv
import json
import os
import logging
import pandas as pd
import pandas_gbq
import requests
import datetime as dt
import time as t
from google.cloud import bigquery, secretmanager
from flatten_json import flatten
from base64 import b64encode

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
INTERVALO_DATA_INICIAL = dt.date.today() - dt.timedelta(days=3)
INTERVALO_DATA_FINAL = dt.date.today()  # Incluir o dia atual

# Salvar link base para as chamadas API no Bling V3
base_url = 'https://www.bling.com.br/Api/v3'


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


def pegar_notas_fiscais():

    notas_fiscais = []
    pagina = 1 # Valor Default
    limite = 100 # Máximo de registros permitidos por página
    dataEmissaoFinal = INTERVALO_DATA_FINAL
    dataEmissaoInicial = INTERVALO_DATA_INICIAL
    # Incluir situação 0 (Emitida DANFE/Pendente) além das autorizadas
    situacoes = [0, 1, 2, 5, 6, 7]  # 0=Pendente/Emitida DANFE, 1=Autorizada, 2=Em processamento, 5=Denegada, 6=Inutilizada, 7=Cancelada
    tipos = [0, 1] #0 - Entrada | 1 - Saída
    retry_delay = 3

    try:
        for tipo in tipos:
            print(f"Extraindo notas fiscais do tipo {tipo}")
            for situacao in situacoes:
                print(f"Extraindo notas fiscais da situação {situacao}")
                while True:
                    headers = {
                        'Authorization': f'Bearer {ACCESS_TOKEN}'
                    }

                    params = {
                        'pagina': f'{pagina}',
                        'limite': f'{limite}',
                        'dataEmissaoInicial': f'{dataEmissaoInicial} 00:00:00', 
                        'dataEmissaoFinal': f'{dataEmissaoFinal} 23:59:59',
                        'tipo': f'{tipo}',
                        'situacao': f'{situacao}'
                    }

                    r = requests.get(f'{base_url}/nfe', headers=headers, params=params)
                    data = r.json()
                    print(data)

                    # Lidar com possíveis retornos de erros
                    if r.status_code == 429:
                        print(f"Muitas solicitações. Aguardando {retry_delay} segundos antes de tentar novamente...")
                        t.sleep(retry_delay)  # Espera o tempo de espera antes de tentar novamente

                    elif len(data['data']) > 0:
                        data = data['data']
                        print(f"Página {pagina} com {len(data)} notas fiscais extraídas com sucesso!")
                        flatten_data = [flatten(d) for d in data]
                        notas_fiscais.extend(flatten_data)
                        pagina += 1
                        t.sleep(1/3)

                    else:
                        r.status_code
                        break

    except Exception as e:
        print(f"Ocorreu um erro na requisição: {str(e), str(r.status_code)}")

    return notas_fiscais


def processar_notas_fiscais():
    """Função principal para extrair notas fiscais"""
    logger.info("Iniciando extração de notas fiscais")
    df_notas_fiscais = pd.DataFrame(pegar_notas_fiscais())
    
    if df_notas_fiscais.empty:
        logger.warning("Nenhuma nota fiscal encontrada")
        return
    
    logger.info(f"Total de {len(df_notas_fiscais)} notas fiscais extraídas")
    pandas_gbq.to_gbq(df_notas_fiscais, f'{BLING_DATASET}.raw_notas_fiscais', 
                      project_id=PROJECT_ID, if_exists='replace')
    logger.info("Notas fiscais salvas no BigQuery com sucesso")
    return df_notas_fiscais


def pegar_detalhes_notas_fiscais(df):
    retry_delay = 1
    detalhes_notas_fiscais = []
    for id in df['id']:
        headers = {
            'Authorization': f'Bearer {ACCESS_TOKEN}'
        }
        r = requests.get(f'{base_url}/nfe/{id}', headers=headers)

        if r.status_code == 200:
            try:
                data = r.json()['data']
                detalhes_notas_fiscais.append(data)
                print(f"Nota fiscal {id} extraída com sucesso!")
                t.sleep(1/3)
            except (KeyError, ValueError) as e:
                print(f"Erro ao processar JSON da nota fiscal {id}: {str(e)}")
                continue

        elif r.status_code == 429:
            print(f"Muitas solicitações. Aguardando {retry_delay} segundos antes de tentar novamente...")
            t.sleep(retry_delay)
            # Tentar novamente esta nota
            continue

        else:
            print(f"Erro ao pegar detalhes da nota fiscal {id}: {r.status_code} {r.text}")
            continue  # Continuar com a próxima nota ao invés de retornar None

    return detalhes_notas_fiscais


def processar_detalhes_notas_fiscais(df_notas_fiscais):
    """Função para processar detalhes das notas fiscais"""
    logger.info("Iniciando extração de detalhes das notas fiscais")
    
    # CORREÇÃO: Processar TODAS as notas sem filtro
    # O filtro anterior causava perda de dados importantes
    df_detalhes_notas_fiscais = pd.DataFrame(pegar_detalhes_notas_fiscais(df_notas_fiscais))
    
    if df_detalhes_notas_fiscais.empty:
        logger.warning("Nenhum detalhe de nota fiscal encontrado")
        return
    
    # Expandir itens
    df_detalhes_notas_fiscais = df_detalhes_notas_fiscais.explode('itens').reset_index()
    
    df2 = df_detalhes_notas_fiscais
    colunas = ['contato', 'situacao', 'loja', 'desconto', 'categoria',
               'tributacao', 'itens', 'transporte', 'vendedor', 
               'intermediador', 'taxas']
    
    # Abre as colunas que tiveram retorno em dicionário
    for col in colunas:
        if col in df2.columns:
            expanded_cols = df2[col].apply(pd.Series)
            expanded_cols = expanded_cols.add_prefix(f'{col}_')
            df2 = pd.concat([df2.drop(columns=[col]), expanded_cols], axis=1)
    
    # Remover colunas desnecessárias
    df2 = df2.drop(columns=['itens_0', 'optanteSimplesNacional', 'transporte'], errors='ignore')
    
    logger.info(f"Total de {len(df2)} detalhes de notas fiscais processados")
    pandas_gbq.to_gbq(df2, f'{BLING_DATASET}.raw_detalhes_notas_fiscais', 
                      project_id=PROJECT_ID, if_exists='replace')
    logger.info("Detalhes das notas fiscais salvos no BigQuery com sucesso")


def main():
    """Função principal"""
    try:
        logger.info("=== Iniciando processamento de notas fiscais do Bling ===")
        
        # Processar notas fiscais
        df_notas_fiscais = processar_notas_fiscais()
        
        if df_notas_fiscais is not None and not df_notas_fiscais.empty:
            # Processar detalhes
            processar_detalhes_notas_fiscais(df_notas_fiscais)
        
        logger.info("=== Processamento concluído com sucesso ===")
        
    except Exception as e:
        logger.error(f"Erro durante o processamento: {str(e)}", exc_info=True)
        raise


if __name__ == "__main__":
    main()


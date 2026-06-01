"""
Script de diagnóstico para investigar por que a conta com idBling 23675586855
não teve sua exclusão/cancelamento detectado pelo script contas_pagar.py
"""

import dotenv
import json
import os
import pandas as pd
import pandas_gbq
import requests
import datetime as dt
from google.cloud import bigquery, secretmanager

dotenv.load_dotenv()

SECRET_ID = os.getenv('GCP_BLING_SECRET')
PROJECT_ID = os.getenv('GCP_PROJECT_ID')
BLING_DATASET = os.getenv('BLING_DATASET', 'bling_v3')
base_url = 'https://www.bling.com.br/Api/v3'

ID_INVESTIGADO = '23675586855'

def pegar_tokens(secret_id, project_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(name=name)
    token_json = response.payload.data.decode("UTF-8")
    return json.loads(token_json)

tokens = pegar_tokens(SECRET_ID, PROJECT_ID)
ACCESS_TOKEN = tokens["access_token"]

def separador(titulo):
    print(f"\n{'='*60}")
    print(f"  {titulo}")
    print(f"{'='*60}\n")

# ─────────────────────────────────────────────
# 1. Estado atual na fatos_contasPagar
# ─────────────────────────────────────────────
separador("1. Estado atual na fatos_contasPagar (BQ)")

query = f"""
SELECT id, situacao, valor, vencimento, competencia, dataEmissao, contato_id
FROM `{PROJECT_ID}.{BLING_DATASET}.fatos_contasPagar`
WHERE CAST(id AS STRING) = '{ID_INVESTIGADO}'
"""
df_fatos = pandas_gbq.read_gbq(query, project_id=PROJECT_ID)

if df_fatos.empty:
    print(f"  ID {ID_INVESTIGADO} NÃO existe na fatos_contasPagar.")
else:
    print(f"  Encontrados {len(df_fatos)} registro(s):")
    print(df_fatos.to_string(index=False))
    if len(df_fatos) > 1:
        print(f"\n  ⚠️  DUPLICADO! Existem {len(df_fatos)} linhas para esse ID.")

# ─────────────────────────────────────────────
# 2. Verificar na API do Bling o estado atual
# ─────────────────────────────────────────────
separador("2. Estado atual na API do Bling")

headers = {'Authorization': f'Bearer {ACCESS_TOKEN}'}
r = requests.get(f'{base_url}/contas/pagar/{ID_INVESTIGADO}', headers=headers)

print(f"  Status HTTP: {r.status_code}")
if r.status_code == 200:
    data = r.json().get('data', {})
    print(f"  Situação: {data.get('situacao')}")
    print(f"  Valor: {data.get('valor')}")
    print(f"  Vencimento: {data.get('vencimento')}")
    print(f"  Data Emissão: {data.get('dataEmissao')}")
    print(f"  Competência: {data.get('competencia')}")
    print(f"  JSON completo: {json.dumps(data, indent=2, ensure_ascii=False)}")
elif r.status_code == 404:
    print(f"  ❌ ID {ID_INVESTIGADO} retornou 404 - Foi EXCLUÍDO/REMOVIDO do Bling.")
    print(f"  Resposta: {r.text}")
else:
    print(f"  Resposta inesperada: {r.status_code} - {r.text}")

# ─────────────────────────────────────────────
# 3. Simular a lógica de datas do 1o nível
#    para ver se o período de emissão da conta
#    cai no "buraco" do bug do range(3)
# ─────────────────────────────────────────────
separador("3. Verificação do bug de datas (range(3))")

if not df_fatos.empty:
    data_emissao = pd.to_datetime(df_fatos['dataEmissao'].iloc[0]).date()
    print(f"  Data de emissão da conta: {data_emissao}")
else:
    data_emissao = None
    print("  Sem data de emissão (conta não está no BQ). Pulando simulação.")

print(f"\n  Períodos extraídos pela lógica ATUAL (bugada) com range(3):")
for i in range(3):
    if i == 1:
        fim = dt.date.today() - dt.timedelta(days=1)
        inicio = fim - dt.timedelta(days=365)
    else:
        fim = dt.date.today() - dt.timedelta(days=1) - dt.timedelta(days=365*i)
        inicio = fim - dt.timedelta(days=365)
    
    coberta = ""
    if data_emissao and inicio <= data_emissao <= fim:
        coberta = " ✅ (conta COBERTA)"
    elif data_emissao:
        coberta = " ❌ (conta NÃO coberta)"
    
    print(f"  i={i}: {inicio} → {fim}{coberta}")

print(f"\n  Períodos que DEVERIAM ser extraídos (lógica corrigida):")
for i in range(3):
    if i == 0:
        fim = dt.date.today() - dt.timedelta(days=1)
        inicio = fim - dt.timedelta(days=365)
    else:
        fim = dt.date.today() - dt.timedelta(days=1) - dt.timedelta(days=365*i)
        inicio = fim - dt.timedelta(days=365)
    
    coberta = ""
    if data_emissao and inicio <= data_emissao <= fim:
        coberta = " ✅ (conta COBERTA)"
    elif data_emissao:
        coberta = " ❌ (conta NÃO coberta)"
    
    print(f"  i={i}: {inicio} → {fim}{coberta}")

# ─────────────────────────────────────────────
# 4. Verificar query_abertosVencidos
#    (última chance de detecção)
# ─────────────────────────────────────────────
separador("4. Seria pega pela query_abertosVencidos?")

if not df_fatos.empty:
    situacao = str(df_fatos['situacao'].iloc[0])
    competencia = pd.to_datetime(df_fatos['competencia'].iloc[0])
    agora = dt.datetime.now()
    
    print(f"  Situação na fatos: '{situacao}'")
    print(f"  Competência: {competencia}")
    print(f"  Agora: {agora}")
    
    if situacao == '1' and agora > competencia:
        print(f"  ✅ SIM — seria detectada por query_abertosVencidos (situacao='1' e competência já passou)")
    elif situacao != '1':
        print(f"  ❌ NÃO — situação é '{situacao}', não '1'. query_abertosVencidos só captura situação='1'")
    else:
        print(f"  ❌ NÃO — competência ainda não passou")
else:
    print("  Conta não está no BQ, não se aplica.")

# ─────────────────────────────────────────────
# 5. Verificar se a API retorna a conta nas
#    listagens por situação (1o nível)
# ─────────────────────────────────────────────
separador("5. Busca direta na API por situação")

if not df_fatos.empty and data_emissao:
    for sit in [1, 2, 3, 4, 5]:
        params = {
            'pagina': '1',
            'limite': '100',
            'dataEmissaoInicial': str(data_emissao),
            'dataEmissaoFinal': str(data_emissao),
            'situacao': str(sit)
        }
        r = requests.get(f'{base_url}/contas/pagar', headers=headers, params=params)
        
        if r.status_code == 200:
            registros = r.json().get('data', [])
            ids = [str(reg.get('id', '')) for reg in registros]
            encontrado = ID_INVESTIGADO in ids
            print(f"  Situação {sit}: {len(registros)} registros | ID encontrado: {'✅ SIM' if encontrado else '❌ NÃO'}")
        else:
            print(f"  Situação {sit}: Erro HTTP {r.status_code}")
else:
    print("  Sem data de emissão para buscar na API. Pulando.")

# ─────────────────────────────────────────────
# 6. Resumo
# ─────────────────────────────────────────────
separador("6. RESUMO DO DIAGNÓSTICO")

print(f"  ID investigado: {ID_INVESTIGADO}")
print(f"  Registros na fatos_contasPagar: {len(df_fatos)}")
if len(df_fatos) > 1:
    print(f"  ⚠️  PROBLEMA: Há duplicatas na tabela fatos!")

if not df_fatos.empty and data_emissao:
    # Checar se cai no buraco
    # Buraco = entre (hoje-1-365) e (hoje-1-730) — 2o ano
    buraco_inicio = dt.date.today() - dt.timedelta(days=1) - dt.timedelta(days=730)
    buraco_fim = dt.date.today() - dt.timedelta(days=1) - dt.timedelta(days=365)
    
    if buraco_inicio <= data_emissao <= buraco_fim:
        print(f"  ⚠️  PROBLEMA: Data de emissão ({data_emissao}) está no 'buraco' do bug de datas!")
        print(f"     O 2o ano ({buraco_inicio} a {buraco_fim}) nunca é extraído pela lógica atual.")

print("\n  Possíveis causas para não detecção:")
print("  1. Bug de datas: intervalo do 2o ano nunca extraído (i=0 e i=1 cobrem o mesmo período)")
print("  2. Conta excluída/cancelada não aparece em nenhuma situação [1-5] na API → não entra na temp")
print("  3. Sem deduplicação antes do APPEND → insere duplicatas na fatos")
print("  4. query_abertosVencidos só pega situação='1' → contas com outra situação não são reavaliadas")

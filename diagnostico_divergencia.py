"""
Diagnóstico de divergência: BQ (36267.40) vs Bling UI (39581.03)
Categoria: Manutenções (8359895813) - Agosto 2025 - Pagas
"""
import dotenv, os, json, pandas as pd, pandas_gbq, requests, time
from google.cloud import secretmanager
from flatten_json import flatten

dotenv.load_dotenv()

SECRET_ID = os.getenv('GCP_BLING_SECRET')
PROJECT_ID = os.getenv('GCP_PROJECT_ID')
base_url = 'https://www.bling.com.br/Api/v3'

def pegar_tokens(secret_id, project_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(name=name)
    return json.loads(response.payload.data.decode("UTF-8"))

tokens = pegar_tokens(SECRET_ID, PROJECT_ID)
headers = {'Authorization': f'Bearer {tokens["access_token"]}', 'accept': 'application/json'}

print("=" * 70)
print("DIAGNÓSTICO DE DIVERGÊNCIA - Categoria Manutenções - Agosto 2025")
print("=" * 70)

# ==========================================
# PARTE 1: Verificar BQ com diferentes datas
# ==========================================
print("\n--- PARTE 1: Query BQ por diferentes campos de data ---\n")

queries = {
    "competencia": """
        SELECT COUNT(*) as qtd, SUM(valor) as total
        FROM `{proj}.bling_v3.fatos_contasPagar`
        WHERE DATE(competencia) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
        AND categoria_id = '8359895813'
    """,
    "vencimento": """
        SELECT COUNT(*) as qtd, SUM(valor) as total
        FROM `{proj}.bling_v3.fatos_contasPagar`
        WHERE DATE(vencimento) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
        AND categoria_id = '8359895813'
    """,
    "dataEmissao": """
        SELECT COUNT(*) as qtd, SUM(valor) as total
        FROM `{proj}.bling_v3.fatos_contasPagar`
        WHERE DATE(dataEmissao) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
        AND categoria_id = '8359895813'
    """,
    "competencia + Pagas (sit=1)": """
        SELECT COUNT(*) as qtd, SUM(valor) as total
        FROM `{proj}.bling_v3.fatos_contasPagar`
        WHERE DATE(competencia) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
        AND categoria_id = '8359895813'
        AND situacao = '1'
    """,
    "vencimento + Pagas (sit=1)": """
        SELECT COUNT(*) as qtd, SUM(valor) as total
        FROM `{proj}.bling_v3.fatos_contasPagar`
        WHERE DATE(vencimento) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
        AND categoria_id = '8359895813'
        AND situacao = '1'
    """,
    "dataEmissao + Pagas (sit=1)": """
        SELECT COUNT(*) as qtd, SUM(valor) as total
        FROM `{proj}.bling_v3.fatos_contasPagar`
        WHERE DATE(dataEmissao) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
        AND categoria_id = '8359895813'
        AND situacao = '1'
    """,
}

for nome, q in queries.items():
    df = pandas_gbq.read_gbq(q.format(proj=PROJECT_ID), project_id=PROJECT_ID)
    qtd = df['qtd'].iloc[0]
    total = df['total'].iloc[0]
    total_str = f"R$ {total:,.2f}" if total else "R$ 0.00"
    match = " ✅ MATCH!" if total and abs(total - 39581.03) < 1 else ""
    print(f"  {nome:40s} → {qtd:4d} contas | {total_str}{match}")


# ==========================================
# PARTE 2: Que situações existem nessa categoria/período?
# ==========================================
print("\n--- PARTE 2: Distribuição por situação (competencia agosto) ---\n")

q2 = """
    SELECT situacao, COUNT(*) as qtd, SUM(valor) as total
    FROM `{proj}.bling_v3.fatos_contasPagar`
    WHERE DATE(competencia) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
    AND categoria_id = '8359895813'
    GROUP BY situacao
    ORDER BY situacao
""".format(proj=PROJECT_ID)

df2 = pandas_gbq.read_gbq(q2, project_id=PROJECT_ID)
for _, row in df2.iterrows():
    sit_nomes = {'1': 'Paga', '2': 'Em aberto', '3': 'Cancelada', '4': 'Parcial', '5': 'Devolvida'}
    nome = sit_nomes.get(str(row['situacao']), 'Desconhecida')
    print(f"  Situação {row['situacao']} ({nome:12s}): {row['qtd']:4d} contas | R$ {row['total']:,.2f}")


# ==========================================
# PARTE 3: Verificar se há duplicatas nessa categoria
# ==========================================
print("\n--- PARTE 3: Verificar duplicatas ---\n")

q3 = """
    SELECT id, COUNT(*) as cnt
    FROM `{proj}.bling_v3.fatos_contasPagar`
    WHERE DATE(competencia) BETWEEN DATE(2025,8,1) AND DATE(2025,8,31)
    AND categoria_id = '8359895813'
    GROUP BY id
    HAVING cnt > 1
""".format(proj=PROJECT_ID)

df3 = pandas_gbq.read_gbq(q3, project_id=PROJECT_ID)
if df3.empty:
    print("  Nenhuma duplicata encontrada ✅")
else:
    print(f"  ⚠️ {len(df3)} IDs com duplicatas!")
    print(df3.head(10))


# ==========================================
# PARTE 4: Buscar na API Bling diretamente
# ==========================================
print("\n--- PARTE 4: Contar na API Bling (Pagas, Agosto 2025, categoria) ---\n")

# A API do Bling não filtra diretamente por categoria, então vamos buscar
# todas as pagas de agosto e filtrar localmente

contas = []
pagina = 1
enquanto = True

while enquanto:
    params = {
        'pagina': str(pagina),
        'limite': '100',
        'dataEmissaoInicial': '2025-08-01',
        'dataEmissaoFinal': '2025-08-31',
        'situacao': '1',  # Pagas
    }
    r = requests.get(f'{base_url}/contas/pagar', headers=headers, params=params, timeout=(10, 30))
    
    if r.status_code == 429:
        time.sleep(3)
        continue
    
    data = r.json()
    registros = data.get('data', [])
    
    if registros:
        flat = [flatten(d) for d in registros]
        contas.extend(flat)
        pagina += 1
        time.sleep(0.5)
    else:
        enquanto = False

df_api = pd.DataFrame(contas)
if not df_api.empty:
    df_api = df_api.drop_duplicates(subset='id', keep='last')
    
    # Filtrar pela categoria
    df_api['categoria_id'] = df_api.get('categoria_id', pd.Series(dtype=str)).astype(str)
    df_cat = df_api[df_api['categoria_id'] == '8359895813']
    
    print(f"  API Bling (Pagas, dataEmissao agosto): total = {len(df_api)} contas")
    print(f"  API Bling (Pagas, dataEmissao agosto, cat 8359895813): {len(df_cat)} contas | R$ {df_cat['valor'].sum():,.2f}")

    # Agora verificar: existem contas da categoria que NÃO estão no BQ?
    ids_api = set(df_cat['id'].astype(str))
    
    if ids_api:
        ids_str = ", ".join([f"'{i}'" for i in ids_api])
        q_check = f"""
            SELECT CAST(id AS STRING) as id
            FROM `{PROJECT_ID}.bling_v3.fatos_contasPagar`
            WHERE CAST(id AS STRING) IN ({ids_str})
        """
        df_bq = pandas_gbq.read_gbq(q_check, project_id=PROJECT_ID)
        ids_bq = set(df_bq['id'].astype(str))
        
        faltantes = ids_api - ids_bq
        if faltantes:
            print(f"\n  ⚠️ {len(faltantes)} contas da API que NÃO existem no BQ:")
            for fid in sorted(faltantes):
                row = df_cat[df_cat['id'].astype(str) == fid].iloc[0]
                print(f"    ID {fid}: R$ {row['valor']:.2f} | sit={row.get('situacao','-')} | venc={row.get('vencimento','-')}")
        else:
            print(f"\n  Todas as {len(ids_api)} contas da API existem no BQ ✅")

# ==========================================
# PARTE 5: A UI do Bling pode usar vencimento, não dataEmissao
# O filtro de data na UI "01/08/2025 até 31/08/2025" - verificar
# ==========================================
print("\n--- PARTE 5: API com vencimento em agosto (Pagas, cat Manutenções) ---\n")

contas2 = []
pagina = 1

while True:
    params = {
        'pagina': str(pagina),
        'limite': '100',
        'dataVencimentoInicial': '2025-08-01',
        'dataVencimentoFinal': '2025-08-31',
        'situacao': '1',  # Pagas
    }
    r = requests.get(f'{base_url}/contas/pagar', headers=headers, params=params, timeout=(10, 30))
    
    if r.status_code == 429:
        time.sleep(3)
        continue
    
    data = r.json()
    registros = data.get('data', [])
    
    if registros:
        flat = [flatten(d) for d in registros]
        contas2.extend(flat)
        pagina += 1
        time.sleep(0.5)
    else:
        break

df_api2 = pd.DataFrame(contas2)
if not df_api2.empty:
    df_api2 = df_api2.drop_duplicates(subset='id', keep='last')
    df_api2['categoria_id'] = df_api2.get('categoria_id', pd.Series(dtype=str)).astype(str)
    df_cat2 = df_api2[df_api2['categoria_id'] == '8359895813']
    
    total_venc = df_cat2['valor'].sum() if not df_cat2.empty else 0
    print(f"  API Bling (Pagas, vencimento agosto): total = {len(df_api2)} contas")
    print(f"  API Bling (Pagas, vencimento agosto, cat 8359895813): {len(df_cat2)} contas | R$ {total_venc:,.2f}")
    
    match_v = " ✅ MATCH!" if abs(total_venc - 39581.03) < 1 else ""
    print(f"  Diferença para Bling UI: R$ {total_venc - 39581.03:,.2f}{match_v}")
else:
    print("  Nenhuma conta encontrada com vencimento em agosto")

# ==========================================
# PARTE 6: IDs que estão na busca por vencimento mas não na de dataEmissao
# ==========================================
print("\n--- PARTE 6: Contas cat Manutenções pagas com vencimento agosto MAS dataEmissao fora de agosto ---\n")

if not df_api2.empty and not df_api.empty and not df_cat2.empty:
    ids_venc = set(df_cat2['id'].astype(str))
    ids_emissao = set(df_cat['id'].astype(str)) if not df_cat.empty else set()
    
    somente_venc = ids_venc - ids_emissao
    if somente_venc:
        print(f"  {len(somente_venc)} contas com vencimento em agosto mas dataEmissao FORA de agosto:")
        for fid in sorted(somente_venc):
            row = df_cat2[df_cat2['id'].astype(str) == fid].iloc[0]
            print(f"    ID {fid}: R$ {row['valor']:.2f} | venc={row.get('vencimento','-')}")
        
        total_diff = sum(float(df_cat2[df_cat2['id'].astype(str) == fid].iloc[0]['valor']) for fid in somente_venc)
        print(f"\n  Soma dessas contas 'fora': R$ {total_diff:,.2f}")
        print(f"  Diferença BQ vs Bling UI: R$ {39581.03 - 36267.40:,.2f}")
    else:
        print("  Todos os IDs coincidem entre vencimento e dataEmissao")

print("\n" + "=" * 70)
print("FIM DO DIAGNÓSTICO")
print("=" * 70)

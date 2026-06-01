# -*- coding: utf-8 -*-
"""
corrigir_transportadoras.py
Corrige a transportadora dos pedidos que entraram errado nos últimos 2 dias.
Afetados: pedidos com frete 'Gol' ou 'Azul' que foram registrados com Correios PAC.

Execução local: python corrigir_transportadoras.py
"""
import os, json, time, requests, datetime as dt
import pandas as pd
from dotenv import load_dotenv
from google.cloud import secretmanager, bigquery
from zoneinfo import ZoneInfo

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────
PROJECT_ID   = 'ninth-expanse-285514'
BQ_DATASET   = 'bling_v3'
SAO_PAULO_TZ = ZoneInfo('America/Sao_Paulo')
DIAS         = 30  # últimos N dias (cobre janela completa do bug)
DRY_RUN      = False  # True = só mostra o que faria, False = corrige de verdade

# Mapeamento title (lowercase) → (bling_contato_id, servico_alias)
CARRIER_MAP = {
    'gol':    (3001632100,  'FRENET_E-GOLLOG'),
    'azul':   (10776049350, 'FRENET_AZUL'),
    # adicione outros se necessário:
    # 'sedex': (18137862858, 'FRENET_CORREIOS_SEDEX'),
    # 'pac':   (18137860961, 'FRENET_CORREIOS_PAC'),
}

SHOPIFY_URL = 'https://yuu90p-gz.myshopify.com/admin/api/2025-07/graphql.json'

# ── Secrets ───────────────────────────────────────────────────────────────────
def get_secret(name):
    c = secretmanager.SecretManagerServiceClient()
    r = c.access_secret_version(request={'name': f'projects/{PROJECT_ID}/secrets/{name}/versions/latest'})
    return r.payload.data.decode('utf-8')

raw_bling = os.getenv('BLING_ACCESS_TOKEN') or get_secret('bling-tokens')
try:
    tok = json.loads(raw_bling)
    bling_token = tok.get('access_token') or tok.get('token') or list(tok.values())[0]
except Exception:
    bling_token = raw_bling.strip()

raw_sh = os.getenv('SHOPIFY') or get_secret('shopify')
try:
    sh = json.loads(raw_sh)
    shopify_token = sh.get('token') or sh.get('access_token') or list(sh.values())[0]
except Exception:
    shopify_token = raw_sh.strip()

BLING_HEADERS   = {'Authorization': f'Bearer {bling_token}', 'Accept': 'application/json', 'Content-Type': 'application/json'}
SHOPIFY_HEADERS = {'X-Shopify-Access-Token': shopify_token, 'Content-Type': 'application/json'}

bq = bigquery.Client(project=PROJECT_ID)

# ── Etapa 1: Buscar no Shopify pedidos Gol/Azul dos últimos DIAS dias ─────────
print("=" * 60)
print(f"ETAPA 1: Pedidos Gol/Azul no Shopify (últimos {DIAS} dias)")
print("=" * 60)

since = (dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=DIAS)).strftime('%Y-%m-%dT00:00:00-03:00')

QUERY = """
query($cursor: String) {
  orders(first: 100, after: $cursor, query: "created_at:>%s") {
    edges {
      node {
        id
        name
        createdAt
        shippingLines(first: 3) {
          edges { node { title } }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""" % since

candidatos = []  # {shopify_id, order_name, shipping_title}
cursor = None
page = 0
while True:
    page += 1
    resp = requests.post(SHOPIFY_URL, headers=SHOPIFY_HEADERS,
                         json={'query': QUERY, 'variables': {'cursor': cursor}})
    data = resp.json()
    orders = data.get('data', {}).get('orders', {})
    for edge in orders.get('edges', []):
        node = edge['node']
        for sl in (node.get('shippingLines') or {}).get('edges', []):
            title = (sl['node'].get('title') or '').strip()
            if title.lower() in CARRIER_MAP:
                candidatos.append({
                    'shopify_id':     node['id'],
                    'order_name':     node['name'],
                    'shipping_title': title,
                })
                break  # só pega o primeiro shippingLine por pedido
    pi = orders.get('pageInfo', {})
    if not pi.get('hasNextPage'):
        break
    cursor = pi['endCursor']
    time.sleep(0.3)

print(f"  Encontrados {len(candidatos)} pedidos Gol/Azul no Shopify")

if not candidatos:
    print("Nenhum pedido para corrigir. Encerrando.")
    exit(0)

# ── Etapa 2: Cruzar com BigQuery para pegar bling_pedido_id ──────────────────
print("\n" + "=" * 60)
print("ETAPA 2: Buscando bling_pedido_id no BigQuery")
print("=" * 60)

since_bq = (dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=DIAS)).strftime('%Y-%m-%d')

rows_bq = bq.query(f"""
    SELECT numero_loja, shopify_order_name, bling_pedido_id
    FROM `{PROJECT_ID}.{BQ_DATASET}.pedidos_integrados`
    WHERE data_integracao >= TIMESTAMP('{since_bq}')
""").to_dataframe()

# Mapa: order_name / numero_loja → lista de bling_pedido_ids (trata duplicatas)
bq_map = {}
for _, r in rows_bq.iterrows():
    for key in {r['shopify_order_name'], r['numero_loja']}:
        if key not in bq_map:
            bq_map[key] = []
        bid = int(r['bling_pedido_id'])
        if bid not in bq_map[key]:
            bq_map[key].append(bid)

print(f"  {len(rows_bq)} registros no BQ dos últimos {DIAS} dias")

# ── Etapa 3: Corrigir no Bling ────────────────────────────────────────────────
print("\n" + "=" * 60)
print(f"ETAPA 3: Corrigindo transportadoras no Bling {'[DRY RUN]' if DRY_RUN else ''}")
print("=" * 60)

ok = 0
nao_encontrado = 0
erro = 0
bloqueado = 0
ja_correto = 0

CORREIOS_PAC_CONTATO_ID   = 18137860961
CORREIOS_SEDEX_CONTATO_ID = 18137862858

def bling_get(url):
    """GET com retry em rate-limit."""
    for t in range(5):
        r = requests.get(url, headers=BLING_HEADERS, timeout=30)
        if r.status_code == 200:
            return r.json()
        elif r.status_code == 429:
            time.sleep(min(1.0 * (2 ** t), 30.0))
        else:
            return None
    return None

def bling_put(url, payload):
    """PUT com retry em rate-limit. Retorna (status_code, body)."""
    for t in range(5):
        r = requests.put(url, headers=BLING_HEADERS, json=payload, timeout=30)
        if r.status_code in (200, 201, 204):
            return r.status_code, r.text
        elif r.status_code == 429:
            time.sleep(min(1.0 * (2 ** t), 30.0))
        else:
            return r.status_code, r.text
    return 429, 'Esgotou tentativas'

for c in candidatos:
    order_name    = c['order_name']
    title         = c['shipping_title']
    carrier_id, servico = CARRIER_MAP[title.lower()]

    bling_ids = bq_map.get(order_name, [])
    if not bling_ids:
        print(f"  ⚠️  {order_name} ({title}) → não encontrado no BQ")
        nao_encontrado += 1
        continue

    print(f"  → {order_name} | {title} → contato_id={carrier_id} | Bling IDs={bling_ids}")

    if DRY_RUN:
        ok += 1
        continue

    # Tentar todos os IDs do BQ para esse pedido (pode haver duplicatas)
    order_fixed = False
    for bling_id in bling_ids:
        # 1. Buscar pedido completo no Bling
        pedido_data = bling_get(f'https://api.bling.com.br/Api/v3/pedidos/vendas/{bling_id}')
        if not pedido_data:
            print(f"    ⚠️  ID={bling_id} não encontrado no Bling (404 ou erro)")
            time.sleep(0.4)
            continue

        pedido = pedido_data.get('data', {})
        situacao_id = (pedido.get('situacao') or {}).get('id', 0)
        situacao_nome = (pedido.get('situacao') or {}).get('nome', '')

            # Verificar se o transporte já está correto (não foi criado pelo bug v3)
        transporte_atual = pedido.get('transporte') or {}
        contato_atual_id = (transporte_atual.get('contato') or {}).get('id', 0)
        if contato_atual_id not in (CORREIOS_PAC_CONTATO_ID, CORREIOS_SEDEX_CONTATO_ID):
            print(f"    ✓  ID={bling_id} sit={situacao_id} transporte já correto (contato_id={contato_atual_id}) — pulando")
            ja_correto += 1
            time.sleep(0.2)
            order_fixed = True  # marca como tratado (não precisa de correção)
            break

        # Verificar se há nota fiscal emitida (bloqueia alteração de transporte)
        nota_fiscal = pedido.get('notaFiscal') or {}
        if nota_fiscal.get('id'):
            print(f"    ⚠️  ID={bling_id} sit={situacao_id} NF emitida ({nota_fiscal.get('id')}) — não pode alterar")
            bloqueado += 1
            time.sleep(0.4)
            continue  # tenta próximo ID

        # 2. Montar payload completo conforme docs do Bling PUT /pedidos/vendas/{id}
        #    contato e loja: apenas {id} — o Bling rejeita campos extras do GET
        transporte_novo = dict(transporte_atual)
        transporte_novo['contato'] = {'id': carrier_id}
        transporte_novo['volumes'] = [{'servico': servico}]

        payload = {
            'numero':       pedido.get('numero'),
            'numeroLoja':   pedido.get('numeroLoja'),
            'data':         pedido.get('data'),
            'dataSaida':    pedido.get('dataSaida'),
            'dataPrevista': pedido.get('dataPrevista'),
            'contato':      {'id': (pedido.get('contato') or {}).get('id')},
            'loja':         {'id': (pedido.get('loja') or {}).get('id')},
            'itens':        pedido.get('itens', []),
            'parcelas':     pedido.get('parcelas', []),
            'transporte':   transporte_novo,
        }
        # Campos opcionais — incluir se existirem
        for campo in ('desconto', 'observacoes', 'observacoesInternas',
                      'numeroPedidoCompra', 'outrasDespesas', 'vendedor'):
            v = pedido.get(campo)
            if v is not None:
                payload[campo] = v
        # categoria e intermediador precisam de {id} apenas
        if (pedido.get('categoria') or {}).get('id'):
            payload['categoria'] = {'id': pedido['categoria']['id']}
        if (pedido.get('intermediador') or {}).get('cnpj'):
            payload['intermediador'] = pedido['intermediador']

        # 3. Enviar PUT
        status, body = bling_put(
            f'https://api.bling.com.br/Api/v3/pedidos/vendas/{bling_id}',
            payload
        )
        if status in (200, 201, 204):
            print(f"    ✅ ID={bling_id} sit={situacao_id} atualizado (HTTP {status})")
            ok += 1
            order_fixed = True
            break  # sucesso — não precisa tentar outros IDs
        else:
            # Mostrar detalhes do erro para diagnóstico
            try:
                err_detail = json.loads(body)
                fields = err_detail.get('error', {}).get('fields', [])
                desc = err_detail.get('error', {}).get('description', '')
                print(f"    ❌ ID={bling_id} sit={situacao_id} HTTP {status}: {desc}")
                for f in fields[:5]:
                    print(f"       • {f.get('msg','?')} ({f.get('fieldName','?')})")
            except Exception:
                print(f"    ❌ ID={bling_id} sit={situacao_id} HTTP {status}: {body[:300]}")
            erro += 1

        time.sleep(0.4)  # respeitar rate limit

    if not order_fixed and not DRY_RUN:
        # Nenhum ID funcionou
        pass

# ── Resumo ────────────────────────────────────────────────────────────────────
print("\n" + "=" * 60)
print("RESUMO")
print("=" * 60)
print(f"  Candidatos Shopify:       {len(candidatos)}")
print(f"  Corrigidos com sucesso:   {ok}")
print(f"  Já corretos (v2/outro):   {ja_correto}")
print(f"  Não encontrados no BQ:    {nao_encontrado}")
print(f"  Bloqueados (NF emitida):  {bloqueado}")
print(f"  Erros na API Bling:       {erro}")
if DRY_RUN:
    print("\n  ⚠️  DRY_RUN=True — nenhuma alteração foi feita.")
    print("     Mude DRY_RUN=False e execute novamente para aplicar.")

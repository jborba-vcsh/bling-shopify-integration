# -*- coding: utf-8 -*-
"""
Diagnóstico: lista transportadoras cadastradas no Bling e títulos de frete
do Shopify nos últimos 3 dias.
"""
import os, json, requests
from dotenv import load_dotenv
from google.cloud import secretmanager

load_dotenv()

PROJECT_ID = 'ninth-expanse-285514'

def get_secret(name):
    c = secretmanager.SecretManagerServiceClient()
    r = c.access_secret_version(request={'name': f'projects/{PROJECT_ID}/secrets/{name}/versions/latest'})
    return r.payload.data.decode('utf-8')

# ── Bling token ──────────────────────────────────────────────────────────────
raw = os.getenv('BLING_ACCESS_TOKEN') or get_secret('bling-tokens')
try:
    tok = json.loads(raw)
    bling_token = tok.get('access_token') or tok.get('token') or list(tok.values())[0]
except Exception:
    bling_token = raw.strip()

BLING_HEADERS = {'Authorization': f'Bearer {bling_token}', 'Accept': 'application/json'}

# ── Buscar transportadoras no Bling ──────────────────────────────────────────
print("=" * 60)
print("TRANSPORTADORAS CADASTRADAS NO BLING (tipo=J ou F, contém 'air'/'gol'/'azul'/'jadlog'/'correios'/'total'/'fedex'/'dhl')")
print("=" * 60)

termos = ['gol', 'azul', 'jadlog', 'correios', 'total express', 'latam', 'fedex', 'dhl', 'sequoia']
for termo in termos:
    resp = requests.get(
        'https://api.bling.com.br/Api/v3/contatos',
        headers=BLING_HEADERS,
        params={'pesquisa': termo, 'limite': 10}
    )
    if resp.status_code == 200:
        data = resp.json().get('data', [])
        if data:
            print(f"\n  [{termo.upper()}]")
            for c in data:
                print(f"    ID={c['id']}  nome='{c.get('nome','')}' tipo='{c.get('tipoPessoa','')}'")
        else:
            print(f"  [{termo.upper()}] → nenhum resultado")
    else:
        print(f"  [{termo.upper()}] → HTTP {resp.status_code}: {resp.text[:100]}")

# ── Buscar títulos de frete do Shopify (últimos 3 dias) ──────────────────────
print("\n" + "=" * 60)
print("SHIPPING LINE TITLES NOS ÚLTIMOS 3 DIAS (Shopify)")
print("=" * 60)

raw_sh = os.getenv('SHOPIFY') or get_secret('shopify')
try:
    sh = json.loads(raw_sh)
    shopify_token = sh.get('token') or sh.get('access_token') or list(sh.values())[0]
except Exception:
    shopify_token = raw_sh.strip()

SHOPIFY_URL = 'https://yuu90p-gz.myshopify.com/admin/api/2025-07/graphql.json'
SHOPIFY_HEADERS = {'X-Shopify-Access-Token': shopify_token, 'Content-Type': 'application/json'}

import datetime as dt
from zoneinfo import ZoneInfo
SP = ZoneInfo('America/Sao_Paulo')
since = (dt.datetime.now(SP) - dt.timedelta(days=3)).strftime('%Y-%m-%dT00:00:00-03:00')

QUERY = """
query($cursor: String) {
  orders(first: 50, after: $cursor, query: "created_at:>%s") {
    edges {
      node {
        name
        createdAt
        shippingLines(first: 3) {
          edges { node { title carrierIdentifier } }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""" % since

titles_count: dict = {}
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
            t_ = sl['node'].get('title', '') or ''
            ci = sl['node'].get('carrierIdentifier', '') or ''
            key = f"title='{t_}'  carrierIdentifier='{ci}'"
            titles_count[key] = titles_count.get(key, 0) + 1
    pi = orders.get('pageInfo', {})
    if not pi.get('hasNextPage') or page >= 5:
        break
    cursor = pi['endCursor']

for k, v in sorted(titles_count.items(), key=lambda x: -x[1]):
    print(f"  {v:4d}x  {k}")

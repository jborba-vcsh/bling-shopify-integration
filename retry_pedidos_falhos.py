# -*- coding: utf-8 -*-
"""
Retry de Pedidos Falhos — v3
Lê a tabela BigQuery `bling_v3.pedidos_falhos` (status='PENDENTE'),
re-busca cada pedido na Shopify e tenta integrar novamente ao Bling.

Uso:
  python retry_pedidos_falhos.py [--script ecommerce|iglu]

Para testar localmente:
  1. Configure .env com SHOPIFY, BLING_ACCESS_TOKEN, GCP_PROJECT_ID
  2. gcloud auth application-default login
  3. python retry_pedidos_falhos.py
"""

import sys
import json
import time as t
import datetime as dt
import argparse
import requests
import pandas as pd
from zoneinfo import ZoneInfo

from _shared_v3 import (
    LOJA_ID, SAO_PAULO_TZ, BLING_REQUEST_DELAY,
    get_bling_token, set_bling_token, get_shopify_credentials, init_discord,
    get_pedidos_falhos, resolve_falho, register_integrado,
    check_bq_integrado, check_bling_narrow, register_falho,
    carregar_mapping_produtos, calcular_data_prevista,
    enviar_discord,
)

# Importa os módulos de preparação de payload de cada script
# (reutiliza exatamente a mesma lógica de transformação)
import shopify_ecommerce_bling_v3 as ecommerce_mod
import shopify_iglu_bling_v3      as iglu_mod

SCRIPT_TAG = 'retry-pedidos-falhos-v3'


# ============================================
# SHOPIFY — BUSCAR PEDIDO POR ID
# ============================================

QUERY_PEDIDO_POR_ID = """
query GetPedido($id: ID!) {
  node(id: $id) {
    ... on Order {
      id
      name
      createdAt
      email
      cancelledAt
      currentSubtotalPriceSet { shopMoney { amount } }
      currentTotalDiscountsSet { shopMoney { amount } }
      customAttributes { key value }
      noteAttributes  { name value }
      shippingAddress {
        address1 address2 city province zip country phone firstName lastName
      }
      metafields(first: 20, namespace: "custom") {
        edges { node { key value } }
      }
      lineItems(first: 50) {
        edges {
          node {
            quantity
            sku
            originalUnitPriceSet { shopMoney { amount } }
          }
        }
      }
      shippingLines(first: 5) {
        edges { node { title carrierIdentifier } }
      }
      transactions(first: 3) {
        id kind status gateway formattedGateway
      }
    }
  }
}
"""


def buscar_pedido_shopify(shopify_order_id: str, token: str, url: str) -> dict:
    """Busca um único pedido na Shopify pelo ID GID."""
    gid = shopify_order_id
    if not gid.startswith('gid://'):
        gid = f'gid://shopify/Order/{shopify_order_id}'

    headers = {'X-Shopify-Access-Token': token, 'Content-Type': 'application/json'}
    payload = {'query': QUERY_PEDIDO_POR_ID, 'variables': {'id': gid}}

    try:
        r = requests.post(url, json=payload, headers=headers, timeout=30)
        if r.status_code != 200:
            print(f"   ❌ Shopify HTTP {r.status_code}")
            return None
        body = r.json()
        erros = body.get('errors', [])
        if erros:
            print(f"   ❌ Shopify erros: {erros}")
            return None
        node = body.get('data', {}).get('node')
        if not node:
            print(f"   ❌ Pedido não encontrado na Shopify: {gid}")
            return None
        return node
    except Exception as e:
        print(f"   ❌ Shopify conexão: {e}")
        return None


# ============================================
# PIPELINE DE RETRY POR SCRIPT_ORIGEM
# ============================================

def retry_pedido(falho: dict, mapping: pd.DataFrame, data_prevista: str,
                 shopify_token: str, shopify_url: str) -> str:
    """
    Tenta integrar um único pedido falho.
    Returns: 'ok', 'ja_integrado', 'nao_encontrado_shopify', 'falhou'
    """
    numero_loja      = str(falho['numero_loja'])
    loja_id          = str(falho.get('loja_id', LOJA_ID))
    shopify_order_id = str(falho.get('shopify_order_id', ''))
    script_origem    = str(falho.get('script_origem', ''))
    email            = str(falho.get('customer_email', ''))
    nome             = str(falho.get('customer_name', ''))
    shopify_name     = str(falho.get('shopify_order_name', numero_loja))

    print(f"\n  🔄 Retry: {numero_loja} | {shopify_name} | {script_origem}")

    # Verifica se já foi integrado
    if check_bq_integrado(numero_loja, loja_id):
        print(f"     ✅ Já integrado no BQ → marcando como resolvido")
        resolve_falho(numero_loja, loja_id, 'Já encontrado no BQ')
        return 'ja_integrado'

    # Busca pedido na Shopify
    if not shopify_order_id:
        print(f"     ❌ shopify_order_id não disponível")
        return 'nao_encontrado_shopify'

    node = buscar_pedido_shopify(shopify_order_id, shopify_token, shopify_url)
    if not node:
        return 'nao_encontrado_shopify'

    # Converte para row normalizado usando o módulo correto
    try:
        if script_origem == 'ecommerce':
            mf  = {e['node']['key']: e['node']['value']
                   for e in node.get('metafields', {}).get('edges', []) if e.get('node')}
            row = ecommerce_mod._linha_para_row(node, mf)
            fn_payload = ecommerce_mod.preparar_payload

        elif script_origem == 'iglu':
            def _parse_kv(lista, kf='key', vf='value'):
                return {item[kf]: item[vf] for item in lista if item.get(kf)}
            custom_attrs = _parse_kv(node.get('customAttributes', []))
            note_attrs   = _parse_kv(node.get('noteAttributes', []), kf='name')
            mf           = {e['node']['key']: e['node']['value']
                            for e in node.get('metafields', {}).get('edges', []) if e.get('node')}
            row = iglu_mod._linha_para_row(node, custom_attrs, note_attrs, mf)
            fn_payload = iglu_mod.preparar_payload

        else:
            print(f"     ❌ script_origem desconhecido: {script_origem}")
            return 'falhou'

    except Exception as e:
        print(f"     ❌ Falha ao transformar pedido: {e}")
        register_falho(numero_loja, shopify_name, shopify_order_id, loja_id,
                       script_origem, email, nome, f'Retry transform: {str(e)[:300]}', 0)
        return 'falhou'

    # Tenta via check_bling + create
    from _shared_v3 import create_pedido_bling

    created_at = row['created_at']
    data_pedido = created_at.date() if pd.notna(created_at) else dt.date.today()

    bling_id = check_bling_narrow(numero_loja, loja_id, data_pedido)
    if bling_id:
        print(f"     ✅ Encontrado no Bling (ID: {bling_id})")
        register_integrado(numero_loja, bling_id, shopify_name, loja_id, script_origem, email)
        resolve_falho(numero_loja, loja_id, f'Encontrado no Bling ID {bling_id}')
        return 'ok'

    try:
        payload = fn_payload(row, mapping, data_prevista)
    except Exception as e:
        print(f"     ❌ Preparação payload: {e}")
        register_falho(numero_loja, shopify_name, shopify_order_id, loja_id,
                       script_origem, email, nome, f'Retry payload: {str(e)[:300]}', 0)
        return 'falhou'

    bling_id, error_type, error_msg = create_pedido_bling(payload)
    t.sleep(BLING_REQUEST_DELAY)

    if bling_id:
        register_integrado(numero_loja, bling_id, shopify_name, loja_id, script_origem, email)
        resolve_falho(numero_loja, loja_id, f'Criado no Bling ID {bling_id}')
        print(f"     ✅ Criado no Bling (ID: {bling_id})")
        return 'ok'

    elif error_type == 'duplicate':
        bling_id_conf = check_bling_narrow(numero_loja, loja_id, data_pedido)
        if bling_id_conf:
            register_integrado(numero_loja, bling_id_conf, shopify_name, loja_id, script_origem, email)
            resolve_falho(numero_loja, loja_id, f'Duplicata confirmada Bling ID {bling_id_conf}')
            print(f"     ✅ Duplicata confirmada (ID: {bling_id_conf})")
            return 'ok'

    register_falho(numero_loja, shopify_name, shopify_order_id, loja_id,
                   script_origem, email, nome,
                   error_msg or 'Falhou no retry', 0)
    print(f"     ❌ Retry falhou: {(error_msg or '')[:100]}")
    return 'falhou'


# ============================================
# MAIN
# ============================================

def main(request=None):
    parser = argparse.ArgumentParser(description='Retry de pedidos falhos')
    parser.add_argument('--script', choices=['ecommerce', 'iglu'], default=None,
                        help='Filtrar por script_origem (padrão: todos)')
    args, _ = parser.parse_known_args()

    print(f"\n{'='*60}")
    print(f"[{SCRIPT_TAG}] {dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d %H:%M:%S')} (SP)")
    if args.script:
        print(f"Filtrando: script_origem = '{args.script}'")
    print(f"{'='*60}")

    init_discord()

    token = get_bling_token()
    if not token:
        msg = f"🔴 [{SCRIPT_TAG}] Token Bling não obtido — abortando"
        print(msg); enviar_discord(msg)
        return

    set_bling_token(token)

    shopify_token, shopify_domain, shopify_url = get_shopify_credentials()
    if not shopify_token:
        msg = f"🔴 [{SCRIPT_TAG}] Credenciais Shopify não obtidas — abortando"
        print(msg); enviar_discord(msg)
        return

    print(f"✅ Credenciais OK | Shopify: {shopify_domain}")

    print("📦 Carregando mapeamento de produtos...")
    mapping = carregar_mapping_produtos()
    if mapping.empty:
        msg = f"🔴 [{SCRIPT_TAG}] Mapeamento vazio — abortando"
        print(msg); enviar_discord(msg)
        return
    print(f"✅ {len(mapping)} produtos mapeados")

    falhos = get_pedidos_falhos(args.script)
    if not falhos:
        print(f"✅ Nenhum pedido pendente em pedidos_falhos (script={args.script or 'todos'})")
        enviar_discord(f"✅ [{SCRIPT_TAG}] Nenhum pedido pendente (script={args.script or 'todos'})")
        return

    print(f"\n📋 {len(falhos)} pedido(s) para retry...")
    data_prevista = calcular_data_prevista()

    contadores = {'ok': 0, 'ja_integrado': 0, 'nao_encontrado_shopify': 0, 'falhou': 0}

    for i, falho in enumerate(falhos, 1):
        resultado = retry_pedido(falho, mapping, data_prevista, shopify_token, shopify_url)
        contadores[resultado] = contadores.get(resultado, 0) + 1
        if i % 10 == 0:
            print(f"   [progresso] {i}/{len(falhos)}")

    print(f"\n{'='*60}")
    print("RESUMO RETRY")
    print(f"{'='*60}")
    for k, v in contadores.items():
        print(f"  {k:<35} {v}")

    total_ok = contadores.get('ok', 0) + contadores.get('ja_integrado', 0)
    ainda_falhos = contadores.get('falhou', 0) + contadores.get('nao_encontrado_shopify', 0)
    icone = "✅" if ainda_falhos == 0 else ("⚠️" if total_ok > 0 else "🔴")

    msg = (
        f"{icone} [{SCRIPT_TAG}] Retry concluído\n"
        f"• Total: {len(falhos)} | OK: {total_ok} | Ainda falhos: {ainda_falhos}\n"
        f"  - Integrado agora: {contadores.get('ok', 0)}\n"
        f"  - Já integrado:    {contadores.get('ja_integrado', 0)}\n"
        f"  - Não encontrado:  {contadores.get('nao_encontrado_shopify', 0)}\n"
        f"  - Falhou retry:    {contadores.get('falhou', 0)}"
    )
    print(f"\n{msg}")
    enviar_discord(msg)


if __name__ == '__main__':
    main(None)

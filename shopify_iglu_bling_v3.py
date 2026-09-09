# -*- coding: utf-8 -*-
"""
Shopify iGlu (Encomendas Física) → Bling (v3)
Integra pedidos de encomendas iGlu (tag:delivery, paid, não arquivados).

Diferenças em relação ao ecommerce:
- numero_loja = iglu_order_id (de customAttributes), NÃO o order name
- staff_id    = dinâmico (note_attributes["staff_ID"])
- Endereço    = customAttributes (pos_aditional_info_extra_*)
- Pagamento   = iglu_payments JSON
- Frete:       se None/'Frete Normal'/'Frete Expresso'/'backup_rate' → usa metafield frete_transportadora
- Carrier unknown → PAC como default

Para testar localmente:
  1. Crie .env com SHOPIFY, BLING_ACCESS_TOKEN e GCP_PROJECT_ID
  2. gcloud auth application-default login
  3. python shopify_iglu_bling_v3.py
"""

import os
import json
import time as t
import datetime as dt
import requests
import pandas as pd
from zoneinfo import ZoneInfo

from _shared_v3 import (
    LOJA_ID, SAO_PAULO_TZ, BLING_REQUEST_DELAY,
    CORREIOS_PAC_CONTATO_ID, CORREIOS_SEDEX_CONTATO_ID,
    GOL_CONTATO_ID, AZUL_CONTATO_ID, JADLOG_CONTATO_ID,
    get_bling_token, set_bling_token, get_shopify_credentials, init_discord,
    carregar_integrados_bq, check_bq_integrado, register_integrado, register_falho, get_pedidos_falhos,
    check_bling_narrow, create_pedido_bling,
    extrair_info_cliente, normalizar_telefone, normalizar_cidade, normalizar_uf, limpar_documento, validar_cpf_cnpj,
    carregar_mapping_produtos, transform_and_validate_items,
    pegar_descontos, calcular_data_prevista,
    montar_parcelas, montar_transporte_simples,
    resumir_e_notificar, enviar_discord,
    processar_pedido,
)

# ============================================
# CONFIGURAÇÃO DESTE SCRIPT
# ============================================
SCRIPT_ORIGEM = 'iglu'
SCRIPT_TAG    = 'shopify-encomendas-iglu-bling-v3'
DIAS_BUSCA    = 3   # Scripts rodam a cada 20 min — 3 dias cobre falhas eventuais sem risco de boundary

SHOPIFY_FILTER = 'tag:delivery AND tag_not:migracao_vnda AND financial_status:paid'

SHIPPING_GENERICOS = {None, '', 'frete normal', 'frete expresso', 'backup_rate'}

METODO_PAGAMENTO_MAP = {
    'credit':         32083,
    'credit_card':    32083,
    'appmax':         32083,
    'debit':          255727,
    'debit_card':     255727,
    'pix':            6931941,
    'dinheiro':       364804,
    'money':          364804,
    'link':           364804,
    'return-credit':  364804,
    'store_credit':   364804,
}

# ============================================
# SHOPIFY — EXTRAÇÃO
# ============================================

SHOPIFY_RETRY_QUERY = """
query RetryNodes($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {
      id
      name
      createdAt
      email
      cancelledAt
      currentSubtotalPriceSet { shopMoney { amount } }
      currentTotalDiscountsSet { shopMoney { amount } }
      customAttributes { key value }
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
        edges { node { title carrierIdentifier originalPriceSet { shopMoney { amount } } } }
      }
    }
  }
}
"""


def buscar_nodes_shopify(shopify_ids: list, token: str, url: str) -> list:
    """Busca pedidos individuais do Shopify por lista de GIDs. Retorna lista de nodes."""
    if not shopify_ids:
        return []
    payload = {'query': SHOPIFY_RETRY_QUERY, 'variables': {'ids': shopify_ids}}
    headers = {'X-Shopify-Access-Token': token, 'Content-Type': 'application/json'}
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=60)
    except Exception as e:
        print(f"\u274c Shopify retry fetch erro: {e}")
        return []
    if r.status_code != 200:
        print(f"\u274c Shopify retry fetch HTTP {r.status_code}")
        return []
    body = r.json()
    if body.get('errors'):
        print(f"\u274c Shopify retry GraphQL errors: {body['errors']}")
        return []
    return [n for n in body.get('data', {}).get('nodes', []) if n]


SHOPIFY_QUERY = """
query GetPedidosIglu($cursor: String, $queryFilter: String!) {
  orders(first: 250, after: $cursor, query: $queryFilter, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        createdAt
        email
        cancelledAt
        currentSubtotalPriceSet { shopMoney { amount } }
        currentTotalDiscountsSet { shopMoney { amount } }
        customAttributes { key value }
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
          edges { node { title carrierIdentifier originalPriceSet { shopMoney { amount } } } }
        }
      }
    }
  }
}
"""


def extrair_pedidos_shopify(token: str, url: str, dias: int) -> list:
    data_inicio = (dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=dias)).strftime('%Y-%m-%dT%H:%M:%S')
    query_filter = f'{SHOPIFY_FILTER} AND created_at:>={data_inicio}'

    pedidos = []
    cursor  = None
    pagina  = 0

    while True:
        pagina += 1
        payload = {'query': SHOPIFY_QUERY, 'variables': {'cursor': cursor, 'queryFilter': query_filter}}
        headers = {'X-Shopify-Access-Token': token, 'Content-Type': 'application/json'}

        try:
            r = requests.post(url, json=payload, headers=headers, timeout=60)
        except Exception as e:
            print(f"❌ Shopify conexão (página {pagina}): {e}")
            break

        if r.status_code != 200:
            print(f"❌ Shopify HTTP {r.status_code} (página {pagina})")
            break

        body  = r.json()
        erros = body.get('errors', [])
        if erros:
            print(f"❌ Shopify GraphQL errors: {erros}")
            break

        orders_data = body.get('data', {}).get('orders', {})
        edges = orders_data.get('edges', [])
        pedidos.extend(edges)
        print(f"   Página {pagina}: {len(edges)} pedidos | total: {len(pedidos)}")

        page_info = orders_data.get('pageInfo', {})
        if not page_info.get('hasNextPage'):
            break
        cursor = page_info.get('endCursor')
        t.sleep(0.5)

    print(f"✅ Shopify iGlu: {len(pedidos)} pedidos extraídos ({dias} dias)")
    return pedidos


# ============================================
# TRANSFORMAÇÃO — PEDIDO IGLU
# ============================================

def _parse_kv_list(lista: list, key_field='key', val_field='value') -> dict:
    return {item[key_field]: item[val_field] for item in lista if item.get(key_field)}


def _parse_iglu_payments(raw: str) -> tuple:
    """Retorna (metodo, parcelas) do iglu_payments JSON."""
    if not raw:
        return ('pix', 1)
    try:
        payments = json.loads(raw)
        if isinstance(payments, list) and payments:
            first = payments[0]
            metodo   = first.get('method', 'pix')
            parcelas = int(first.get('installments', 1))
            return (metodo, parcelas)
    except (json.JSONDecodeError, KeyError, ValueError):
        pass
    return ('pix', 1)


def _pagamento_id(metodo: str) -> int:
    if not metodo:
        return 364804
    k = metodo.lower().strip()
    for chave, mid in METODO_PAGAMENTO_MAP.items():
        if chave in k:
            return mid
    return 364804


def _carrier_contato_id(shipping_lines: list, metafields: dict) -> tuple:
    """Resolve transportadora iGlu. Retorna (contato_id, servico_alias).
    Fretes genéricos → usa metafield. Carrier desconhecida → PAC."""
    title = (
        (shipping_lines[0].get('node', {}).get('title', '') if shipping_lines else '') or ''
    ).lower().strip()

    if title in SHIPPING_GENERICOS or title == '':
        tf = (metafields.get('frete_transportadora') or '').lower()
        if 'sedex' in tf:
            return CORREIOS_SEDEX_CONTATO_ID, 'SEDEX CONTRATO AG'
        if 'pac' in tf or 'pac' in title:
            return CORREIOS_PAC_CONTATO_ID, 'PAC CONTRATO AG'
        if 'gol' in tf:
            return GOL_CONTATO_ID, 'FRENET_E-GOLLOG'
        if 'azul' in tf:
            return AZUL_CONTATO_ID, 'FRENET_AZUL'
        if 'jadlog' in tf:
            return JADLOG_CONTATO_ID, 'FRENET_JADLOG'
        return CORREIOS_PAC_CONTATO_ID, 'PAC CONTRATO AG'  # default iGlu = PAC

    if 'sedex' in title:
        return CORREIOS_SEDEX_CONTATO_ID, 'SEDEX CONTRATO AG'
    if 'pac' in title:
        return CORREIOS_PAC_CONTATO_ID, 'PAC CONTRATO AG'
    if 'gol' in title:
        return GOL_CONTATO_ID, 'FRENET_E-GOLLOG'
    if 'azul' in title:
        return AZUL_CONTATO_ID, 'FRENET_AZUL'
    if 'jadlog' in title:
        return JADLOG_CONTATO_ID, 'FRENET_JADLOG'
    # Carrier desconhecida → PAC
    return CORREIOS_PAC_CONTATO_ID, 'PAC CONTRATO AG'


def _linha_para_row(node: dict, custom_attrs: dict, mf: dict) -> dict:
    """Converte node GraphQL para dict normalizado para o pipeline iGlu."""
    shipping_lines = [e for e in (node.get('shippingLines') or {}).get('edges', [])]
    shipping_addr  = node.get('shippingAddress') or {}

    # numero_loja = iglu_order_id (vem de customAttributes)
    iglu_order_id = (
        custom_attrs.get('iglu_order_id') or
        custom_attrs.get('Iglu_order_id')
    )
    if not iglu_order_id:
        raise ValueError(f"iglu_order_id ausente no pedido {node['name']}")

    # staff_id dinâmico (também em customAttributes)
    staff_id_raw = custom_attrs.get('staff_ID') or custom_attrs.get('staff_id')
    staff_id = int(staff_id_raw) if staff_id_raw and str(staff_id_raw).isdigit() else None

    # Endereço de customAttributes
    rua         = custom_attrs.get('pos_aditional_info_extra_endereco', '') or shipping_addr.get('address1', '')
    numero      = custom_attrs.get('pos_aditional_info_extra_numero', '')   or ''
    complemento = custom_attrs.get('pos_aditional_info_extra_complemento', '') or shipping_addr.get('address2', '')
    bairro      = custom_attrs.get('pos_aditional_info_extra_bairro', '') or ''
    cidade      = custom_attrs.get('pos_aditional_info_extra_cidade', '') or shipping_addr.get('city', '')
    uf          = normalizar_uf(custom_attrs.get('pos_aditional_info_extra_estado', '') or shipping_addr.get('province', ''))
    cep_raw     = custom_attrs.get('pos_aditional_info_extra_cep', '')    or shipping_addr.get('zip', '')

    # Pagamento
    metodo, parcelas = _parse_iglu_payments(custom_attrs.get('iglu_payments'))

    # Desconto
    # discount_applied_by_iglu pode ser 'true'/'false' (flag booleana) ou um valor numérico
    _raw_disc = custom_attrs.get('discount_applied_by_iglu', 0)
    try:
        discount_by_iglu = float(_raw_disc) if str(_raw_disc).lower() not in ('true', 'false', '') else 0.0
    except (ValueError, TypeError):
        discount_by_iglu = 0.0
    total_discount   = float(node.get('currentTotalDiscountsSet', {}).get('shopMoney', {}).get('amount', 0) or 0)
    desconto = max(discount_by_iglu, total_discount)

    telefone = normalizar_telefone(shipping_addr.get('phone', ''))

    return {
        'shopify_order_id':    node['id'],
        'order_name':          node['name'],
        'numero_loja':         str(iglu_order_id),
        'created_at':          pd.to_datetime(node.get('createdAt')),
        'loja_id':             LOJA_ID,
        'customer_email':      node.get('email', ''),
        'customer_name':       f"{shipping_addr.get('firstName','')} {shipping_addr.get('lastName','')}".strip(),
        'customer_document':   (mf.get('fiscal_cpf', '') or custom_attrs.get('customer_document', '') or custom_attrs.get('pos_aditional_info_extra_cpf', '')).replace('\u2060', '').replace('\n', '').strip(),
        'customer_telefone':   telefone,
        'customer_rua':        rua,
        'customer_numero':     numero,
        'customer_complemento':complemento,
        'customer_bairro':     bairro,
        'customer_cidade':     cidade,
        'customer_uf':         uf,
        'customer_cep':        cep_raw,
        'subtotal':            float(node.get('currentSubtotalPriceSet', {}).get('shopMoney', {}).get('amount', 0) or 0),
        'total_discount':      desconto,
        'payment_method':      metodo,
        'payment_installments':parcelas,
        'staff_id':            staff_id,
        'shipping_lines':      shipping_lines,
        'line_items': [
            {
                'sku':                e['node'].get('sku'),
                'quantity':           e['node'].get('quantity'),
                'original_unit_price':float(e['node'].get('originalUnitPriceSet', {}).get('shopMoney', {}).get('amount', 0) or 0),
            }
            for e in (node.get('lineItems') or {}).get('edges', [])
        ],
        'custom_attrs': custom_attrs,
        'metafields':   mf,
        'shipping_price': float(
            (shipping_lines[0]['node'].get('originalPriceSet', {}).get('shopMoney', {}).get('amount', 0)
             if shipping_lines else 0) or 0
        ),
    }


# ============================================
# PREPARAÇÃO DO PAYLOAD BLING — IGLU
# ============================================

def preparar_payload(row: dict, mapping: pd.DataFrame, data_prevista: str) -> dict:
    """Monta payload para POST /pedidos/vendas — versão iGlu."""
    mf           = row.get('metafields', {})

    # — Contato —
    contato_id = extrair_info_cliente(row)
    if not contato_id:
        raise ValueError(f"Não foi possível obter/criar contato para {row.get('customer_email')}")

    # — Itens —
    items = transform_and_validate_items(row['line_items'], mapping)
    if not items:
        raise ValueError(f"Nenhum item mapeado para {row['numero_loja']}")

    # — Pagamento —
    forma_pg_raw  = row.get('payment_method', '')
    forma_pg_id   = _pagamento_id(forma_pg_raw)
    n_parcelas    = int(row.get('payment_installments') or 1)
    # Bling valida: sum(parcelas) == sum(itens) - desconto + frete
    total_para_parcelas = row['subtotal'] + row.get('shipping_price', 0)
    parcelas_list = montar_parcelas(total_para_parcelas, forma_pg_raw, forma_pg_id, n_parcelas)

    # — Frete —
    transportadora_id, carrier_servico = _carrier_contato_id(row['shipping_lines'], mf)

    # — Vendedor (staff) —
    staff_id = row.get('staff_id')

    # — Desconto —
    desconto = row.get('total_discount', 0)

    data_pedido_str = (row['created_at'].tz_convert(SAO_PAULO_TZ).strftime('%Y-%m-%d')
                        if pd.notna(row['created_at']) else
                        dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d'))
    data_saida_str  = dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d')

    # dataPrevista: usa frete_data_para_entrega do metafield se disponível
    _data_prev_meta = (mf.get('frete_data_para_entrega', '') or '').replace('\u2060', '').replace('\n', '').strip()
    if _data_prev_meta and len(_data_prev_meta) >= 10:
        _data_prev_meta = _data_prev_meta[:10]  # garante só YYYY-MM-DD
    data_prev_final = _data_prev_meta or data_prevista

    payload = {
        "numeroLoja":   row['numero_loja'],
        "data":         data_pedido_str,
        "dataSaida":    data_saida_str,
        "dataPrevista": data_prev_final,
        "contato": {
            "id":              int(contato_id),
            "tipoPessoa":      "F",
            "numeroDocumento": limpar_documento(row.get('customer_document', '')),
        },
        "loja":     {"id": int(LOJA_ID)},
        "observacoes":         "Pedido gerado via integração Vinci entre Shopify x Bling.",
        "observacoesInternas": f"{row['order_name']}",
        "desconto": pegar_descontos(desconto),
        "itens":    items,
        "parcelas": parcelas_list,
        "transporte": montar_transporte_simples(transportadora_id, row, carrier_servico),
    }

    if staff_id:
        payload["vendedor"] = {"id": staff_id}

    return payload


# ============================================
# MAIN
# ============================================

def main(request):
    print(f"\n{'='*60}")
    print(f"[{SCRIPT_TAG}] {dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d %H:%M:%S')} (SP)")
    print(f"{'='*60}")

    init_discord()

    # Credenciais
    token = get_bling_token()
    if not token:
        msg = f"🔴 [{SCRIPT_TAG}] Token Bling não obtido — abortando"
        print(msg); enviar_discord(msg)
        return

    set_bling_token(token)

    shopify_token, shopify_domain, shopify_url = get_shopify_credentials()
    if not shopify_token or not shopify_url:
        msg = f"🔴 [{SCRIPT_TAG}] Credenciais Shopify não obtidas — abortando"
        print(msg); enviar_discord(msg)
        return

    print(f"✅ Credenciais OK | Shopify: {shopify_domain}")

    # Mapeamento de produtos
    print("📦 Carregando mapeamento de produtos...")
    mapping = carregar_mapping_produtos()
    if mapping.empty:
        msg = f"🔴 [{SCRIPT_TAG}] Mapeamento de produtos vazio — abortando"
        print(msg); enviar_discord(msg)
        return
    print(f"✅ {len(mapping)} produtos mapeados")

    # Extração Shopify
    print(f"\n🛍️  Extraindo pedidos iGlu Shopify ({DIAS_BUSCA} dias)...")
    edges = extrair_pedidos_shopify(shopify_token, shopify_url, DIAS_BUSCA)
    if not edges:
        msg = f"⚠️ [{SCRIPT_TAG}] Nenhum pedido iGlu encontrado ({DIAS_BUSCA}d)"
        print(msg); enviar_discord(msg)
        return

    data_prevista = calcular_data_prevista()
    contadores = {
        'ja_integrado_bq':            0,
        'ja_no_bling':                0,
        'criado':                     0,
        'duplicata_confirmada':       0,
        'falho_preparacao':           0,
        'falho_bling':                0,
        'falho_duplicata_nao_confirmada': 0,
        'iglu_id_ausente':            0,
    }

    # Carrega todos os pedidos já integrados em memória (1 query BQ, substitui N individuais)
    print("\n📋 Carregando pedidos integrados em memória...")
    integrados_set = carregar_integrados_bq(LOJA_ID, SCRIPT_ORIGEM)

    print(f"\n🔄 Processando {len(edges)} pedidos iGlu...")
    for i, edge in enumerate(edges, 1):
        node         = edge.get('node', {})
        custom_attrs = _parse_kv_list(node.get('customAttributes', []))
        mf           = {e['node']['key']: e['node']['value']
                        for e in node.get('metafields', {}).get('edges', []) if e.get('node')}

        try:
            row = _linha_para_row(node, custom_attrs, mf)
        except ValueError as e:
            print(f"   ⚠️  {node.get('name')}: {e}")
            contadores['iglu_id_ausente'] += 1
            continue

        resultado = processar_pedido(row, mapping, data_prevista, SCRIPT_ORIGEM, preparar_payload,
                                     integrados_set=integrados_set)
        contadores[resultado] = contadores.get(resultado, 0) + 1

        if i % 50 == 0:
            print(f"   [progresso] {i}/{len(edges)} processados")

    # ── Retry pedidos falhos fora da janela de DIAS_BUSCA ───────────────────────────
    falhos_pendentes = get_pedidos_falhos(SCRIPT_ORIGEM)
    if falhos_pendentes:
        ids_no_lote = {edge['node']['id'] for edge in edges}
        antigos = [f for f in falhos_pendentes
                   if f.get('shopify_order_id') not in ids_no_lote
                   and f.get('shopify_order_id')]
        if antigos:
            print(f"\n\u267b\ufe0f  Reprocessando {len(antigos)} falho(s) fora da janela...")
            ids_retry = [f['shopify_order_id'] for f in antigos]
            nodes_retry = buscar_nodes_shopify(ids_retry, shopify_token, shopify_url)
            for node in nodes_retry:
                custom_attrs = _parse_kv_list(node.get('customAttributes', []))
                mf = {e['node']['key']: e['node']['value']
                      for e in node.get('metafields', {}).get('edges', []) if e.get('node')}
                try:
                    row = _linha_para_row(node, custom_attrs, mf)
                except ValueError as e:
                    print(f"   \u26a0\ufe0f  {node.get('name')}: {e}")
                    contadores['iglu_id_ausente'] = contadores.get('iglu_id_ausente', 0) + 1
                    continue
                resultado = processar_pedido(row, mapping, data_prevista, SCRIPT_ORIGEM, preparar_payload,
                                             integrados_set=integrados_set)
                contadores[resultado] = contadores.get(resultado, 0) + 1

    contadores['iglu_id_ausente_skip'] = contadores.pop('iglu_id_ausente', 0)
    resumir_e_notificar(contadores, len(edges), DIAS_BUSCA, SCRIPT_TAG)


if __name__ == '__main__':
    main(None)

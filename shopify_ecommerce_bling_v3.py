# -*- coding: utf-8 -*-
"""
Shopify E-commerce → Bling (v3)
Integra pedidos da loja online (non-store, non-delivery, non-migracao_vnda, paid, não cancelados).

Melhorias v3 vs v2:
- Processamento pedido a pedido (elimina SET bulk)
- Bug 429/JIT corrigido em _shared_v3.check_bling_narrow
- Queries BQ parametrizadas (sem risco SQL injection)
- Tabela pedidos_falhos para retry
- Suporte .env local para testes

Para testar localmente:
  1. Crie .env com SHOPIFY, BLING_ACCESS_TOKEN e GCP_PROJECT_ID
  2. gcloud auth application-default login
  3. python shopify_ecommerce_bling_v3.py
"""

import os
import json
import re
import time as t
import datetime as dt
import requests
import pandas as pd
from zoneinfo import ZoneInfo

from _shared_v3 import (
    # config
    LOJA_ID, SAO_PAULO_TZ, BLING_REQUEST_DELAY,
    # transportadoras
    CORREIOS_PAC_CONTATO_ID, CORREIOS_SEDEX_CONTATO_ID,
    GOL_CONTATO_ID, AZUL_CONTATO_ID, JADLOG_CONTATO_ID,
    # credenciais
    get_bling_token, set_bling_token, get_shopify_credentials, init_discord,
    # bq
    carregar_integrados_bq, check_bq_integrado, register_integrado, register_falho, get_pedidos_falhos, expirar_pedido_falho,
    # bling
    check_bling_narrow, create_pedido_bling,
    # contatos
    extrair_info_cliente, normalizar_telefone, normalizar_cidade, normalizar_uf, limpar_documento, validar_cpf_cnpj,
    # itens
    carregar_mapping_produtos, transform_and_validate_items,
    # utils
    split_endereco_rua, pegar_descontos, calcular_data_prevista,
    montar_parcelas, montar_transporte_simples,
    # notificação
    resumir_e_notificar, enviar_discord,
    # pipeline
    processar_pedido,
)

# ============================================
# CONFIGURAÇÃO DESTE SCRIPT
# ============================================
SCRIPT_ORIGEM    = 'ecommerce'
SCRIPT_TAG       = 'shopify-bling-v3-ecommerce'
DIAS_BUSCA       = 3   # Scripts rodam a cada 20 min — 3 dias cobre falhas eventuais sem risco de boundary
STAFF_ID         = 6973357002

SHOPIFY_FILTER = (
    'tag_not:in-store AND tag_not:delivery AND tag_not:migracao_vnda'
    ' AND financial_status:paid AND NOT status:cancelled AND NOT status:archived'
)

METODO_PAGAMENTO_MAP = {
    'credit':         32083,
    'credit_card':    32083,
    'appmax':         32083,
    'debit':          255727,
    'debit_card':     255727,
    'pix':            6931941,
    'dinheiro':       364804,
    'link':           364804,
    'return-credit':  364804,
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
      closedAt
      displayFulfillmentStatus
      currentSubtotalPriceSet { shopMoney { amount } }
      currentTotalDiscountsSet { shopMoney { amount } }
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
            variantTitle
            variant { id sku }
            originalUnitPriceSet { shopMoney { amount } }
          }
        }
      }
      shippingLines(first: 5) {
        edges { node { title carrierIdentifier originalPriceSet { shopMoney { amount } } requestedFulfillmentService { id } } }
      }
      transactions(first: 3) {
        id kind status gateway formattedGateway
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
query GetPedidos($cursor: String, $queryFilter: String!) {
  orders(first: 250, after: $cursor, query: $queryFilter, sortKey: CREATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        createdAt
        email
        cancelledAt
        closedAt
        displayFulfillmentStatus
        currentSubtotalPriceSet { shopMoney { amount } }
        currentTotalDiscountsSet { shopMoney { amount } }
        shippingAddress {
          address1 address2 city province zip country phone firstName lastName
        }
        metafields(first: 20, namespace: "custom") {
          edges {
            node { key value }
          }
        }
        lineItems(first: 50) {
          edges {
            node {
              quantity
              sku
              variantTitle
              variant { id sku }
              originalUnitPriceSet { shopMoney { amount } }
            }
          }
        }
        shippingLines(first: 5) {
          edges { node { title carrierIdentifier originalPriceSet { shopMoney { amount } } requestedFulfillmentService { id } } }
        }
        transactions(first: 3) {
          id kind status gateway formattedGateway
        }
      }
    }
  }
}
"""


def _extrair_pagina_shopify(token: str, url: str, query_filter: str, label: str = '') -> list:
    """Extrai todas as páginas de pedidos para um dado filtro Shopify."""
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
            print(f"❌ Shopify conexão {label} (pág {pagina}): {e}")
            break
        if r.status_code != 200:
            print(f"❌ Shopify HTTP {r.status_code} {label} (pág {pagina})")
            break
        body = r.json()
        erros = body.get('errors', [])
        if erros:
            print(f"❌ Shopify GraphQL errors {label}: {erros}")
            break
        orders_data = body.get('data', {}).get('orders', {})
        edges = orders_data.get('edges', [])
        pedidos.extend(edges)
        print(f"   {label} pág {pagina}: {len(edges)} pedidos | total: {len(pedidos)}")
        page_info = orders_data.get('pageInfo', {})
        if not page_info.get('hasNextPage'):
            break
        cursor = page_info.get('endCursor')
        t.sleep(0.5)
    return pedidos


MAX_DIAS_ORDEM   = 90  # Pedidos com mais de 90 dias NÃO devem ser integrados automaticamente


def extrair_pedidos_shopify(token: str, url: str, dias: int) -> list:
    """
    Extrai pedidos da Shopify combinando duas consultas para cobrir pagamentos tardios:
      1. created_at nos últimos `dias` dias  (fluxo normal)
      2. updated_at nos últimos `dias` dias  E created_at nos últimos MAX_DIAS_ORDEM dias
         (pedidos que ficaram 'paid' recentemente — ex: boleto, PIX tardio)
         O filtro created_at impede que fulfilments em pedidos antigos os tragam de volta.
    A deduplicação por Shopify order ID garante que cada pedido seja processado uma vez.
    O check de duplicata no loop (camada 1 in-memory + camada 2 Bling) protege contra
    qualquer edge case de sobreposição.
    """
    data_inicio   = (dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=dias)).strftime('%Y-%m-%dT%H:%M:%S')
    data_max_ant  = (dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=MAX_DIAS_ORDEM)).strftime('%Y-%m-%dT%H:%M:%S')

    # Consulta 1: criados recentemente
    edges_criados = _extrair_pagina_shopify(
        token, url,
        f'{SHOPIFY_FILTER} AND created_at:>={data_inicio}',
        label='[created_at]'
    )

    # Consulta 2: atualizados recentemente (captura pedidos que ficaram 'paid' depois da janela)
    # Restringe a created_at >= MAX_DIAS_ORDEM para não capturar pedidos muito antigos
    # cujo updated_at foi tocado por fulfilment externo (ex: fluxo de iglu/Luan)
    edges_atualizados = _extrair_pagina_shopify(
        token, url,
        f'{SHOPIFY_FILTER} AND updated_at:>={data_inicio} AND created_at:>={data_max_ant}',
        label='[updated_at]'
    )

    # Mescla deduplicando por Shopify order ID
    ids_vistos: set = set()
    pedidos: list = []
    for edge in edges_criados + edges_atualizados:
        oid = edge.get('node', {}).get('id', '')
        if oid and oid not in ids_vistos:
            ids_vistos.add(oid)
            pedidos.append(edge)

    novos_via_updated = len(pedidos) - len(edges_criados)
    if novos_via_updated > 0:
        print(f"   ℹ️  +{novos_via_updated} pedido(s) exclusivos via updated_at (pagamento tardio)")

    print(f"✅ Shopify: {len(pedidos)} pedidos únicos ({dias}d, 2 consultas)")
    return pedidos


# ============================================
# TRANSFORMAÇÃO — METAFIELDS E DADOS DO PEDIDO
# ============================================

_INVISIBLE_CHARS = re.compile('[%s]' % ''.join(chr(c) for c in [0xad, 0x200b, 0x200c, 0x200d, 0x200e, 0x200f, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064, 0xfeff]))

def _parse_metafields(metafields_edges: list) -> dict:
    return {
        e['node']['key']: _INVISIBLE_CHARS.sub('', e['node']['value']).strip()
        for e in metafields_edges
        if e.get('node') and e['node'].get('value') is not None
    }


def _pagamento_id(metodo: str) -> int:
    if not metodo:
        return 364804
    k = metodo.lower().strip()
    for chave, mid in METODO_PAGAMENTO_MAP.items():
        if chave in k:
            return mid
    return 364804


def _carrier_contato_id(shipping_lines: list, metafields: dict) -> tuple:
    """Retorna (contato_id, servico_alias) da transportadora. Nunca retorna None."""
    if not shipping_lines:
        return CORREIOS_PAC_CONTATO_ID, 'FRENET_CORREIOS_PAC'
    title = (shipping_lines[0].get('node', {}).get('title', '') or '').lower()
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
    # Metafield da transportadora (ex: quando Shopify usa "backup_rate")
    if metafields.get('frete_transportadora'):
        tf = metafields['frete_transportadora'].lower()
        if 'sedex' in tf:
            return CORREIOS_SEDEX_CONTATO_ID, 'SEDEX CONTRATO AG'
        if 'pac' in tf:
            return CORREIOS_PAC_CONTATO_ID, 'PAC CONTRATO AG'
        if 'gol' in tf:
            return GOL_CONTATO_ID, 'FRENET_E-GOLLOG'
        if 'azul' in tf:
            return AZUL_CONTATO_ID, 'FRENET_AZUL'
        if 'jadlog' in tf:
            return JADLOG_CONTATO_ID, 'FRENET_JADLOG'
    return CORREIOS_PAC_CONTATO_ID, 'PAC CONTRATO AG'


def _dedup_lineitems(items: list) -> list:
    """Remove line items duplicados pelo mesmo variant_id.

    Durante migrações de SKU no Shopify, um mesmo variant pode aparecer duas vezes
    na ordem — uma com o SKU antigo (sem sufixo de tamanho) e outra com o SKU novo.
    Mantemos apenas um registro por variant_id, preferindo o que tiver SKU com sufixo
    de tamanho (ex: 'QC5010006-35' > 'QC5010006').
    Line items sem variant_id (ex: variant deletada) passam sem deduplicar.
    """
    seen: dict = {}
    sem_id: list = []
    for item in items:
        vid = item.get('variant_id')
        if not vid:
            sem_id.append(item)
            continue
        if vid not in seen:
            seen[vid] = item
        else:
            # Prefere o SKU que tem sufixo de tamanho (mais específico)
            existing_sku = seen[vid].get('sku') or ''
            new_sku      = item.get('sku') or ''
            if re.search(r'-\d{2}$', new_sku) and not re.search(r'-\d{2}$', existing_sku):
                seen[vid] = item
    dedup = list(seen.values()) + sem_id
    removed = len(items) - len(dedup)
    if removed:
        print(f"   ℹ️  {removed} line item(s) duplicado(s) removido(s) (mesmo variant_id)")
    return dedup


def _linha_para_row(node: dict, mf: dict) -> dict:
    """Converte um node GraphQL do pedido para dict normalizado."""
    endereco = node.get('shippingAddress') or {}
    shipping_lines = [e for e in (node.get('shippingLines') or {}).get('edges', [])]

    # Endereço — vem de metafields custom no ecommerce
    rua_raw       = mf.get('endereco_rua', '') or endereco.get('address1', '')
    rua, numero   = split_endereco_rua(rua_raw)
    numero        = mf.get('endereco_numero', '') or numero
    complemento   = mf.get('endereco_complemento', '') or endereco.get('address2', '')
    bairro        = mf.get('endereco_bairro', '') or ''
    cidade        = mf.get('endereco_cidade', '') or endereco.get('city', '')
    uf            = normalizar_uf(mf.get('endereco_uf', '') or endereco.get('province', ''))
    cep_raw       = mf.get('endereco_codigo_postal', '') or endereco.get('zip', '')

    telefone = normalizar_telefone(endereco.get('phone', ''))

    return {
        'shopify_order_id':    node['id'],
        'order_name':          node['name'],
        'numero_loja':         node['name'],  # #1234 para e-commerce
        'created_at':          pd.to_datetime(node.get('createdAt')),
        'loja_id':             LOJA_ID,
        'customer_email':      node.get('email', ''),
        'customer_name':       f"{endereco.get('firstName','')} {endereco.get('lastName','')}".strip(),
        'customer_document':   mf.get('fiscal_cpf', ''),
        'customer_telefone':   telefone,
        'customer_rua':        rua,
        'customer_numero':     numero,
        'customer_complemento':complemento,
        'customer_bairro':     bairro,
        'customer_cidade':     cidade,
        'customer_uf':         uf,
        'customer_cep':        cep_raw,
        'subtotal':            float(node.get('currentSubtotalPriceSet', {}).get('shopMoney', {}).get('amount', 0) or 0),
        'total_discount':      float(node.get('currentTotalDiscountsSet', {}).get('shopMoney', {}).get('amount', 0) or 0),
        'payment_method':      mf.get('pagamento_forma_pagamento', '') or '',
        'payment_installments':mf.get('pagamento_parcelas', '') or '1',
        'shipping_lines':      shipping_lines,
        'line_items':          _dedup_lineitems([
            {
                'sku':                e['node'].get('sku') or (e['node'].get('variant') or {}).get('sku'),
                'variant_sku':        (e['node'].get('variant') or {}).get('sku'),
                'variant_id':         (e['node'].get('variant') or {}).get('id'),
                'variant_title':      e['node'].get('variantTitle') or '',
                'quantity':           e['node'].get('quantity'),
                'original_unit_price':float(e['node'].get('originalUnitPriceSet', {}).get('shopMoney', {}).get('amount', 0) or 0),
            }
            for e in (node.get('lineItems') or {}).get('edges', [])
        ]),
        'metafields': mf,
        'shipping_price': float(
            (shipping_lines[0]['node'].get('originalPriceSet', {}).get('shopMoney', {}).get('amount', 0)
             if shipping_lines else 0) or 0
        ),
    }


# ============================================
# PREPARAÇÃO DO PAYLOAD BLING — ECOMMERCE
# ============================================

def preparar_payload(row: dict, mapping: pd.DataFrame, data_prevista: str) -> dict:
    """
    Monta o payload para POST /pedidos/vendas no Bling.
    Lança Exception se dados obrigatórios faltarem (registrado como falho_preparacao).
    """
    mf = row.get('metafields', {})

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
    # => parcelas devem incluir o frete pago pelo cliente
    total_para_parcelas = row['subtotal'] + row.get('shipping_price', 0)
    parcelas_list = montar_parcelas(total_para_parcelas, forma_pg_raw, forma_pg_id, n_parcelas)

    # — Frete —
    transportadora_id, carrier_servico = _carrier_contato_id(row['shipping_lines'], mf)

    # — Desconto —
    # Usa apenas o desconto sobre itens (exclui desconto de frete).
    # currentTotalDiscountsSet inclui frete grátis, o que quebra a fórmula do Bling:
    #   sum(itens) - desconto + frete = parcelas
    # Solução: desconto = sum(itens_mapeados) - currentSubtotalPriceSet
    soma_itens_bruto = sum(i.get('valor', 0) * i.get('quantidade', 0) for i in items)
    desconto = max(0.0, round(soma_itens_bruto - row['subtotal'], 2))

    data_pedido_str = (row['created_at'].tz_convert(SAO_PAULO_TZ).strftime('%Y-%m-%d')
                        if pd.notna(row['created_at']) else
                        dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d'))
    data_saida_str  = dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d')

    # dataPrevista: prioridade data_estimada_entrega > frete_data_para_entrega > +10 dias corridos
    def _limpar_data(v) -> str:
        s = (v or '').replace('\u2060', '').replace('\n', '').strip()
        return s[:10] if len(s) >= 10 and s[:4].isdigit() else ''

    _data_estimada  = _limpar_data(mf.get('data_estimada_entrega'))
    _data_frete     = _limpar_data(mf.get('frete_data_para_entrega'))
    _data_fallback  = (dt.date.today() + dt.timedelta(days=10)).strftime('%Y-%m-%d')
    data_prev_final = _data_estimada or _data_frete or _data_fallback
    _fonte = ('data_estimada_entrega' if _data_estimada
              else 'frete_data_para_entrega' if _data_frete
              else '+10d fallback')
    print(f"   \U0001f4c5 dataPrevista: {data_prev_final} ({_fonte})")

    payload = {
        "numeroLoja":   row['numero_loja'],
        "data":         data_pedido_str,
        "dataSaida":    data_saida_str,
        "dataPrevista": data_prev_final,
        "contato": {
            "id":        int(contato_id),
            "tipoPessoa": "F",
            **( {"numeroDocumento": limpar_documento(row['customer_document'])}
                if validar_cpf_cnpj(row.get('customer_document', '')) else {} ),
        },
        "loja":     {"id": int(LOJA_ID)},
        "observacoes":         "Pedido gerado via integração Vinci entre Shopify x Bling.",
        "observacoesInternas": f"Integração interna E-commerce {row['numero_loja']}",
        "desconto": pegar_descontos(desconto),
        "itens":    items,
        "parcelas": parcelas_list,
        "transporte": montar_transporte_simples(transportadora_id, row, carrier_servico),
        "vendedor":   {"id": STAFF_ID},
    }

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
    print(f"\n🛍️  Extraindo pedidos Shopify ({DIAS_BUSCA} dias)...")
    edges = extrair_pedidos_shopify(shopify_token, shopify_url, DIAS_BUSCA)
    if not edges:
        msg = f"⚠️ [{SCRIPT_TAG}] Nenhum pedido encontrado no Shopify ({DIAS_BUSCA}d)"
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
    }

    # Carrega todos os pedidos já integrados em memória (1 query BQ, substitui N individuais)
    print("\n📋 Carregando pedidos integrados em memória...")
    integrados_set = carregar_integrados_bq(LOJA_ID, SCRIPT_ORIGEM)

    print(f"\n🔄 Processando {len(edges)} pedidos...")
    for i, edge in enumerate(edges, 1):
        node = edge.get('node', {})
        mf   = _parse_metafields(node.get('metafields', {}).get('edges', []))
        row  = _linha_para_row(node, mf)

        resultado = processar_pedido(row, mapping, data_prevista, SCRIPT_ORIGEM, preparar_payload,
                                     integrados_set=integrados_set)
        if resultado in contadores:
            contadores[resultado] += 1
        else:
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
            print(f"\n♻️  Reprocessando {len(antigos)} falho(s) fora da janela...")
            ids_retry   = [f['shopify_order_id'] for f in antigos]
            # Mapa shopify_order_id → id do registro em pedidos_falhos (para EXPIRAR se antigo)
            id_map_falho = {f['shopify_order_id']: f['id'] for f in antigos}
            data_limite_retry = dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=MAX_DIAS_ORDEM)
            nodes_retry = buscar_nodes_shopify(ids_retry, shopify_token, shopify_url)
            for node in nodes_retry:
                # Verifica antiguidade do pedido antes de integrar
                created_str = node.get('createdAt', '')
                if created_str:
                    try:
                        created_dt = pd.to_datetime(created_str, utc=True).tz_convert(SAO_PAULO_TZ)
                        if created_dt < data_limite_retry:
                            order_name = node.get('name', '?')
                            print(f"   ⏭️  {order_name} criado em {created_dt.date()} "
                                  f"(>{MAX_DIAS_ORDEM}d) — marcando como EXPIRADO e pulando")
                            sid = node.get('id', '')
                            falho_id = id_map_falho.get(sid)
                            if falho_id:
                                expirar_pedido_falho(falho_id, f'Pedido com mais de {MAX_DIAS_ORDEM} dias — não integrar')
                            contadores['expirado_muito_antigo'] = contadores.get('expirado_muito_antigo', 0) + 1
                            continue
                    except Exception:
                        pass
                mf  = _parse_metafields(node.get('metafields', {}).get('edges', []))
                row = _linha_para_row(node, mf)
                resultado = processar_pedido(row, mapping, data_prevista, SCRIPT_ORIGEM, preparar_payload,
                                             integrados_set=integrados_set)
                contadores[resultado] = contadores.get(resultado, 0) + 1

    resumir_e_notificar(contadores, len(edges), DIAS_BUSCA, SCRIPT_TAG)


if __name__ == '__main__':
    main(None)

# -*- coding: utf-8 -*-
"""
Varredura de Pedidos Não Integrados — diagnóstico pontual
=========================================================
Roda localmente uma única vez. Varre os pedidos dos últimos DIAS dias da Shopify
(pipelines ecommerce + iglu) e reporta no Discord aqueles que ainda não foram
integrados no Bling.

Classificação por pedido:
  ⚠️  falho_pendente  — está em pedidos_falhos com status PENDENTE (erro já registrado)
  ❓  nao_encontrado  — passou pelo filtro Shopify mas não consta no BQ (nunca processado)

Uso:
  gcloud auth application-default login   # apenas se não estiver autenticado
  python varredura_nao_integrados.py
"""

import os
import time as t
import datetime as dt
import requests
from zoneinfo import ZoneInfo
from google.cloud import bigquery

from _shared_v3 import (
    SAO_PAULO_TZ, BASE_URL_BLING, LOJA_ID, BLING_REQUEST_DELAY,
    get_shopify_credentials, init_discord, enviar_discord,
    get_bq_client, get_bling_token, set_bling_token, bling_headers,
)

# ============================================
# CONFIGURAÇÃO
# ============================================
DIAS = 10

ECOMMERCE_FILTER = (
    'tag_not:in-store AND tag_not:delivery AND tag_not:migracao_vnda'
    ' AND financial_status:paid AND NOT status:cancelled AND NOT status:archived'
)
IGLU_FILTER = 'tag:delivery AND tag_not:migracao_vnda AND financial_status:paid'

BQ_PROJECT = 'ninth-expanse-285514'
BQ_DATASET = 'bling_v3'

# ============================================
# BLING — TODOS OS PEDIDOS NA JANELA DE DATA (BULK)
# ============================================
def _bling_numeros_na_janela(desde: dt.datetime) -> set[str]:
    """
    Busca TODOS os pedidos no Bling entre `desde` e agora.
    Retorna set de numeroLoja (str) encontrados.
    Muito mais eficiente do que chamar 1 por 1 para cada pedido.
    """
    data_inicial = desde.strftime('%Y-%m-%d')
    data_final   = dt.datetime.now(SAO_PAULO_TZ).strftime('%Y-%m-%d')
    numeros: set[str] = set()
    pagina = 1
    MAX_RETRIES = 3

    print(f"\nConsultando Bling ({data_inicial} a {data_final})...")
    while True:
        params = {
            'pagina':      pagina,
            'limite':      100,
            'dataInicial': data_inicial,
            'dataFinal':   data_final,
        }
        for tentativa in range(MAX_RETRIES):
            try:
                r = requests.get(
                    f'{BASE_URL_BLING}/pedidos/vendas',
                    headers=bling_headers(),
                    params=params,
                    timeout=30,
                )
            except Exception as e:
                print(f"   ⚠️  Bling pág {pagina} conexão: {e}")
                t.sleep(2)
                continue

            if r.status_code == 200:
                pedidos = r.json().get('data', [])
                for p in pedidos:
                    nl = str(p.get('numeroLoja', '')).strip()
                    if nl:
                        numeros.add(nl)
                if len(pedidos) < 100:
                    print(f"   Bling: {len(numeros)} pedidos coletados ({pagina} pág.)")
                    return numeros  # última página
                pagina += 1
                t.sleep(BLING_REQUEST_DELAY)
                break  # próxima página

            elif r.status_code == 401:
                print("   ⚠️  Token expirado, renovando...")
                novo = get_bling_token()
                if novo:
                    set_bling_token(novo)
                # retry

            elif r.status_code == 429:
                delay = 2 ** tentativa * 2
                print(f"   ⚠️  Rate limit (429), aguardando {delay}s...")
                t.sleep(delay)

            else:
                print(f"   ⚠️  Bling HTTP {r.status_code}: {r.text[:100]}")
                print(f"   Bling: {len(numeros)} pedidos coletados até pág {pagina-1} (interrompido)")
                return numeros
        else:
            # esgotou tentativas
            print(f"   ⚠️  Bling pág {pagina} falhou após {MAX_RETRIES} tentativas")
            return numeros


# ============================================
# SHOPIFY — QUERY MÍNIMA (só o que é útil pro relatório)
# ============================================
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
        shippingAddress { firstName lastName }
        customAttributes { key value }
      }
    }
  }
}
"""


def _fetch_shopify(token: str, url: str, shopify_filter: str, label: str, desde: dt.datetime) -> list:
    """Retorna lista de nodes de pedidos da Shopify para o filtro dado."""
    data_inicio = desde.strftime('%Y-%m-%dT%H:%M:%S')
    query_filter = f'{shopify_filter} AND created_at:>={data_inicio}'
    pedidos, cursor, pagina = [], None, 0

    while True:
        pagina += 1
        payload = {
            'query':     SHOPIFY_QUERY,
            'variables': {'cursor': cursor, 'queryFilter': query_filter},
        }
        headers = {'X-Shopify-Access-Token': token, 'Content-Type': 'application/json'}
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=60)
        except Exception as e:
            print(f"❌ Shopify [{label}] conexão pág {pagina}: {e}")
            break

        if r.status_code != 200:
            print(f"❌ Shopify [{label}] HTTP {r.status_code}")
            break

        body = r.json()
        if body.get('errors'):
            print(f"❌ Shopify [{label}] GraphQL: {body['errors']}")
            break

        orders_data = body.get('data', {}).get('orders', {})
        edges = orders_data.get('edges', [])
        pedidos.extend(edges)
        print(f"   [{label}] pág {pagina}: {len(edges)} | total: {len(pedidos)}")

        page_info = orders_data.get('pageInfo', {})
        if not page_info.get('hasNextPage'):
            break
        cursor = page_info.get('endCursor')
        t.sleep(0.4)

    print(f"✅ Shopify [{label}]: {len(pedidos)} pedidos ({DIAS} dias)")
    return pedidos


def _iglu_order_id(node: dict) -> str | None:
    """Extrai o iglu_order_id dos customAttributes do pedido."""
    for attr in node.get('customAttributes', []):
        if attr['key'].lower() == 'iglu_order_id':
            return str(attr['value']).strip() if attr['value'] else None
    return None


# ============================================
# BIGQUERY — LOOKUP BULK
# ============================================
def _bq_data_inicio_logging() -> dt.datetime:
    """Retorna o MIN(data_integracao) do BQ — limita a janela da varredura
    ao período em que o pipeline já estava gravando no BQ."""
    try:
        bq = get_bq_client()
        query = f"""
        SELECT MIN(data_integracao) AS mais_antigo
        FROM `{BQ_PROJECT}.{BQ_DATASET}.pedidos_integrados`
        """
        rows = list(bq.query(query).result())
        if rows and rows[0].mais_antigo:
            return rows[0].mais_antigo.astimezone(SAO_PAULO_TZ)
    except Exception as e:
        print(f"⚠️  BQ data_inicio falhou: {e}")
    # fallback: DIAS dias atrás
    return dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=DIAS)


def _bq_integrados(numeros: list[str]) -> set[str]:
    """Retorna o conjunto de numero_loja que já estão em pedidos_integrados."""
    if not numeros:
        return set()
    bq = get_bq_client()
    placeholders = ', '.join(f"'{n}'" for n in numeros)
    query = f"""
    SELECT DISTINCT numero_loja
    FROM `{BQ_PROJECT}.{BQ_DATASET}.pedidos_integrados`
    WHERE numero_loja IN ({placeholders})
    """
    try:
        rows = list(bq.query(query).result())
        return {r.numero_loja for r in rows}
    except Exception as e:
        print(f"⚠️  BQ integrados lookup falhou: {e}")
        return set()


def _bq_falhos_pendentes(numeros: list[str]) -> dict[str, str]:
    """Retorna {numero_loja: erro_mensagem} para falhos com status PENDENTE."""
    if not numeros:
        return {}
    bq = get_bq_client()
    placeholders = ', '.join(f"'{n}'" for n in numeros)
    query = f"""
    SELECT numero_loja, erro_mensagem
    FROM `{BQ_PROJECT}.{BQ_DATASET}.pedidos_falhos`
    WHERE numero_loja IN ({placeholders})
      AND status = 'PENDENTE'
    """
    try:
        rows = list(bq.query(query).result())
        return {r.numero_loja: r.erro_mensagem for r in rows}
    except Exception as e:
        print(f"⚠️  BQ falhos lookup falhou: {e}")
        return {}


# ============================================
# DISCORD — ENVIO EM CHUNKS
# ============================================
def _discord_send(msg: str):
    """Wrapper com log de status para cada envio ao Discord."""
    import requests as _req
    import _shared_v3 as _sv
    wh = _sv._discord_webhook
    if not wh or wh in ('None', ''):
        print('⚠️  Discord: webhook não configurado, mensagem ignorada')
        return
    try:
        r = _req.post(wh, json={'content': msg[:2000]}, timeout=10)
        status = 'OK' if r.status_code in (200, 204) else f'ERRO {r.status_code}: {r.text[:100]}'
        print(f'   Discord: HTTP {r.status_code} ({len(msg)} chars) → {status}')
    except Exception as e:
        print(f'   Discord: EXCEÇÃO → {e}')


def _enviar_em_chunks(linhas: list[str], header: str):
    """Envia `linhas` ao Discord respeitando o limite de 2000 caracteres por mensagem."""
    chunk, tamanho = [header], len(header)
    for linha in linhas:
        custo = len(linha) + 1  # +1 pelo \n
        if tamanho + custo > 1950:
            _discord_send('\n'.join(chunk))
            t.sleep(0.5)
            chunk, tamanho = [], 0
        chunk.append(linha)
        tamanho += custo
    if chunk:
        _discord_send('\n'.join(chunk))


# ============================================
# MAIN
# ============================================
def main():
    init_discord()
    shopify_token, _, shopify_url = get_shopify_credentials()

    # ── 1. Busca pedidos Shopify ──────────────────────────────────────────
    # Limita a janela ao período em que o BQ já estava gravando
    bq_inicio = _bq_data_inicio_logging()
    # Nunca olhar além de DIAS dias atrás (segurança)
    limite_max = dt.datetime.now(SAO_PAULO_TZ) - dt.timedelta(days=DIAS)
    desde = max(bq_inicio, limite_max)
    dias_efetivos = (dt.datetime.now(SAO_PAULO_TZ) - desde).days

    print(f"\n{'='*60}")
    print(f"Varredura: desde {desde.strftime('%Y-%m-%d')} (~{dias_efetivos} dias)")
    print(f"(BQ grava desde {bq_inicio.strftime('%Y-%m-%d')} — pedidos anteriores ignorados)")
    print(f"{'='*60}")

    ecommerce_edges = _fetch_shopify(shopify_token, shopify_url, ECOMMERCE_FILTER, 'ecommerce', desde)
    iglu_edges      = _fetch_shopify(shopify_token, shopify_url, IGLU_FILTER,      'iglu',      desde)

    # ── 2. Mapeia numero_loja por pipeline ────────────────────────────────
    # Ecommerce: numero_loja = order.name (sem #)
    ecommerce_pedidos = []
    for e in ecommerce_edges:
        node = e['node']
        if node.get('cancelledAt'):
            continue
        name = node['name'].lstrip('#')
        addr = node.get('shippingAddress') or {}
        ecommerce_pedidos.append({
            'numero_loja': name,
            'order_name':  node['name'],
            'created_at':  node['createdAt'][:10],
            'email':       node.get('email', ''),
            'cliente':     f"{addr.get('firstName','')} {addr.get('lastName','')}".strip(),
            'pipeline':    'ecommerce',
        })

    # Iglu: numero_loja = iglu_order_id
    iglu_pedidos = []
    iglu_sem_id  = []
    for e in iglu_edges:
        node = e['node']
        if node.get('cancelledAt'):
            continue
        iglu_id = _iglu_order_id(node)
        addr    = node.get('shippingAddress') or {}
        if not iglu_id:
            iglu_sem_id.append(node['name'])
            continue
        iglu_pedidos.append({
            'numero_loja': iglu_id,
            'order_name':  node['name'],
            'created_at':  node['createdAt'][:10],
            'email':       node.get('email', ''),
            'cliente':     f"{addr.get('firstName','')} {addr.get('lastName','')}".strip(),
            'pipeline':    'iglu',
        })

    todos = ecommerce_pedidos + iglu_pedidos
    if not todos:
        msg = f"✅ Varredura (desde {desde.strftime('%d/%m/%Y')}): nenhum pedido encontrado na Shopify."
        print(msg); enviar_discord(msg)
        return

    # ── 3. Lookup BQ (bulk) ───────────────────────────────────────────────
    numeros = [p['numero_loja'] for p in todos]
    print(f"\nConsultando BQ para {len(numeros)} pedidos...")
    integrados_bq = _bq_integrados(numeros)
    falhos        = _bq_falhos_pendentes(numeros)
    print(f"   BQ integrados: {len(integrados_bq)} | Falhos pendentes BQ: {len(falhos)}")

    # ── 4. Candidatos a não integrados pelo BQ ────────────────────────────
    candidatos = [p for p in todos if p['numero_loja'] not in integrados_bq]

    if not candidatos:
        msg = (
            f"✅ Varredura (desde {desde.strftime('%d/%m/%Y')}): todos os {len(todos)} pedidos estão integrados no Bling.\n"
            f"• E-commerce: {len(ecommerce_pedidos)} | iGlu: {len(iglu_pedidos)}"
        )
        print(msg); enviar_discord(msg)
        return

    # ── 5. Confirma no Bling (pedidos integrados antes do BQ ou manualmente)
    # Inicializa o token Bling antes de consultar
    token_bling = get_bling_token()
    set_bling_token(token_bling)
    bling_numeros = _bling_numeros_na_janela(desde)
    ja_no_bling   = {p['numero_loja'] for p in candidatos if p['numero_loja'] in bling_numeros}
    print(f"   Candidatos: {len(candidatos)} | Já no Bling (fora do BQ): {len(ja_no_bling)}")

    nao_integrados = [p for p in candidatos if p['numero_loja'] not in bling_numeros]

    if not nao_integrados:
        msg = (
            f"✅ Varredura (desde {desde.strftime('%d/%m/%Y')}): todos os {len(todos)} pedidos estão integrados no Bling.\n"
            f"• E-commerce: {len(ecommerce_pedidos)} | iGlu: {len(iglu_pedidos)}\n"
            f"• {len(ja_no_bling)} encontrado(s) diretamente no Bling (fora do BQ)"
        )
        print(msg); enviar_discord(msg)
        return

    # ── 6. Monta relatório ────────────────────────────────────────────────
    integrados_total = len(integrados_bq) + len(ja_no_bling)
    falhos_conhecidos = [p for p in nao_integrados if p['numero_loja'] in falhos]
    desconhecidos     = [p for p in nao_integrados if p['numero_loja'] not in falhos]

    header = (
        f"🔍 **Varredura Shopify → Bling** (desde {desde.strftime('%d/%m/%Y')})\n"
        f"• Total Shopify: {len(todos)} (ecommerce: {len(ecommerce_pedidos)}, iglu: {len(iglu_pedidos)})\n"
        f"• ✅ Integrados: {integrados_total} (BQ: {len(integrados_bq)} + Bling direto: {len(ja_no_bling)})\n"
        f"• ⚠️  Falhos pendentes: {len(falhos_conhecidos)}\n"
        f"• ❓ Nunca processados: {len(desconhecidos)}\n"
        f"{'─'*40}"
    )
    print(f"\n{header}")
    _discord_send(header)
    t.sleep(0.5)

    def _linha(p: dict, icone: str, detalhe: str = '') -> str:
        linha = f"{icone} **{p['order_name']}** [{p['pipeline']}] {p['created_at']} | {p['email'] or p['cliente']}"
        if detalhe:
            linha += f"\n   └ {detalhe[:120]}"
        return linha

    if falhos_conhecidos:
        linhas = [_linha(p, '⚠️', falhos.get(p['numero_loja'], '')) for p in falhos_conhecidos]
        _enviar_em_chunks(linhas, f"**⚠️  Falhos pendentes ({len(falhos_conhecidos)}):**")

    if desconhecidos:
        linhas = [_linha(p, '❓') for p in desconhecidos]
        _enviar_em_chunks(linhas, f"**❓ Nunca processados ({len(desconhecidos)}):**")

    if iglu_sem_id:
        enviar_discord(
            f"ℹ️  {len(iglu_sem_id)} pedido(s) iGlu sem `iglu_order_id` (pulados): "
            + ', '.join(iglu_sem_id[:20])
        )

    print(f"\n✅ Varredura concluída (desde {desde.strftime('%d/%m/%Y')}). {len(nao_integrados)} não integrado(s) reportado(s) no Discord.")


if __name__ == '__main__':
    main()

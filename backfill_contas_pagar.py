"""
Backfill único da fatos_contasPagar — reconfere o 2o nível (detalhe) de TODAS as
contas da janela e regrava a tabela.

Motivo: a listagem (1o nível) só devolve id/situacao/valor/vencimento. Campos que
existem apenas no detalhe — competencia, historico, categoria, portador — mudam no
Bling sem deixar rastro na comparação incremental, então a linha antiga é reescrita
indefinidamente. Este script quebra esse ciclo buscando o detalhe de todo mundo.

Uso:
    python backfill_contas_pagar.py                 # dry-run: só relata divergências
    python backfill_contas_pagar.py --apply         # relata E regrava a tabela
    python backfill_contas_pagar.py --dias 120      # janela menor (mais rápido)

O checkpoint permite interromper (Ctrl+C) e retomar de onde parou.
"""

import argparse
import datetime as dt
import json
import os
import sys

import pandas as pd
import pandas_gbq
from google.cloud import bigquery

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import contas_pagar as cp

COLUNA_CONTROLE = 'detalheAtualizadoEm'

# Campos comparados no relatório — os primeiros só existem no detalhe e são
# justamente os que o incremental não enxerga
CAMPOS_COMPARADOS = [
    'competencia', 'historico', 'categoria_id', 'portador_id',
    'numeroDocumento', 'dataEmissao', 'saldo',
    'situacao', 'valor', 'vencimento', 'contato_id', 'formaPagamento_id',
]


def parse_args():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--dias', type=int, default=cp.DIAS_EXTRACAO,
                   help='janela em dias por dataEmissao (padrao: %(default)s)')
    p.add_argument('--sleep', type=float, default=0.6,
                   help='intervalo entre chamadas do 2o nivel (padrao: %(default)ss)')
    p.add_argument('--checkpoint', default='_backfill_cp_checkpoint.jsonl',
                   help='arquivo de retomada')
    p.add_argument('--apply', action='store_true',
                   help='grava no BigQuery (sem isso, apenas relata)')
    p.add_argument('--sem-backup', action='store_true',
                   help='nao cria tabela de snapshot antes de regravar')
    p.add_argument('--reiniciar', action='store_true',
                   help='descarta o checkpoint e busca tudo de novo')
    return p.parse_args()


# ------------------------------------------------------------------
#  Ritmo das chamadas
# ------------------------------------------------------------------

def ajustar_ritmo(intervalo):
    """Troca só a pausa entre chamadas bem-sucedidas (0.5s no módulo).

    Os sleeps de retry (3s, 30s) passam intactos — não queremos acelerar
    backoff de 429/403.
    """
    sleep_original = cp.t.sleep

    def sleep_ajustado(segundos):
        sleep_original(intervalo if segundos == 0.5 else segundos)

    cp.t.sleep = sleep_ajustado


# ------------------------------------------------------------------
#  Checkpoint
# ------------------------------------------------------------------

def carregar_checkpoint(path):
    obtidos, ausentes = {}, set()
    if not os.path.exists(path):
        return obtidos, ausentes

    with open(path, encoding='utf-8') as f:
        for linha in f:
            linha = linha.strip()
            if not linha:
                continue
            try:
                reg = json.loads(linha)
            except ValueError:
                continue
            if reg.get('status') == 404:
                ausentes.add(str(reg['id']))
            else:
                obtidos[str(reg['id'])] = reg['data']

    print(f'  Checkpoint: {len(obtidos)} detalhes + {len(ausentes)} ausentes ja coletados')
    return obtidos, ausentes


def gravar_checkpoint(path, detalhes, ausentes):
    with open(path, 'a', encoding='utf-8') as f:
        for d in detalhes:
            f.write(json.dumps({'id': str(d['id']), 'data': d}, ensure_ascii=False) + '\n')
        for i in ausentes:
            f.write(json.dumps({'id': str(i), 'status': 404}) + '\n')


# ------------------------------------------------------------------
#  Coleta
# ------------------------------------------------------------------

def coletar_detalhes(ids, path_checkpoint, lote=100):
    obtidos, ausentes = carregar_checkpoint(path_checkpoint)

    pendentes = [i for i in ids if i not in obtidos and i not in ausentes]
    if not pendentes:
        print('  Nada pendente — checkpoint ja cobre toda a janela')
        return obtidos, ausentes

    minutos = len(pendentes) * 0.8 / 60
    print(f'  {len(pendentes)} contas pendentes — estimativa ~{minutos:.0f} min')
    print('  (Ctrl+C interrompe com seguranca; rodar de novo retoma do checkpoint)\n')

    for ini in range(0, len(pendentes), lote):
        bloco = pendentes[ini:ini + lote]
        detalhes, cancelados = cp.extrair_detalhes(bloco)

        gravar_checkpoint(path_checkpoint, detalhes, cancelados)
        for d in detalhes:
            obtidos[str(d['id'])] = d
        ausentes.update(str(i) for i in cancelados)

        feito = min(ini + lote, len(pendentes))
        print(f'  >> {feito}/{len(pendentes)} pendentes resolvidos '
              f'({len(obtidos)} detalhes, {len(ausentes)} ausentes)')

    return obtidos, ausentes


# ------------------------------------------------------------------
#  Relatório
# ------------------------------------------------------------------

def carregar_snapshot_atual(dias):
    query = f"""
    SELECT *
    FROM `{cp.PROJECT_ID}.{cp.BLING_DATASET}.fatos_contasPagar`
    WHERE dataEmissao >= TIMESTAMP(DATE_SUB(CURRENT_DATE(), INTERVAL {dias} DAY))
    """
    df = pandas_gbq.read_gbq(query, project_id=cp.PROJECT_ID)
    df['id'] = df['id'].astype(str)
    return df


def _normalizar(serie):
    """Achata para string comparável — datas viram YYYY-MM-DD, números viram float."""
    if pd.api.types.is_datetime64_any_dtype(serie):
        return serie.dt.strftime('%Y-%m-%d').fillna('')
    if pd.api.types.is_numeric_dtype(serie):
        return serie.astype(float).round(2).astype(str)
    return serie.fillna('').astype(str).str.strip()


def _indexar_por_id(df):
    """Indexa por id em dtype object.

    processar_detalhes devolve id como StringDtype e o BQ devolve object — o
    pandas trata os dois índices como diferentes e recusa a comparação.
    """
    out = df.copy()
    out['id'] = out['id'].astype(str)
    return out.drop_duplicates(subset='id', keep='last').set_index('id')


def comparar(df_novo, df_atual):
    novo = _indexar_por_id(df_novo)
    atual = _indexar_por_id(df_atual)
    comuns = novo.index.intersection(atual.index)

    linhas = []
    for campo in CAMPOS_COMPARADOS:
        if campo not in novo.columns or campo not in atual.columns:
            continue
        a = _normalizar(novo.loc[comuns, campo])
        b = _normalizar(atual.loc[comuns, campo])
        for idc in comuns[(a != b).values]:
            linhas.append({
                'id': idc,
                'campo': campo,
                'valor_bq': b.loc[idc],
                'valor_bling': a.loc[idc],
                'conta_valor': novo.loc[idc, 'valor'] if 'valor' in novo.columns else None,
                'historico': str(novo.loc[idc, 'historico'])[:60] if 'historico' in novo.columns else '',
            })

    df_div = pd.DataFrame(linhas)

    print('\n' + '=' * 70)
    print(f'  {len(comuns)} contas comparadas | {len(novo.index.difference(atual.index))} novas '
          f'| {len(atual.index.difference(novo.index))} sumiram do Bling')
    print('=' * 70)

    if df_div.empty:
        print('  Nenhuma divergencia encontrada.')
        return df_div

    print(f'  {df_div["id"].nunique()} contas com pelo menos um campo divergente\n')
    for campo, grupo in df_div.groupby('campo'):
        print(f'    {campo:<20} {len(grupo):>5} divergencias')

    print('\n  Maiores valores afetados:')
    top = (df_div.dropna(subset=['conta_valor'])
                 .sort_values('conta_valor', ascending=False)
                 .drop_duplicates(subset='id')
                 .head(10))
    for _, r in top.iterrows():
        print(f'    {r["id"]:>13} | {r["conta_valor"]:>12,.2f} | {r["campo"]:<14} '
              f'{r["valor_bq"]} -> {r["valor_bling"]} | {r["historico"]}')

    return df_div


# ------------------------------------------------------------------
#  Escrita
# ------------------------------------------------------------------

def garantir_coluna_controle():
    bq = bigquery.Client(project=cp.PROJECT_ID)
    sql = f"""
    ALTER TABLE `{cp.PROJECT_ID}.{cp.BLING_DATASET}.fatos_contasPagar`
    ADD COLUMN IF NOT EXISTS {COLUNA_CONTROLE} TIMESTAMP
    """
    bq.query(sql).result()
    print(f'  Coluna {COLUNA_CONTROLE} garantida na fatos')


def criar_backup():
    bq = bigquery.Client(project=cp.PROJECT_ID)
    hoje = dt.date.today().strftime('%Y%m%d')
    destino = f'{cp.PROJECT_ID}.{cp.BLING_DATASET}.fatos_contasPagar_bkp_{hoje}'
    sql = f"""
    CREATE OR REPLACE TABLE `{destino}` AS
    SELECT * FROM `{cp.PROJECT_ID}.{cp.BLING_DATASET}.fatos_contasPagar`
    """
    bq.query(sql).result()
    print(f'  Backup criado: {destino}')
    return destino


# ------------------------------------------------------------------
#  Main
# ------------------------------------------------------------------

def main():
    args = parse_args()
    ajustar_ritmo(args.sleep)

    if args.reiniciar and os.path.exists(args.checkpoint):
        os.remove(args.checkpoint)
        print(f'Checkpoint {args.checkpoint} descartado')

    print('=' * 70)
    modo = 'GRAVACAO' if args.apply else 'DRY-RUN'
    print(f'  BACKFILL contas a pagar | janela {args.dias} dias | modo {modo}')
    print('=' * 70)

    print('\n[1/5] Listando contas na API (1o nivel)...')
    df_api = cp.extrair_contas_primeiro_nivel(args.dias)
    if df_api.empty:
        print('  API nao retornou contas. Abortando.')
        return 1
    ids = df_api['id'].astype(str).drop_duplicates().tolist()
    print(f'  {len(ids)} contas na janela')

    print('\n[2/5] Buscando detalhes (2o nivel) de TODAS as contas...')
    obtidos, ausentes = coletar_detalhes(ids, args.checkpoint)

    faltando = [i for i in ids if i not in obtidos and i not in ausentes]
    if faltando:
        print(f'\n  {len(faltando)} contas nao foram resolvidas. '
              f'Rode de novo para retomar — nada sera gravado agora.')
        return 1

    print('\n[3/5] Montando dataset...')
    df_novo = cp.processar_detalhes([obtidos[i] for i in ids if i in obtidos])
    if df_novo.empty:
        print('  Dataset vazio. Abortando.')
        return 1
    df_novo[COLUNA_CONTROLE] = pd.Timestamp.now(tz='UTC')
    print(f'  {len(df_novo)} contas montadas ({len(ausentes)} retornaram 404 e serao removidas)')

    print('\n[4/5] Comparando com o que esta no BigQuery...')
    df_atual = carregar_snapshot_atual(args.dias)
    df_div = comparar(df_novo, df_atual)
    if not df_div.empty:
        saida = '_backfill_cp_divergencias.csv'
        df_div.to_csv(saida, index=False, encoding='utf-8-sig')
        print(f'\n  Detalhamento completo: {saida}')

    print('\n[5/5] Gravacao...')
    if not args.apply:
        print('  DRY-RUN — nada foi gravado. Rode com --apply para regravar a tabela.')
        return 0

    garantir_coluna_controle()
    if not args.sem_backup:
        criar_backup()

    cp.substituir_fatos(df_novo, args.dias)
    print(f'\n  Concluido: {len(df_novo)} contas regravadas com o detalhe atual do Bling.')

    if os.path.exists(args.checkpoint):
        os.remove(args.checkpoint)
        print(f'  Checkpoint {args.checkpoint} removido (backfill completo).')
    return 0


if __name__ == '__main__':
    sys.exit(main())

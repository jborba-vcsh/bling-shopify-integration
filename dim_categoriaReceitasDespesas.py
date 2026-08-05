# -*- coding: utf-8 -*-
"""
dim_categoriaReceitasDespesas.py

Extrai todas as categorias de receitas/despesas do Bling V3 e envia para
o BigQuery (bling_v3.dim_categoriasReceitasDespesas), substituindo a tabela
a cada execução.

Cloud Run Job — agendado via Cloud Scheduler às 05h (America/Sao_Paulo).
"""

import json
import logging
import os
import time as t

import pandas as pd
import pandas_gbq
import requests
from dotenv import load_dotenv
from flatten_json import flatten
from google.cloud import secretmanager

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ── Ambiente ──────────────────────────────────────────────────────────────────
load_dotenv()

PROJECT_ID    = os.getenv("GCP_PROJECT_ID", "ninth-expanse-285514")
SECRET_ID     = os.getenv("GCP_BLING_SECRET", "bling-tokens")
BLING_DATASET = os.getenv("BLING_DATASET", "bling_v3")
BASE_URL      = "https://api.bling.com.br/Api/v3"
REQUEST_TIMEOUT = (10, 30)


# ── Credenciais ───────────────────────────────────────────────────────────────

def pegar_tokens(secret_id: str, project_id: str) -> dict:
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_id}/versions/latest"
    response = client.access_secret_version(name=name)
    return json.loads(response.payload.data.decode("UTF-8"))


# ── Extração ──────────────────────────────────────────────────────────────────

def pegar_categorias_receitas_despesas(access_token: str) -> list:
    """Busca todas as páginas de /categorias/receitas-despesas no Bling."""
    registros = []
    pagina = 1
    limite = 100
    retry_delay = 2

    while True:
        headers = {"Authorization": f"Bearer {access_token}"}
        params  = {"pagina": pagina, "limite": limite, "tipo": 0, "situacao": 0}

        try:
            r = requests.get(
                f"{BASE_URL}/categorias/receitas-despesas",
                headers=headers,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as e:
            logger.error("Erro na requisição: %s", e)
            break

        if r.status_code == 429:
            logger.warning("Rate limit atingido. Aguardando %s s...", retry_delay)
            t.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
            continue

        if r.status_code != 200:
            logger.error("Status inesperado: %s — %s", r.status_code, r.text[:500])
            break

        data = r.json().get("data", [])
        if not data:
            logger.info("Página %d vazia — extração concluída.", pagina)
            break

        flat = [flatten(d) for d in data]
        registros.extend(flat)
        logger.info("Página %d: %d registros extraídos.", pagina, len(data))

        pagina += 1
        retry_delay = 2  # reset após sucesso bem-sucedido

    return registros


# ── Carga no BigQuery ─────────────────────────────────────────────────────────

def enviar_bq(df: pd.DataFrame) -> None:
    table = f"{BLING_DATASET}.dim_categoriasReceitasDespesas"
    pandas_gbq.to_gbq(
        df,
        table,
        project_id=PROJECT_ID,
        if_exists="replace",
    )
    logger.info("Dados enviados para %s.%s com sucesso.", PROJECT_ID, table)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    logger.info("=== dim_categoriaReceitasDespesas — início ===")

    tokens = pegar_tokens(SECRET_ID, PROJECT_ID)
    access_token = tokens["access_token"]

    registros = pegar_categorias_receitas_despesas(access_token)

    if not registros:
        logger.warning("Nenhum registro retornado. Abortando sem alterar o BQ.")
        return

    df = pd.DataFrame(registros).astype(str)
    logger.info("Total de registros: %d | Colunas: %s", len(df), list(df.columns))

    enviar_bq(df)
    logger.info("=== dim_categoriaReceitasDespesas — concluído ===")


if __name__ == "__main__":
    main()

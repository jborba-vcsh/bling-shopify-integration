-- ============================================================
-- DDL — Tabelas BigQuery para integração Shopify → Bling v3
-- Projeto: ninth-expanse-285514
-- ============================================================

-- ────────────────────────────────────────────────────────────
-- 1. Tabela existente (para referência — não recriar)
--    bling_v3.pedidos_integrados
--    Garanta que todas as colunas abaixo existam.
--    Se a tabela existir sem alguma coluna, use ALTER TABLE ADD COLUMN.
-- ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS `ninth-expanse-285514.bling_v3.pedidos_integrados` (
  numero_loja        STRING    NOT NULL,  -- numeroLoja (ex: #1234 ou iglu_order_id)
  bling_pedido_id    STRING    NOT NULL,  -- ID do pedido criado no Bling
  shopify_order_name STRING,              -- Nome do pedido Shopify (ex: #1234)
  loja_id            STRING    NOT NULL,  -- ID da loja no Bling (203378015)
  script_origem      STRING    NOT NULL,  -- 'ecommerce' ou 'iglu'
  customer_email     STRING,              -- E-mail do cliente
  data_integracao    TIMESTAMP NOT NULL   -- Data/hora da integração (UTC)
)
OPTIONS (
  description = 'Registro de pedidos Shopify integrados com sucesso no Bling'
);


-- ────────────────────────────────────────────────────────────
-- 2. Nova tabela: bling_v3.pedidos_falhos
--    Armazena pedidos que falharam na integração para retry.
-- ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS `ninth-expanse-285514.bling_v3.pedidos_falhos` (
  id                    STRING    NOT NULL,  -- UUID gerado pelo Python
  numero_loja           STRING    NOT NULL,  -- numeroLoja
  shopify_order_name    STRING,              -- Nome do pedido (#1234)
  shopify_order_id      STRING,              -- GID do pedido Shopify (para re-fetch)
  loja_id               STRING    NOT NULL,  -- ID da loja Bling
  script_origem         STRING    NOT NULL,  -- 'ecommerce' ou 'iglu'
  customer_email        STRING,
  customer_name         STRING,
  erro_mensagem         STRING,              -- Mensagem de erro (máx 500 chars)
  erro_status_code      INT64,               -- HTTP status code do erro Bling
  tentativas            INT64     NOT NULL,  -- Número de tentativas realizadas
  data_primeira_falha   TIMESTAMP NOT NULL,  -- Quando falhou pela primeira vez
  data_ultima_tentativa TIMESTAMP NOT NULL,  -- Última tentativa (inclusive retries)
  status                STRING    NOT NULL,  -- 'PENDENTE', 'RESOLVIDO', 'IGNORADO'
  resolucao             STRING               -- Descrição de como foi resolvido
)
OPTIONS (
  description = 'Pedidos Shopify que falharam na integração com Bling — para retry'
);


-- ────────────────────────────────────────────────────────────
-- CONSULTAS ÚTEIS
-- ────────────────────────────────────────────────────────────

-- Ver pedidos pendentes:
-- SELECT * FROM `ninth-expanse-285514.bling_v3.pedidos_falhos`
-- WHERE status = 'PENDENTE'
-- ORDER BY data_primeira_falha ASC;

-- Ver duplicatas no histórico integrado (para diagnóstico):
-- SELECT numero_loja, loja_id, COUNT(*) as cnt
-- FROM `ninth-expanse-285514.bling_v3.pedidos_integrados`
-- GROUP BY 1, 2
-- HAVING cnt > 1
-- ORDER BY cnt DESC;

-- Ver taxa de falha por script:
-- SELECT script_origem, status, COUNT(*) as total
-- FROM `ninth-expanse-285514.bling_v3.pedidos_falhos`
-- GROUP BY 1, 2
-- ORDER BY 1, 2;

-- Marcar pedido como IGNORADO manualmente (quando não tem solução):
-- UPDATE `ninth-expanse-285514.bling_v3.pedidos_falhos`
-- SET status = 'IGNORADO', resolucao = 'Motivo aqui'
-- WHERE numero_loja = '12345' AND loja_id = '203378015' AND status = 'PENDENTE';

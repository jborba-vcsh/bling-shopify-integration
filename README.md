# Raw Notas Fiscais - Bling API v3

Script para extração automática de notas fiscais do Bling API v3 e carregamento no BigQuery.

## 📋 Descrição

Este script realiza:
1. Extração de notas fiscais do Bling (últimos 30 dias)
2. Extração de detalhes das notas fiscais
3. Processamento e transformação dos dados
4. Carregamento no BigQuery (tabelas `raw_notas_fiscais` e `raw_detalhes_notas_fiscais`)

## 🚀 Deploy no Google Cloud Run

### Pré-requisitos

1. Google Cloud Project configurado
2. Billing ativado
3. APIs necessárias habilitadas:
   - Cloud Run API
   - Cloud Build API
   - Secret Manager API
   - BigQuery API
   - Cloud Scheduler API

### Variáveis de Ambiente Necessárias

- `GCP_BLING_SECRET`: Nome do secret no Secret Manager contendo os tokens do Bling
- `GCP_PROJECT_ID`: ID do projeto GCP
- `BLING_DATASET`: Nome do dataset no BigQuery (padrão: `bling_v3`)

### Secret Manager - Formato

O secret `GCP_BLING_SECRET` deve conter um JSON com:
```json
{
  "access_token": "seu_access_token_aqui",
  "refresh_token": "seu_refresh_token_aqui"
}
```

### Comandos de Deploy

#### 1. Build e Deploy do Cloud Run

```bash
# Definir variáveis
export PROJECT_ID="seu-project-id"
export REGION="southamerica-east1"
export SERVICE_NAME="bling-raw-notas-fiscais"
export SECRET_NAME="bling-tokens"

# Build da imagem
gcloud builds submit --tag gcr.io/$PROJECT_ID/$SERVICE_NAME

# Deploy no Cloud Run
gcloud run deploy $SERVICE_NAME \
  --image gcr.io/$PROJECT_ID/$SERVICE_NAME \
  --platform managed \
  --region $REGION \
  --no-allow-unauthenticated \
  --memory 1Gi \
  --timeout 900 \
  --set-env-vars GCP_PROJECT_ID=$PROJECT_ID,BLING_DATASET=bling_v3 \
  --set-secrets GCP_BLING_SECRET=$SECRET_NAME:latest
```

#### 2. Configurar Cloud Scheduler (Executar às 04h e 11h)

```bash
# Job para executar às 04h (horário de Brasília = 07h UTC)
gcloud scheduler jobs create http bling-notas-04h \
  --location $REGION \
  --schedule "0 7 * * *" \
  --time-zone "America/Sao_Paulo" \
  --uri "https://$SERVICE_NAME-HASH-$REGION.a.run.app" \
  --http-method POST \
  --oidc-service-account-email SERVICE_ACCOUNT@$PROJECT_ID.iam.gserviceaccount.com \
  --attempt-deadline 15m

# Job para executar às 11h (horário de Brasília = 14h UTC)
gcloud scheduler jobs create http bling-notas-11h \
  --location $REGION \
  --schedule "0 14 * * *" \
  --time-zone "America/Sao_Paulo" \
  --uri "https://$SERVICE_NAME-HASH-$REGION.a.run.app" \
  --http-method POST \
  --oidc-service-account-email SERVICE_ACCOUNT@$PROJECT_ID.iam.gserviceaccount.com \
  --attempt-deadline 15m
```

**Nota**: Substitua `HASH` pela URL real do serviço após o deploy e `SERVICE_ACCOUNT` pela conta de serviço apropriada.

#### 3. Criar Service Account e Permissões

```bash
# Criar service account
gcloud iam service-accounts create bling-scheduler \
  --display-name "Bling Scheduler Service Account"

# Dar permissão para invocar Cloud Run
gcloud run services add-iam-policy-binding $SERVICE_NAME \
  --region $REGION \
  --member serviceAccount:bling-scheduler@$PROJECT_ID.iam.gserviceaccount.com \
  --role roles/run.invoker

# Dar permissão para acessar Secret Manager
gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member serviceAccount:bling-scheduler@$PROJECT_ID.iam.gserviceaccount.com \
  --role roles/secretmanager.secretAccessor

# Dar permissão para escrever no BigQuery
gcloud projects add-iam-policy-binding $PROJECT_ID \
  --member serviceAccount:bling-scheduler@$PROJECT_ID.iam.gserviceaccount.com \
  --role roles/bigquery.dataEditor
```

## 📝 Estrutura dos Dados

### Tabela: `raw_notas_fiscais`
Contém as notas fiscais básicas com informações de:
- ID, número, data de emissão
- Tipo (entrada/saída)
- Situação (autorizada, cancelada, etc.)
- Natureza da operação
- Contato (cliente/fornecedor)

### Tabela: `raw_detalhes_notas_fiscais`
Contém os detalhes expandidos incluindo:
- Itens da nota fiscal
- Valores e impostos
- Informações de transporte
- Vendedor
- Tributação

## 🔧 Desenvolvimento Local

```bash
# Instalar dependências
pip install -r requirements.txt

# Configurar credenciais localmente
export GOOGLE_APPLICATION_CREDENTIALS="path/to/credentials.json"
export GCP_PROJECT_ID="seu-project-id"
export GCP_BLING_SECRET="nome-do-secret"
export BLING_DATASET="bling_v3"

# Executar
python raw_notas_fiscais.py
```

## 📊 Logs e Monitoramento

Visualizar logs no Cloud Run:
```bash
gcloud run logs read $SERVICE_NAME --region $REGION
```

## 🔄 Atualização do Script

Para atualizar após modificações:
```bash
# Rebuild e redeploy
gcloud builds submit --tag gcr.io/$PROJECT_ID/$SERVICE_NAME
gcloud run deploy $SERVICE_NAME \
  --image gcr.io/$PROJECT_ID/$SERVICE_NAME \
  --region $REGION
```

## ⚠️ Troubleshooting

### Timeout
Se o script estiver demorando muito:
- Aumente o timeout: `--timeout 1800` (máx 60 minutos)
- Aumente a memória: `--memory 2Gi`
- Reduza o intervalo de datas processadas

### Rate Limit do Bling
O script já possui retry logic para lidar com rate limits (429).

### Erros de Autenticação
Verifique se:
- O secret está no formato correto (JSON)
- Os tokens estão válidos
- A service account tem permissão para acessar o Secret Manager

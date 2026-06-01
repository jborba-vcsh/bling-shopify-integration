#!/bin/bash

# Script de Deploy para Cloud Run - Raw Notas Fiscais Bling
# Este script faz o deploy completo do serviço no GCP

set -e

# ====================================
# CONFIGURAÇÕES - AJUSTE AQUI
# ====================================
PROJECT_ID="seu-project-id"
REGION="southamerica-east1"
SERVICE_NAME="bling-raw-notas-fiscais"
SECRET_NAME="bling-tokens"
DATASET="bling_v3"

# ====================================
# VALIDAÇÕES
# ====================================
echo "🔍 Validando configurações..."

if [ "$PROJECT_ID" == "seu-project-id" ]; then
    echo "❌ ERRO: Configure o PROJECT_ID no script antes de executar!"
    exit 1
fi

# Verificar se está autenticado
gcloud config get-value project &> /dev/null || {
    echo "❌ ERRO: Faça login no GCloud: gcloud auth login"
    exit 1
}

# ====================================
# HABILITAR APIs
# ====================================
echo "🔧 Habilitando APIs necessárias..."
gcloud services enable \
    run.googleapis.com \
    cloudbuild.googleapis.com \
    secretmanager.googleapis.com \
    bigquery.googleapis.com \
    cloudscheduler.googleapis.com \
    --project=$PROJECT_ID

# ====================================
# BUILD E DEPLOY
# ====================================
echo "🏗️  Fazendo build da imagem..."
gcloud builds submit --tag gcr.io/$PROJECT_ID/$SERVICE_NAME --project=$PROJECT_ID

echo "🚀 Fazendo deploy no Cloud Run..."
gcloud run deploy $SERVICE_NAME \
    --image gcr.io/$PROJECT_ID/$SERVICE_NAME \
    --platform managed \
    --region $REGION \
    --no-allow-unauthenticated \
    --memory 1Gi \
    --timeout 900 \
    --max-instances 1 \
    --set-env-vars GCP_PROJECT_ID=$PROJECT_ID,BLING_DATASET=$DATASET \
    --set-secrets GCP_BLING_SECRET=$SECRET_NAME:latest \
    --project=$PROJECT_ID

# Pegar URL do serviço
SERVICE_URL=$(gcloud run services describe $SERVICE_NAME --region=$REGION --format='value(status.url)' --project=$PROJECT_ID)
echo "✅ Serviço deployado em: $SERVICE_URL"

# ====================================
# SERVICE ACCOUNT (se não existir)
# ====================================
echo "🔐 Configurando Service Account..."
SA_NAME="bling-scheduler"
SA_EMAIL="$SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"

# Verificar se existe
if gcloud iam service-accounts describe $SA_EMAIL --project=$PROJECT_ID &> /dev/null; then
    echo "✅ Service Account já existe: $SA_EMAIL"
else
    echo "📝 Criando Service Account..."
    gcloud iam service-accounts create $SA_NAME \
        --display-name "Bling Scheduler Service Account" \
        --project=$PROJECT_ID
fi

# ====================================
# PERMISSÕES
# ====================================
echo "🔑 Configurando permissões..."

# Cloud Run Invoker
gcloud run services add-iam-policy-binding $SERVICE_NAME \
    --region=$REGION \
    --member="serviceAccount:$SA_EMAIL" \
    --role="roles/run.invoker" \
    --project=$PROJECT_ID

# Secret Manager
gcloud projects add-iam-policy-binding $PROJECT_ID \
    --member="serviceAccount:$SA_EMAIL" \
    --role="roles/secretmanager.secretAccessor"

# BigQuery Data Editor
gcloud projects add-iam-policy-binding $PROJECT_ID \
    --member="serviceAccount:$SA_EMAIL" \
    --role="roles/bigquery.dataEditor"

# ====================================
# CLOUD SCHEDULER
# ====================================
echo "⏰ Configurando Cloud Scheduler..."

# Job às 04h (07h UTC)
JOB_NAME_04H="bling-notas-04h"
if gcloud scheduler jobs describe $JOB_NAME_04H --location=$REGION --project=$PROJECT_ID &> /dev/null; then
    echo "⚠️  Job $JOB_NAME_04H já existe. Atualizando..."
    gcloud scheduler jobs delete $JOB_NAME_04H --location=$REGION --project=$PROJECT_ID --quiet
fi

gcloud scheduler jobs create http $JOB_NAME_04H \
    --location=$REGION \
    --schedule="0 7 * * *" \
    --time-zone="America/Sao_Paulo" \
    --uri="$SERVICE_URL" \
    --http-method=POST \
    --oidc-service-account-email=$SA_EMAIL \
    --attempt-deadline=15m \
    --project=$PROJECT_ID

echo "✅ Job criado: $JOB_NAME_04H (executa às 04h BRT)"

# Job às 11h (14h UTC)
JOB_NAME_11H="bling-notas-11h"
if gcloud scheduler jobs describe $JOB_NAME_11H --location=$REGION --project=$PROJECT_ID &> /dev/null; then
    echo "⚠️  Job $JOB_NAME_11H já existe. Atualizando..."
    gcloud scheduler jobs delete $JOB_NAME_11H --location=$REGION --project=$PROJECT_ID --quiet
fi

gcloud scheduler jobs create http $JOB_NAME_11H \
    --location=$REGION \
    --schedule="0 14 * * *" \
    --time-zone="America/Sao_Paulo" \
    --uri="$SERVICE_URL" \
    --http-method=POST \
    --oidc-service-account-email=$SA_EMAIL \
    --attempt-deadline=15m \
    --project=$PROJECT_ID

echo "✅ Job criado: $JOB_NAME_11H (executa às 11h BRT)"

# ====================================
# RESUMO
# ====================================
echo ""
echo "======================================"
echo "✅ DEPLOY CONCLUÍDO COM SUCESSO!"
echo "======================================"
echo ""
echo "📋 Informações do deploy:"
echo "   Project ID: $PROJECT_ID"
echo "   Região: $REGION"
echo "   Serviço: $SERVICE_NAME"
echo "   URL: $SERVICE_URL"
echo ""
echo "⏰ Agendamentos configurados:"
echo "   - Todos os dias às 04h BRT"
echo "   - Todos os dias às 11h BRT"
echo ""
echo "📝 Para testar manualmente:"
echo "   gcloud run services invoke $SERVICE_NAME --region=$REGION"
echo ""
echo "📊 Para visualizar logs:"
echo "   gcloud run logs read $SERVICE_NAME --region=$REGION"
echo ""
echo "🔧 Para listar jobs agendados:"
echo "   gcloud scheduler jobs list --location=$REGION"
echo ""

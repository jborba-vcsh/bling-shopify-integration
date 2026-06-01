# Script de Deploy para Cloud Run - Raw Notas Fiscais Bling
# Este script faz o deploy completo do serviço no GCP (Windows/PowerShell)

$ErrorActionPreference = "Stop"

# ====================================
# CONFIGURAÇÕES - AJUSTE AQUI
# ====================================
$PROJECT_ID = "ninth-expanse-285514"
$REGION = "southamerica-east1"
$SERVICE_NAME = "bling-raw-notas-fiscais"
$SECRET_NAME = "bling-tokens"
$DATASET = "bling_v3"

# ====================================
# VALIDAÇÕES
# ====================================
Write-Host "Validando configuracoes..." -ForegroundColor Cyan

if ($PROJECT_ID -eq "seu-project-id") {
    Write-Host "ERRO: Configure o PROJECT_ID no script antes de executar!" -ForegroundColor Red
    exit 1
}

# Verificar se o secret existe
Write-Host "Verificando se o secret '$SECRET_NAME' existe no Secret Manager..." -ForegroundColor Cyan
$secretExists = gcloud secrets describe $SECRET_NAME --project=$PROJECT_ID 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "AVISO: O secret '$SECRET_NAME' nao existe no Secret Manager!" -ForegroundColor Yellow
    Write-Host "Para criar o secret, execute:" -ForegroundColor Yellow
    Write-Host ""
    Write-Host "  # Criar um arquivo JSON com os tokens:" -ForegroundColor White
    Write-Host "  echo '{ `"access_token`": `"seu_token_aqui`", `"refresh_token`": `"seu_refresh_token`" }' | gcloud secrets create $SECRET_NAME --data-file=- --project=$PROJECT_ID" -ForegroundColor White
    Write-Host ""
    Write-Host "Deseja continuar sem o secret (nao recomendado)? (S/N)" -ForegroundColor Yellow
    $resposta = Read-Host
    if ($resposta -ne "S" -and $resposta -ne "s") {
        Write-Host "Deploy cancelado." -ForegroundColor Red
        exit 1
    }
} else {
    Write-Host "Secret encontrado com sucesso!" -ForegroundColor Green
}


# Verificar se gcloud está instalado
try {
    gcloud --version | Out-Null
} catch {
    Write-Host "ERRO: Google Cloud SDK nao encontrado. Instale em: https://cloud.google.com/sdk/docs/install" -ForegroundColor Red
    exit 1
}

# ====================================
# HABILITAR APIs
# ====================================
Write-Host "Habilitando APIs necessarias..." -ForegroundColor Cyan
gcloud services enable `
    run.googleapis.com `
    cloudbuild.googleapis.com `
    secretmanager.googleapis.com `
    bigquery.googleapis.com `
    cloudscheduler.googleapis.com `
    --project=$PROJECT_ID

# ====================================
# BUILD E DEPLOY
# ====================================
Write-Host "Fazendo build da imagem..." -ForegroundColor Cyan
gcloud builds submit --tag "gcr.io/$PROJECT_ID/$SERVICE_NAME" --project=$PROJECT_ID

Write-Host "Fazendo deploy no Cloud Run..." -ForegroundColor Cyan
gcloud run deploy $SERVICE_NAME `
    --image "gcr.io/$PROJECT_ID/$SERVICE_NAME" `
    --platform managed `
    --region $REGION `
    --no-allow-unauthenticated `
    --memory 1Gi `
    --timeout 900 `
    --max-instances 1 `
    --set-env-vars "GCP_PROJECT_ID=$PROJECT_ID,BLING_DATASET=$DATASET,GCP_BLING_SECRET=$SECRET_NAME" `
    --service-account="$PROJECT_ID@appspot.gserviceaccount.com" `
    --project=$PROJECT_ID

# Pegar URL do serviço
$SERVICE_URL = gcloud run services describe $SERVICE_NAME --region=$REGION --format='value(status.url)' --project=$PROJECT_ID
Write-Host "Servico deployado em: $SERVICE_URL" -ForegroundColor Green

# ====================================
# SERVICE ACCOUNT (se não existir)
# ====================================
Write-Host "Configurando Service Account..." -ForegroundColor Cyan
$SA_NAME = "bling-scheduler"
$SA_EMAIL = "$SA_NAME@$PROJECT_ID.iam.gserviceaccount.com"

# Verificar se existe tentando criar (ignora erro se já existir)
$ErrorActionPreference = "SilentlyContinue"
gcloud iam service-accounts create $SA_NAME `
    --display-name "Bling Scheduler Service Account" `
    --project=$PROJECT_ID 2>$null

if ($LASTEXITCODE -eq 0) {
    Write-Host "Service Account criada: $SA_EMAIL" -ForegroundColor Green
} else {
    Write-Host "Service Account ja existe: $SA_EMAIL" -ForegroundColor Green
}
$ErrorActionPreference = "Stop"


# ====================================
# PERMISSÕES
# ====================================
Write-Host "Configurando permissoes..." -ForegroundColor Cyan

# Permissão para o Cloud Run (App Engine default service account) acessar o Secret Manager
$CLOUDRUN_SA = "$PROJECT_ID@appspot.gserviceaccount.com"
Write-Host "Dando permissao ao Cloud Run para acessar secrets..." -ForegroundColor Cyan
gcloud secrets add-iam-policy-binding $SECRET_NAME `
    --member="serviceAccount:$CLOUDRUN_SA" `
    --role="roles/secretmanager.secretAccessor" `
    --project=$PROJECT_ID

# Cloud Run Invoker
gcloud run services add-iam-policy-binding $SERVICE_NAME `
    --region=$REGION `
    --member="serviceAccount:$SA_EMAIL" `
    --role="roles/run.invoker" `
    --project=$PROJECT_ID

# Secret Manager para scheduler
gcloud secrets add-iam-policy-binding $SECRET_NAME `
    --member="serviceAccount:$SA_EMAIL" `
    --role="roles/secretmanager.secretAccessor" `
    --project=$PROJECT_ID

# BigQuery Data Editor para Cloud Run
gcloud projects add-iam-policy-binding $PROJECT_ID `
    --member="serviceAccount:$CLOUDRUN_SA" `
    --role="roles/bigquery.dataEditor"

# BigQuery Data Editor para scheduler
gcloud projects add-iam-policy-binding $PROJECT_ID `
    --member="serviceAccount:$SA_EMAIL" `
    --role="roles/bigquery.dataEditor"

# ====================================
# CLOUD SCHEDULER
# ====================================
Write-Host "Configurando Cloud Scheduler..." -ForegroundColor Cyan

# Job às 04h (07h UTC)
$JOB_NAME_04H = "bling-notas-04h"
$ErrorActionPreference = "SilentlyContinue"
$jobExists = gcloud scheduler jobs describe $JOB_NAME_04H --location=$REGION --project=$PROJECT_ID 2>$null
$ErrorActionPreference = "Stop"

if ($LASTEXITCODE -eq 0) {
    Write-Host "Job $JOB_NAME_04H ja existe. Atualizando..." -ForegroundColor Yellow
    gcloud scheduler jobs delete $JOB_NAME_04H --location=$REGION --project=$PROJECT_ID --quiet
}

gcloud scheduler jobs create http $JOB_NAME_04H `
    --location=$REGION `
    --schedule="0 7 * * *" `
    --time-zone="America/Sao_Paulo" `
    --uri="$SERVICE_URL" `
    --http-method=POST `
    --oidc-service-account-email=$SA_EMAIL `
    --attempt-deadline=15m `
    --project=$PROJECT_ID

Write-Host "Job criado: $JOB_NAME_04H (executa as 04h BRT)" -ForegroundColor Green

# Job às 11h (14h UTC)
$JOB_NAME_11H = "bling-notas-11h"
$ErrorActionPreference = "SilentlyContinue"
$jobExists = gcloud scheduler jobs describe $JOB_NAME_11H --location=$REGION --project=$PROJECT_ID 2>$null
$ErrorActionPreference = "Stop"

if ($LASTEXITCODE -eq 0) {
    Write-Host "Job $JOB_NAME_11H ja existe. Atualizando..." -ForegroundColor Yellow
    gcloud scheduler jobs delete $JOB_NAME_11H --location=$REGION --project=$PROJECT_ID --quiet
}

gcloud scheduler jobs create http $JOB_NAME_11H `
    --location=$REGION `
    --schedule="0 14 * * *" `
    --time-zone="America/Sao_Paulo" `
    --uri="$SERVICE_URL" `
    --http-method=POST `
    --oidc-service-account-email=$SA_EMAIL `
    --attempt-deadline=15m `
    --project=$PROJECT_ID

Write-Host "Job criado: $JOB_NAME_11H (executa as 11h BRT)" -ForegroundColor Green

# ====================================
# RESUMO
# ====================================
Write-Host ""
Write-Host "======================================" -ForegroundColor Green
Write-Host "DEPLOY CONCLUIDO COM SUCESSO!" -ForegroundColor Green
Write-Host "======================================" -ForegroundColor Green
Write-Host ""
Write-Host "Informacoes do deploy:" -ForegroundColor Cyan
Write-Host "   Project ID: $PROJECT_ID"
Write-Host "   Região: $REGION"
Write-Host "   Serviço: $SERVICE_NAME"
Write-Host "   URL: $SERVICE_URL"
Write-Host ""
Write-Host "Agendamentos configurados:" -ForegroundColor Cyan
Write-Host "   - Todos os dias as 04h BRT"
Write-Host "   - Todos os dias as 11h BRT"
Write-Host ""
Write-Host "Para testar manualmente:" -ForegroundColor Yellow
Write-Host "   gcloud run services invoke $SERVICE_NAME --region=$REGION"
Write-Host ""
Write-Host "Para visualizar logs:" -ForegroundColor Yellow
Write-Host "   gcloud run logs read $SERVICE_NAME --region=$REGION"
Write-Host ""
Write-Host "Para listar jobs agendados:" -ForegroundColor Yellow
Write-Host "   gcloud scheduler jobs list --location=$REGION"
Write-Host ""

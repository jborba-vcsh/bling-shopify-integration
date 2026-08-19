# ============================================================
# Deploy Cloud Run Jobs v3  -  Shopify -> Bling
# ============================================================
# Jobs criados:
#   bling-iglu-v3        ->  python shopify_iglu_bling_v3.py
#   bling-ecommerce-v3   ->  python shopify_ecommerce_bling_v3.py
#   bling-dim-categorias-v3 -> python dim_categoriaReceitasDespesas.py
#
# Pre-requisitos:
#   1. gcloud CLI instalado e autenticado   (gcloud auth login)
#   2. ADC configurado                      (gcloud auth application-default login)
#   3. Secret 'bling-tokens' ja existe em Secret Manager (JSON com access_token)
#   4. Secret 'shopify' criado com o JSON das credenciais Shopify:
#        gcloud secrets create shopify --project=ninth-expanse-285514
#        echo '{"SHOPIFY_BR_ACCESS_TOKEN":"shpat_...", "SHOPIFY_BR_DOMAIN":"yuu90p-gz"}' |
#          gcloud secrets versions add shopify --data-file=- --project=ninth-expanse-285514
# ============================================================

$ErrorActionPreference = "Stop"

# ====================================
# CONFIGURACOES
# ====================================
$PROJECT_ID    = "ninth-expanse-285514"
$REGION        = "southamerica-east1"
$IMAGE_NAME    = "bling-v3-jobs"
$IMAGE_URI     = "gcr.io/$PROJECT_ID/$IMAGE_NAME"
$SA_EMAIL      = "$PROJECT_ID@appspot.gserviceaccount.com"   # App Engine default SA
$DATASET       = "bling_v3"
$BLING_SECRET   = "bling-tokens"
$SHOPIFY_SECRET  = "shopify"
$DISCORD_SECRET  = "DISCORD_WEBHOOK_URL"

# ====================================
# VERIFICACOES INICIAIS
# ====================================
Write-Host "`n[1/6] Verificando pre-requisitos..." -ForegroundColor Cyan

# gcloud instalado?
try { gcloud --version | Out-Null } catch {
    Write-Host "ERRO: gcloud CLI nao encontrado." -ForegroundColor Red; exit 1
}

# Projeto configurado
gcloud config set project $PROJECT_ID | Out-Null
Write-Host "  Projeto: $PROJECT_ID" -ForegroundColor Green

# Secrets existem?
foreach ($sec in @($BLING_SECRET, $SHOPIFY_SECRET, $DISCORD_SECRET)) {
    $ErrorActionPreference = "SilentlyContinue"
    gcloud secrets describe $sec --project=$PROJECT_ID 2>$null | Out-Null
    $ErrorActionPreference = "Stop"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  ERRO: Secret '$sec' nao encontrado no Secret Manager!" -ForegroundColor Red
        Write-Host "  Crie-o antes de rodar o deploy. Veja o cabecalho deste script." -ForegroundColor Yellow
        exit 1
    }
    Write-Host "  Secret '$sec': OK" -ForegroundColor Green
}

# ====================================
# HABILITAR APIs
# ====================================
Write-Host "`n[2/6] Habilitando APIs GCP..." -ForegroundColor Cyan
gcloud services enable `
    run.googleapis.com `
    cloudbuild.googleapis.com `
    secretmanager.googleapis.com `
    bigquery.googleapis.com `
    cloudscheduler.googleapis.com `
    --project=$PROJECT_ID

# ====================================
# PERMISSOES NO SECRET MANAGER
# ====================================
Write-Host "`n[3/6] Configurando permissoes de Secret Manager..." -ForegroundColor Cyan
foreach ($sec in @($BLING_SECRET, $SHOPIFY_SECRET, $DISCORD_SECRET)) {
    gcloud secrets add-iam-policy-binding $sec `
        --member="serviceAccount:$SA_EMAIL" `
        --role="roles/secretmanager.secretAccessor" `
        --project=$PROJECT_ID | Out-Null
    Write-Host "  SA pode ler secret '$sec': OK" -ForegroundColor Green
}

# ====================================
# BUILD DA IMAGEM
# ====================================
Write-Host "`n[4/6] Build da imagem Docker (Dockerfile.v3)..." -ForegroundColor Cyan
gcloud builds submit `
    --config cloudbuild.v3.yaml `
    --suppress-logs `
    . `
    --project=$PROJECT_ID

Write-Host "  Imagem: $IMAGE_URI" -ForegroundColor Green

# ====================================
# CRIAR / ATUALIZAR CLOUD RUN JOBS
# ====================================
Write-Host "`n[5/6] Criando/atualizando Cloud Run Jobs (Shopify)..." -ForegroundColor Cyan

$jobs = @(
    @{ name = "bling-iglu-v3";       cmd = "python,shopify_iglu_bling_v3.py" },
    @{ name = "bling-ecommerce-v3";  cmd = "python,shopify_ecommerce_bling_v3.py" }
)

foreach ($job in $jobs) {
    $jobName = $job.name
    $jobCmd  = $job.cmd

    # Verificar se job ja existe
    $ErrorActionPreference = "SilentlyContinue"
    gcloud run jobs describe $jobName --region=$REGION --project=$PROJECT_ID 2>$null | Out-Null
    $action = if ($LASTEXITCODE -eq 0) { "update" } else { "create" }
    $ErrorActionPreference = "Stop"

    Write-Host "  $action job: $jobName" -ForegroundColor White

    # O script a executar e o segundo elemento do jobCmd (depois de "python,")
    $scriptFile = ($jobCmd -split ',')[1]

    $commonArgs = @(
        "run", "jobs", $action, $jobName,
        "--image", $IMAGE_URI,
        "--region", $REGION,
        "--service-account", $SA_EMAIL,
        "--memory", "512Mi",
        "--cpu", "1",
        "--task-timeout", "900s",
        "--max-retries", "0",
        "--parallelism", "1",
        "--command", "python",
        "--args", $scriptFile,
        "--set-env-vars", "GCP_PROJECT_ID=$PROJECT_ID,BLING_DATASET=$DATASET,GCP_BLING_SECRET=$BLING_SECRET,PYTHONUTF8=1",
        "--set-secrets", "SHOPIFY=${SHOPIFY_SECRET}:latest,DISCORD_WEBHOOK_URL=${DISCORD_SECRET}:latest",
        "--project", $PROJECT_ID
    )

    & gcloud @commonArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  ERRO ao $action job '$jobName'" -ForegroundColor Red; exit 1
    }
    Write-Host "  Job '$jobName': OK" -ForegroundColor Green
}

# ====================================
# CLOUD SCHEDULER  - Jobs Shopify
#   Semana  (seg-sex): a cada 40 min   */40 * * * 1-5
#   FDS (sab-dom):     a cada 3 horas  0 */3 * * 0,6
# ====================================
Write-Host "`n[6/6] Configurando Cloud Scheduler (seg-sex 40min / fds 3h)..." -ForegroundColor Cyan

# Service account para o Scheduler invocar o Job
$SCHEDULER_SA = "bling-scheduler@$PROJECT_ID.iam.gserviceaccount.com"

# Criar SA se nao existir
$ErrorActionPreference = "SilentlyContinue"
gcloud iam service-accounts describe $SCHEDULER_SA --project=$PROJECT_ID 2>$null | Out-Null
$ErrorActionPreference = "Stop"
if ($LASTEXITCODE -ne 0) {
    gcloud iam service-accounts create "bling-scheduler" `
        --display-name "Bling Scheduler" `
        --project=$PROJECT_ID
    Write-Host "  Service Account criada: $SCHEDULER_SA" -ForegroundColor Green
} else {
    Write-Host "  Service Account ja existe: $SCHEDULER_SA" -ForegroundColor Green
}

# Permissao para invocar Cloud Run Jobs
gcloud projects add-iam-policy-binding $PROJECT_ID `
    --member="serviceAccount:$SCHEDULER_SA" `
    --role="roles/run.invoker" | Out-Null

$CRON_WEEK    = "*/40 * * * 1-5"
$CRON_WEEKEND = "0 */3 * * 0,6"
$TZ           = "America/Sao_Paulo"

foreach ($job in $jobs) {
    $jobName = $job.name
    $jobUri  = "https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/${jobName}:run"

    # --- Scheduler de semana ---
    $schedWeek = "sched-$jobName"
    $ErrorActionPreference = "SilentlyContinue"
    gcloud scheduler jobs describe $schedWeek --location=$REGION --project=$PROJECT_ID 2>$null | Out-Null
    $weekExists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"

    $weekAction = if ($weekExists) { "update" } else { "create" }
    Write-Host "  $weekAction scheduler: $schedWeek  ($CRON_WEEK)" -ForegroundColor White
    & gcloud scheduler jobs $weekAction http $schedWeek `
        --schedule=$CRON_WEEK `
        --time-zone=$TZ `
        --uri=$jobUri `
        --http-method=POST `
        --oauth-service-account-email=$SCHEDULER_SA `
        --location=$REGION `
        --project=$PROJECT_ID
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  AVISO: Falha ao $weekAction '$schedWeek'" -ForegroundColor Yellow
    } else {
        Write-Host "  ${schedWeek}: OK" -ForegroundColor Green
    }

    # --- Scheduler de fim de semana ---
    $schedFds = "sched-$jobName-weekend"
    $ErrorActionPreference = "SilentlyContinue"
    gcloud scheduler jobs describe $schedFds --location=$REGION --project=$PROJECT_ID 2>$null | Out-Null
    $fdsExists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"

    $fdsAction = if ($fdsExists) { "update" } else { "create" }
    Write-Host "  $fdsAction scheduler: $schedFds  ($CRON_WEEKEND)" -ForegroundColor White
    & gcloud scheduler jobs $fdsAction http $schedFds `
        --schedule=$CRON_WEEKEND `
        --time-zone=$TZ `
        --uri=$jobUri `
        --http-method=POST `
        --oauth-service-account-email=$SCHEDULER_SA `
        --location=$REGION `
        --project=$PROJECT_ID
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  AVISO: Falha ao $fdsAction '$schedFds'" -ForegroundColor Yellow
    } else {
        Write-Host "  ${schedFds}: OK" -ForegroundColor Green
    }
}

# ====================================
# JOB: dim-categorias-v3  (05h BRT)
# ====================================
Write-Host "`n[Extra] Criando/atualizando job bling-dim-categorias-v3..." -ForegroundColor Cyan

$DIM_JOB_NAME  = "bling-dim-categorias-v3"
$DIM_SCHEDULER = "sched-$DIM_JOB_NAME"
$DIM_JOB_URI   = "https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/${DIM_JOB_NAME}:run"

$ErrorActionPreference = "SilentlyContinue"
gcloud run jobs describe $DIM_JOB_NAME --region=$REGION --project=$PROJECT_ID 2>$null | Out-Null
$dimAction = if ($LASTEXITCODE -eq 0) { "update" } else { "create" }
$ErrorActionPreference = "Stop"

Write-Host "  $dimAction job: $DIM_JOB_NAME" -ForegroundColor White

$dimArgs = @(
    "run", "jobs", $dimAction, $DIM_JOB_NAME,
    "--image", $IMAGE_URI,
    "--region", $REGION,
    "--service-account", $SA_EMAIL,
    "--memory", "512Mi",
    "--cpu", "1",
    "--task-timeout", "300s",
    "--max-retries", "2",
    "--parallelism", "1",
    "--command", "python",
    "--args", "dim_categoriaReceitasDespesas.py",
    "--set-env-vars", "GCP_PROJECT_ID=$PROJECT_ID,BLING_DATASET=$DATASET,GCP_BLING_SECRET=$BLING_SECRET,PYTHONUTF8=1",
    "--project", $PROJECT_ID
)

& gcloud @dimArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "  ERRO ao $dimAction job '$DIM_JOB_NAME'" -ForegroundColor Red; exit 1
}
Write-Host "  Job '$DIM_JOB_NAME': OK" -ForegroundColor Green

# Cloud Scheduler - 05h horario de Brasilia (America/Sao_Paulo)
$ErrorActionPreference = "SilentlyContinue"
gcloud scheduler jobs describe $DIM_SCHEDULER --location=$REGION --project=$PROJECT_ID 2>$null | Out-Null
$dimSchedExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

Write-Host "  Scheduler: $DIM_SCHEDULER  (0 5 * * *  America/Sao_Paulo)" -ForegroundColor White

if ($dimSchedExists) {
    gcloud scheduler jobs update http $DIM_SCHEDULER `
        --schedule="0 5 * * *" `
        --time-zone="America/Sao_Paulo" `
        --uri=$DIM_JOB_URI `
        --http-method=POST `
        --oauth-service-account-email=$SCHEDULER_SA `
        --location=$REGION `
        --project=$PROJECT_ID
} else {
    gcloud scheduler jobs create http $DIM_SCHEDULER `
        --schedule="0 5 * * *" `
        --time-zone="America/Sao_Paulo" `
        --uri=$DIM_JOB_URI `
        --http-method=POST `
        --oauth-service-account-email=$SCHEDULER_SA `
        --location=$REGION `
        --project=$PROJECT_ID
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "  AVISO: Falha ao configurar scheduler '$DIM_SCHEDULER' (pode criar manualmente)" -ForegroundColor Yellow
} else {
    Write-Host "  Scheduler '$DIM_SCHEDULER': OK  (0 5 * * *  America/Sao_Paulo)" -ForegroundColor Green
}

# ====================================
# JOB: contas-pagar-v3  (Dom/Ter/Qui 22h BRT)
# ====================================
Write-Host "`n[Extra] Criando/atualizando job bling-contas-pagar-v3..." -ForegroundColor Cyan

$CP_JOB_NAME  = "bling-contas-pagar-v3"
$CP_SCHEDULER = "sched-$CP_JOB_NAME"
$CP_JOB_URI   = "https://$REGION-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/$PROJECT_ID/jobs/${CP_JOB_NAME}:run"

$ErrorActionPreference = "SilentlyContinue"
gcloud run jobs describe $CP_JOB_NAME --region=$REGION --project=$PROJECT_ID 2>$null | Out-Null
$cpAction = if ($LASTEXITCODE -eq 0) { "update" } else { "create" }
$ErrorActionPreference = "Stop"

Write-Host "  $cpAction job: $CP_JOB_NAME" -ForegroundColor White

$cpArgs = @(
    "run", "jobs", $cpAction, $CP_JOB_NAME,
    "--image", $IMAGE_URI,
    "--region", $REGION,
    "--service-account", $SA_EMAIL,
    "--memory", "1Gi",
    "--cpu", "1",
    "--task-timeout", "7200s",
    "--max-retries", "1",
    "--parallelism", "1",
    "--command", "python",
    "--args", "contas_pagar.py",
    "--set-env-vars", "GCP_PROJECT_ID=$PROJECT_ID,BLING_DATASET=$DATASET,GCP_BLING_SECRET=$BLING_SECRET,PYTHONUTF8=1,CP_REFRESH_POR_EXECUCAO=900",
    "--set-secrets", "DISCORD_WEBHOOK_URL=${DISCORD_SECRET}:latest",
    "--project", $PROJECT_ID
)

& gcloud @cpArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "  ERRO ao $cpAction job '$CP_JOB_NAME'" -ForegroundColor Red; exit 1
}
Write-Host "  Job '$CP_JOB_NAME': OK" -ForegroundColor Green

# Cloud Scheduler - Dom/Ter/Qui 22h horario de Brasilia (America/Sao_Paulo)
$ErrorActionPreference = "SilentlyContinue"
gcloud scheduler jobs describe $CP_SCHEDULER --location=$REGION --project=$PROJECT_ID 2>$null | Out-Null
$cpSchedExists = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = "Stop"

Write-Host "  Scheduler: $CP_SCHEDULER  (0 22 * * 0,2,4  America/Sao_Paulo)" -ForegroundColor White

if ($cpSchedExists) {
    gcloud scheduler jobs update http $CP_SCHEDULER `
        --schedule="0 22 * * 0,2,4" `
        --time-zone="America/Sao_Paulo" `
        --uri=$CP_JOB_URI `
        --http-method=POST `
        --oauth-service-account-email=$SCHEDULER_SA `
        --location=$REGION `
        --project=$PROJECT_ID
} else {
    gcloud scheduler jobs create http $CP_SCHEDULER `
        --schedule="0 22 * * 0,2,4" `
        --time-zone="America/Sao_Paulo" `
        --uri=$CP_JOB_URI `
        --http-method=POST `
        --oauth-service-account-email=$SCHEDULER_SA `
        --location=$REGION `
        --project=$PROJECT_ID
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "  AVISO: Falha ao configurar scheduler '$CP_SCHEDULER' (pode criar manualmente)" -ForegroundColor Yellow
} else {
    Write-Host "  Scheduler '$CP_SCHEDULER': OK  (0 22 * * 0,2,4  America/Sao_Paulo)" -ForegroundColor Green
}

# ====================================
# RESUMO FINAL
# ====================================
Write-Host "`n============================================================" -ForegroundColor Cyan
Write-Host "  DEPLOY CONCLUIDO" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Imagem  : $IMAGE_URI"
Write-Host "  Jobs    :"
Write-Host "    bling-iglu-v3           -> python shopify_iglu_bling_v3.py        (seg-sex 40min / fds 3h)"
Write-Host "    bling-ecommerce-v3      -> python shopify_ecommerce_bling_v3.py   (seg-sex 40min / fds 3h)"
Write-Host "    bling-dim-categorias-v3 -> python dim_categoriaReceitasDespesas.py (0 5 * * * BRT)"
Write-Host "    bling-contas-pagar-v3   -> python contas_pagar.py                 (0 22 * * 0,2,4 BRT)"
Write-Host ""
Write-Host "  Para testar manualmente:"
Write-Host "    gcloud run jobs execute bling-iglu-v3           --region=$REGION --project=$PROJECT_ID --wait"
Write-Host "    gcloud run jobs execute bling-ecommerce-v3      --region=$REGION --project=$PROJECT_ID --wait"
Write-Host "    gcloud run jobs execute bling-dim-categorias-v3 --region=$REGION --project=$PROJECT_ID --wait"
Write-Host "    gcloud run jobs execute bling-contas-pagar-v3   --region=$REGION --project=$PROJECT_ID --wait"
Write-Host ""
Write-Host "  Logs:"
Write-Host "    gcloud run jobs logs read bling-dim-categorias-v3 --region=$REGION --project=$PROJECT_ID --limit=50"
Write-Host "    gcloud run jobs logs read bling-contas-pagar-v3   --region=$REGION --project=$PROJECT_ID --limit=50"
Write-Host "============================================================`n" -ForegroundColor Cyan
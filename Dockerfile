# Use uma imagem Python oficial
FROM python:3.11-slim

# Define o diretório de trabalho
WORKDIR /app

# Instala dependências do sistema necessárias
RUN apt-get update && apt-get install -y \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Copia os arquivos de requisitos
COPY requirements.txt .

# Instala as dependências Python
RUN pip install --no-cache-dir -r requirements.txt

# Copia os scripts Python
COPY raw_notas_fiscais.py .
COPY app.py .

# Variáveis de ambiente (serão sobrescritas no Cloud Run)
ENV GCP_BLING_SECRET=""
ENV GCP_PROJECT_ID=""
ENV BLING_DATASET="bling_v3"
ENV PORT=8080

# Comando para executar o servidor Flask
CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 900 app:app

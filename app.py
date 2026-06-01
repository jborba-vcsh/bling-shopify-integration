import os
from flask import Flask, jsonify
import logging

# Importar o script principal
import raw_notas_fiscais

# Configurar logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

@app.route('/', methods=['GET', 'POST'])
def run_extraction():
    """Endpoint para executar a extração de notas fiscais"""
    try:
        logger.info("Iniciando extração via HTTP request")
        raw_notas_fiscais.main()
        return jsonify({
            "status": "success",
            "message": "Extração de notas fiscais concluída com sucesso"
        }), 200
    except Exception as e:
        logger.error(f"Erro durante a extração: {str(e)}")
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500

@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint"""
    return jsonify({"status": "healthy"}), 200

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8080))
    app.run(host='0.0.0.0', port=port)

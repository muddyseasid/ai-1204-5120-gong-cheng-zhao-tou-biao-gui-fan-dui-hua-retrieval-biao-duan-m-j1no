FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    TENDER_VAULT_HOST=0.0.0.0 \
    TENDER_VAULT_PORT=8000 \
    TENDER_VAULT_DB_PATH=/tmp/tender_rag_vault.db \
    TENDER_VAULT_POLICY_PATH=/app/configs/tender_rag_policy.json

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "tender_rag_vault.server", "--host", "0.0.0.0", "--port", "8000"]

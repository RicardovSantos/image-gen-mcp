FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080 STORAGE_DIR=/data/imagens
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .
RUN useradd -m -u 10001 mcp && mkdir -p /data/imagens && chown -R mcp /data
USER mcp

VOLUME ["/data/imagens"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/health')"
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT}"]

# Self-hosted PR-Agent backend (Dokploy, Docker, any container host).
# Build context: this directory.  docker build -t pr-agent-backend backend/
# Pin the Debian release so the apt nodejs version matches expectations.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
# Node is needed at runtime for the CodeSandbox cloud exec helper
# (node codesandbox_exec.mjs + @codesandbox/sdk; see sandboxes/).
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm && rm -rf /var/lib/apt/lists/*

COPY . .
WORKDIR /app/sandboxes
RUN npm ci --omit=dev && node --version && test -d node_modules/@codesandbox/sdk && chmod -R a+rX node_modules
WORKDIR /app
# Local-FS visual artifact fallback: pre-create the mount point owned by the
# runtime user so a fresh named volume inherits writable ownership on first use.
RUN useradd --system --uid 10001 app && chown -R app /app \
    && mkdir -p /data/visual-artifacts && chown -R app /data
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4)" || exit 1

CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]

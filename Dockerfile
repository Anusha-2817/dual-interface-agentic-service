# One image, two services: the app (FastAPI REST API + MCP endpoint at /mcp)
# is the default CMD; docker-compose.yml runs the agent from it with its own command.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=UTC

WORKDIR /srv

# Runtime dependencies come straight from pyproject.toml ([project].dependencies),
# so the image and the local venv cannot drift. Dev extras (pytest, httpx) are
# not installed. This layer is cached until pyproject.toml changes.
COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > requirements.txt \
 && pip install -r requirements.txt

# Unprivileged user; the code is owned by root and read-only to it.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

COPY app ./app
COPY agent ./agent

USER app:app
EXPOSE 8000

# /health is public (no API key) and returns 503 when the database is down.
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"]

# MCP runs stateless (app/mcp/server.py), so several workers are safe.
# --proxy-headers trusts X-Forwarded-* only from FORWARDED_ALLOW_IPS (the
# reverse proxy); uvicorn reads that variable itself.
ENV WEB_CONCURRENCY=2 \
    FORWARDED_ALLOW_IPS=127.0.0.1
CMD ["sh", "-c", "exec uvicorn app.api.main:app --host 0.0.0.0 --port 8000 --workers ${WEB_CONCURRENCY} --proxy-headers --no-server-header"]

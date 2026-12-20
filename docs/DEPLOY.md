# Deploying to a fresh Linux VM

This deploys the **db** (Postgres), **app** (REST API + MCP at `/mcp`) and
**agent** (`/agent/chat`) services behind **Caddy**, which terminates HTTPS
with a Let's Encrypt certificate.

```
Internet ──443/80──▶ caddy ──/agent/*──▶ agent:8001 ──MCP──▶ app:8000 ──▶ db:5432
                     (only published      everything else ──▶ app:8000
                      ports)              (internal compose network only)
```

The agent also needs `LLM_API_KEY` (and optionally `LLM_MODEL`) in `.env`.

Files involved:

| File | Purpose |
|---|---|
| `Dockerfile` | App image: `python:3.13-slim`, non-root user `app` (uid 10001), `HEALTHCHECK` on `/health` |
| `docker-compose.yml` | Base: `db` + `app`, **no host ports**, app waits for a healthy db |
| `docker-compose.override.yml` | Local dev only (auto-loaded by plain `docker compose`): binds db and app to `127.0.0.1` |
| `docker-compose.prod.yml` | Production overlay: adds `caddy` on 80/443, log rotation, `/mcp` Host allow-list |
| `deploy/Caddyfile` | Reverse proxy + automatic TLS for `$DOMAIN` |
| `.env.example` | Every variable, documented. Copy to `.env` on the VM; `.env` is git-ignored |

All secrets come from `.env` on the VM. None are in the repository, and
Compose refuses to start if a required one is missing.

The steps below assume Ubuntu 24.04 LTS (Debian 12 works the same way) with a
sudo user, at least 1 vCPU and 1 GB RAM, and a domain name you control.

---

## 1. DNS

Create an `A` record (and an `AAAA` record if the VM has IPv6) for the
hostname you will use, e.g. `api.example.com`, pointing at the VM's public IP.
Caddy cannot get a certificate until this resolves:

```bash
dig +short api.example.com     # must print the VM's IP
```

## 2. Install Docker Engine and the Compose plugin

Use Docker's official apt repository, not the distro's `docker.io` package:

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# Run docker without sudo (log out and back in afterwards).
sudo usermod -aG docker "$USER"
```

Check: `docker version` and `docker compose version` (v2 or later).

## 3. Firewall

Allow only SSH, HTTP (for the ACME challenge and the redirect) and HTTPS:

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 443/udp      # HTTP/3, optional
sudo ufw enable
sudo ufw status verbose
```

> **Docker and ufw.** Ports that Docker publishes bypass ufw rules. That is
> why the production files publish **only** Caddy's 80/443: `db` and `app`
> have no host ports at all and are reachable only on the internal compose
> network. Never deploy with `docker-compose.override.yml` loaded (step 5
> makes sure of that). If your cloud provider has its own firewall or
> security group, apply the same rules there too.

## 4. Clone the repository

```bash
sudo mkdir -p /opt/scheduler && sudo chown "$USER": /opt/scheduler
git clone <your-repo-url> /opt/scheduler
cd /opt/scheduler
```

## 5. Create `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Generate a fresh, URL-safe value for each secret (they are embedded in
connection URLs, so stick to `token_urlsafe` output):

```bash
for v in POSTGRES_PASSWORD APP_RW_PASSWORD APP_RO_PASSWORD API_KEY; do
  sed -i "s|^$v=.*|$v=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')|" .env
done
```

Then edit `.env` and set the production section:

```dotenv
DOMAIN=api.example.com
ACME_EMAIL=you@example.com
COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
```

`COMPOSE_FILE` makes every plain `docker compose ...` command on the VM use the
production files and skip `docker-compose.override.yml`. Without it, always
pass `-f docker-compose.yml -f docker-compose.prod.yml`.

The "Local development only" block in `.env` (`DATABASE_URL`,
`DATABASE_ADMIN_URL`, host ports) is not used in production. The app
container builds its own `DATABASE_URL` / `DATABASE_URL_RO` from the role
passwords and never receives the Postgres superuser password. You can delete
that block on the VM.

| Variable | Required | Notes |
|---|---|---|
| `POSTGRES_PASSWORD` | yes | Postgres superuser; only the db container uses it |
| `APP_RW_PASSWORD`, `APP_RO_PASSWORD` | yes | Roles created by `db/roles.sql` on first start |
| `API_KEY` | yes | `X-API-Key` for REST and `/mcp` |
| `DOMAIN` | yes (prod) | Public hostname; also the default `/mcp` Host allow-list |
| `ACME_EMAIL` | yes (prod) | Let's Encrypt contact |
| `POSTGRES_DB`, `POSTGRES_USER` | no | Default `scheduler` / `postgres` |
| `MCP_ALLOWED_HOSTS`, `MCP_ALLOWED_ORIGINS` | no | Override the `/mcp` DNS-rebinding allow-lists |
| `WEB_CONCURRENCY` | no | uvicorn workers, default 2 |
| `DB_POOL_*`, `DB_STATEMENT_TIMEOUT_MS`, `READONLY_QUERY_TIMEOUT_MS` | no | See `.env.example` |

> The role passwords are written into the database **only on the first start
> of an empty volume**. Changing them in `.env` later does not change them in
> Postgres. To rotate one, run `ALTER ROLE app_rw PASSWORD '...'` as the
> superuser (`docker compose exec db psql -U postgres -d scheduler`), then
> update `.env` and `docker compose up -d`.

## 6. Start the stack

```bash
docker compose up -d --build --wait
docker compose ps
```

On the first start the db container runs, in order, `db/roles.sql`,
`db/schema.sql` and `db/seed_demo.sql` (four demo users with fixed ids). The
app starts only once the db is healthy, and Caddy starts only once the app
is healthy. All three should show `healthy` or `running`:

```
SERVICE   STATUS             PORTS
app       Up (healthy)       8000/tcp
caddy     Up                 0.0.0.0:80->80/tcp, 0.0.0.0:443->443/tcp, 0.0.0.0:443->443/udp
db        Up (healthy)       5432/tcp
```

Watch Caddy obtain the certificate (it takes a few seconds):

```bash
docker compose logs -f caddy      # look for "certificate obtained successfully"
```

## 7. Smoke test from your own machine

```bash
curl -i https://api.example.com/health
# HTTP/2 200 ... {"status":"ok","database":"ok"}

curl -s https://api.example.com/appointments                       # 401 missing_api_key
curl -s -H "X-API-Key: $API_KEY" https://api.example.com/appointments

# MCP (Streamable HTTP, JSON responses):
curl -s https://api.example.com/mcp \
  -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Public endpoints:

- REST API: `https://api.example.com/` (docs at `/docs`)
- MCP: `https://api.example.com/mcp`

## 8. Run the evals against the public URL

The evals are HTTP clients; run them from any machine with the repo and the
dev dependencies (your laptop, or CI), not necessarily on the VM:

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
# Runtime + dev dependencies straight from pyproject.toml:
python -c "import tomllib; p=tomllib.load(open('pyproject.toml','rb'))['project']; print('\n'.join(p['dependencies'] + p['optional-dependencies']['dev']))" > requirements-eval.txt
pip install -r requirements-eval.txt

export EVAL_BASE_URL=https://api.example.com
export EVAL_API_KEY=<the API_KEY from the VM's .env>
python evals/run_all.py
```

PowerShell:

```powershell
$env:EVAL_BASE_URL = "https://api.example.com"
$env:EVAL_API_KEY = "<the API_KEY from the VM's .env>"
python evals/run_all.py
```

Expected tail:

```
PASS  evals/group_a/eval_auth.py
...
PASS  evals/group_a/eval_sql_injection.py
8/8 eval scripts passed
```

The evals need the demo users from `db/seed_demo.sql` (they stop with exit
code 2 if those are missing). They book in random slots in 2031-2040 and
cancel what they book, but cancelled rows and their audit_log entries stay in
the database, so run them against a demo deployment, not one holding real
data.

## Operations

```bash
docker compose ps                         # health
docker compose logs -f app                # app logs (rotated: 5 x 10 MB per service)
git pull && docker compose up -d --build --wait   # deploy a new version
docker compose restart app
```

**Schema changes.** The init scripts run only on an empty volume. There are no
migrations yet; a schema change on an existing deployment has to be applied
by hand with `psql`, or by recreating the volume (which deletes all data):
`docker compose down -v && docker compose up -d --build`.

**Backups.**

```bash
docker compose exec -T db pg_dump -U postgres -d scheduler -Fc > scheduler-$(date +%F).dump
# restore into an empty database:
docker compose exec -T db pg_restore -U postgres -d scheduler --clean < scheduler-YYYY-MM-DD.dump
```

**Volumes.** `pgdata` holds the database; `caddy_data` holds the TLS
certificates and ACME account. Keep both: re-requesting certificates on every
redeploy can hit Let's Encrypt rate limits.

## Local check of the production overlay

Without a public domain, the same production files can be exercised locally:
with `DOMAIN=localhost` Caddy issues a certificate from its own internal CA
instead of Let's Encrypt.

```bash
# in a copy of .env with DOMAIN=localhost and ACME_EMAIL set
docker compose -p schedprod -f docker-compose.yml -f docker-compose.prod.yml up -d --build --wait
docker cp schedprod-caddy-1:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
SSL_CERT_FILE=./caddy-root.crt EVAL_BASE_URL=https://localhost python evals/run_all.py
docker compose -p schedprod -f docker-compose.yml -f docker-compose.prod.yml down -v
```

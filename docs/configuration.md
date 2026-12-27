# Configuration Reference

All configuration is done through environment variables in the `.env` file.

## Core Settings

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `DOMAIN_BASE` | Yes | — | Base domain (e.g., `example.com`). Used to construct `cp.example.com`, `relay.example.com` |
| `ACME_EMAIL` | Yes | — | Email for Let's Encrypt certificate notifications |
| `JWT_SECRET` | Yes | — | Secret key for JWT signing. Generate with `openssl rand -hex 32` |

## Database

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `POSTGRES_USER` | No | `relaycp` | PostgreSQL username |
| `POSTGRES_PASSWORD` | Yes | — | PostgreSQL password |
| `POSTGRES_DB` | No | `relaycp` | PostgreSQL database name |
| `DATABASE_URL` | Auto | — | Full connection URL (auto-generated from above) |

## Object Storage (MinIO)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `MINIO_ROOT_USER` | No | `relay` | MinIO root username |
| `MINIO_ROOT_PASSWORD` | Yes | — | MinIO root password |

## Bootstrap Admin

These create the first admin user when the database is empty.

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `BOOTSTRAP_ADMIN_EMAIL` | Yes | — | Email for initial admin account |
| `BOOTSTRAP_ADMIN_PASSWORD` | Yes | — | Password for initial admin (min 8 chars) |

## Server Identity

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SERVER_NAME` | No | `EVC Team Relay` | Display name shown in plugin |
| `SERVER_ID` | No | (auto) | Unique identifier, defaults to relay key ID |
| `RELAY_PUBLIC_URL` | No | `wss://${DOMAIN_BASE}` | Public WebSocket origin for relay server (client-facing). Only the scheme+host are read — `issue_relay_token` builds the per-doc path itself (`/d/{doc_id}/ws`, matching relay-server's non-deprecated route); any path here (e.g. a leftover `/doc/ws`) is silently ignored. Keep it bare. |
| `CONTROL_PLANE_PUBLIC_URL` | **Yes** (any non-localhost deploy) | `http://localhost:8000` | Externally-reachable base URL of the control-plane API, e.g. `https://cp.${DOMAIN_BASE}`. uvicorn runs without `--proxy-headers`, so `Request.base_url` would report the internal container address; this value is what `POST /shares/{id}/file-token` returns as `base_url`. If left at the default on a public deployment, file attachments are not transferred while WebSocket sync still looks healthy. Startup logs a one-time `WARNING` naming this variable when it is the default and `RELAY_PUBLIC_URL` is not a localhost address. Never fails startup: a localhost value is legitimate for single-machine installs. |
| `RELAY_PRIVATE_KEY` | **Yes** | — | Base64-encoded Ed25519 private key used to sign relay tokens. Startup **fails closed** without it (`RELAY_PRIVATE_KEY is required but not set`) — no key is generated for you. Create it once with `openssl genpkey -algorithm ed25519 -out relay_private.pem && openssl base64 -A -in relay_private.pem`, then back it up: replacing it invalidates every token already issued and requires updating `[[auth]] public_key` in `relay.toml`. |
| `RELAY_KEY_ID` | No | `relay_cp_dev` | COSE `kid` embedded in issued tokens; must match a `[[auth]] key_id` in `relay.toml` |
| `RELAY_AUDIENCE` | No | derived from `RELAY_PUBLIC_URL`'s host as `https://{host}` | `aud` claim on issued tokens — must equal `relay.toml`'s `[server].url` exactly. Set explicitly only if your `[server].url` uses a different host than `RELAY_PUBLIC_URL`. |
| `RELAY_TOKEN_ISSUER` | No | `relay-server` | `iss` claim on issued tokens. Must be one of the issuers your relay-server image accepts — leave at the default unless you know it accepts a different value. |

## Logging

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `LOG_LEVEL` | No | `INFO` | Log level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LOG_FORMAT` | No | `json` | Log format: `json` or `text` |

## Email (Notifications)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `EMAIL_ENABLED` | No | `false` | Enable email sending |
| `SMTP_HOST` | If email | — | SMTP server hostname |
| `SMTP_PORT` | No | `587` | SMTP port (587 for TLS, 465 for SSL) |
| `SMTP_USER` | If email | — | SMTP username |
| `SMTP_PASSWORD` | If email | — | SMTP password |
| `SMTP_USE_TLS` | No | `true` | Use STARTTLS |
| `EMAIL_FROM` | If email | — | From address for emails |
| `EMAIL_LOCALE` | No | `en` | Language of system emails: `en` or `ru`. Templates missing in a locale fall back to English |
| `EMAIL_REPLY_TO` | No | — | Reply-to address |

## Web Publishing

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `WEB_PUBLISH_DOMAIN` | No | (disabled) | Domain for web publishing (e.g., `docs.example.com`) |

## Monitoring

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GRAFANA_ADMIN_USER` | No | `admin` | Grafana admin username |
| `GRAFANA_ADMIN_PASSWORD` | No | `admin` | Grafana admin password |

## Backup

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `BACKUP_RETENTION` | No | `7` | Days to keep local backups |
| `BACKUP_HOUR` | No | `2` | Hour (UTC) to run daily backup |
| `BACKUP_RUN_ON_STARTUP` | No | `true` | Run backup when container starts |
| `BACKUP_S3_ENABLED` | No | `false` | Upload backups to S3 |
| `BACKUP_S3_BUCKET` | If S3 | — | S3 bucket name for backups |

## Background Workers

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `WEBHOOK_WORKER_INTERVAL` | No | `30` | Webhook worker poll interval (seconds) |
| `WEBHOOK_WORKER_BATCH_SIZE` | No | `50` | Max webhooks per cycle |
| `EMAIL_WORKER_INTERVAL` | No | `60` | Email worker poll interval (seconds) |
| `EMAIL_WORKER_BATCH_SIZE` | No | `100` | Max emails per cycle |

## Authentication

### OAuth/OIDC

Configure in Admin Panel → Settings → OAuth, or via API:

```bash
curl -X POST https://cp.example.com/v1/admin/settings/oauth \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "enabled": true,
    "provider": "generic",
    "client_id": "your-client-id",
    "client_secret": "your-client-secret",
    "authorize_url": "https://auth.example.com/authorize",
    "token_url": "https://auth.example.com/token",
    "userinfo_url": "https://auth.example.com/userinfo"
  }'
```

OIDC organization and email linking:

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `OIDC_ALLOWED_OWNER` | No | empty | Comma-separated, case-sensitive organization names (Casdoor `owner` claim). When set, the OIDC callback requires an allowed owner before looking up or linking an account. Applies to account, admin and device OAuth sign-in, and to explicit account linking. Confirm that client and admin OAuth accounts belong to allowed organizations before enabling it. Control Plane admin password sign-in uses its existing password and 2FA checks. |
| `OAUTH_LINK_EXISTING_BY_EMAIL` | No | `false` | When an OAuth identity has no link yet but its email matches an existing local account, link it to that account. Off by default: such a login is refused with `409` and audited as `oauth_account_link_denied` (reason `email_linking_disabled`); already linked identities and brand-new users are unaffected. When on, linking additionally requires `email_verified=true` in the validated `id_token`. Enable it only if your identity provider does not let users mark their own email as verified. |

### Rate Limiting

Built-in rate limits (not configurable via env):

| Endpoint | Limit |
|----------|-------|
| Login | 10/minute |
| Share creation | 20/minute |
| Member operations | 30/minute |
| Token issuance | 30/minute |

## Example Configuration

### Minimal `.env`

```bash
DOMAIN_BASE=relay.example.com
ACME_EMAIL=admin@example.com
JWT_SECRET=<set-me>
POSTGRES_PASSWORD=<set-me>
MINIO_ROOT_PASSWORD=<set-me>
BOOTSTRAP_ADMIN_EMAIL=admin@example.com
BOOTSTRAP_ADMIN_PASSWORD=<set-me>
```

### Production `.env`

```bash
# Domain
DOMAIN_BASE=example.com
ACME_EMAIL=ops@example.com

# Security
JWT_SECRET=<set-me>
POSTGRES_PASSWORD=<set-me>
MINIO_ROOT_PASSWORD=<set-me>

# Admin
BOOTSTRAP_ADMIN_EMAIL=admin@example.com
BOOTSTRAP_ADMIN_PASSWORD=<set-me>

# Branding
SERVER_NAME=Acme Corp Relay

# Logging
LOG_LEVEL=INFO
LOG_FORMAT=json

# Email
EMAIL_ENABLED=true
SMTP_HOST=smtp.sendgrid.net
SMTP_PORT=587
SMTP_USER=apikey
SMTP_PASSWORD=<set-me>
EMAIL_FROM=relay@example.com

# Web Publishing
WEB_PUBLISH_DOMAIN=docs.example.com

# Monitoring
GRAFANA_ADMIN_PASSWORD=<set-me>

# Backups
BACKUP_RETENTION=30
BACKUP_S3_ENABLED=true
BACKUP_S3_BUCKET=relay-backups
```

## Relay Server Configuration

The relay server uses `relay/relay.toml` for configuration:

```toml
[store]
# S3-compatible storage (MinIO)
type = "s3"
bucket = "relay"
endpoint = "http://minio:9000"
region = "us-east-1"
access_key = "your-minio-user"
secret_key = "your-minio-password"

[[auth]]
# Ed25519 public key matching RELAY_PRIVATE_KEY (see Installation > Relay keypair)
key_id = "relay_cp_dev"
public_key = "BASE64_PUBLIC_KEY"
```

## Reverse Proxy (Caddy)

The `Caddyfile` in the `infra/` directory configures Caddy as a reverse proxy with automatic HTTPS. It also handles **WebSocket token proxying** for the relay server.

### WebSocket Token Proxy

Relay server (`{$DOMAIN_BASE}` on the default single-domain install, or your own
`{$RELAY_DOMAIN}` if you put it on a subdomain — see
[reverse-proxy.md](reverse-proxy.md)) authenticates WebSocket connections using CWT
(CBOR Web Token) tokens. For plain HTTP endpoints, since the
browser WebSocket API (`new WebSocket(url)`) does not support custom headers, Caddy extracts
the `?token=` query parameter and rewrites it as an `Authorization: Bearer` header. The
WebSocket-upgrade paths are explicitly excluded from that rewrite: relay-server's own
WS-upgrade handlers only ever read the token from the query string, never from a header
(see [#137](https://github.com/entire-vc/evc-team-relay/pull/137)), so rewriting it there
strips the one thing the handler checks and replaces it with the one thing it never reads:

```caddy
{$DOMAIN_BASE} {
  @token_in_query {
    query token=*
    not path /doc/ws/* /d/*/ws/*
  }
  handle @token_in_query {
    route {
      request_header Authorization "Bearer {query.token}"
      uri query -token
      reverse_proxy relay-server:8080
    }
  }
  handle {
    reverse_proxy relay-server:8080
  }
}
```

**How it works:**

1. The Obsidian plugin connects to `wss://yourdomain.com/doc/ws/{docId}?token=<CWT>`
2. The path matches `/doc/ws/*`, so the `@token_in_query` matcher above excludes it — Caddy proxies the request through unchanged, query string intact
3. relay-server's own verifier reads `?token=` directly and validates the CWT

For non-WS HTTP endpoints, both methods are supported:
- **`?token=` query parameter** — rewritten to a header by Caddy, for browser-based clients that can't set one
- **`Authorization: Bearer` header** — set directly by server-side clients and scripts

### CWT Token Format

Relay tokens use CWT (CBOR Web Token) format with Ed25519 signatures instead of JWT. The token structure:

- **Outer wrapper**: CBOR Tag 61 (CWT)
- **Inner wrapper**: CBOR Tag 18 (COSE_Sign1)
- **Claims**: `iss` (issuer), `iat` (issued at), `scope` (e.g., `doc:{id}:rw`)
- **Signature**: Ed25519

The control plane generates CWT tokens via `POST /tokens/relay`. The relay server verifies them using the Ed25519 public key configured in `relay.toml`.

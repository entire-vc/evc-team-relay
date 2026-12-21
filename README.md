# EVC Team Relay

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

**Self-hosted real-time collaboration and web publishing for Obsidian.**

> Edit together. Publish to the web. Keep your data on your server.

---

## The Problem

Obsidian is great for personal notes. But when your team needs to collaborate:
- **Obsidian Sync** has no real-time collab and costs $8/user/month
- **Notion/Confluence** means leaving Obsidian and losing your workflow
- **Git-based sync** means merge conflicts on every concurrent edit
- **Obsidian Publish** is $8/month with limited customization and no access control

You want your team in Obsidian, editing together, publishing docs — without giving up data control.

## The Solution

**EVC Team Relay** is self-hosted infrastructure that adds real-time collaboration and web publishing to Obsidian. CRDT-based, local-first, fully under your control.

---

## Features

### Real-time Collaboration
- **Live editing** — CRDT-based sync via y-sweet (Yjs), no merge conflicts
- **Offline-first** — edit without connection, sync seamlessly when back online
- **Folder sharing** — share entire folders with viewer/editor permissions

### Web Publishing
- **Publish notes to the web** — internal wiki, client portal, or public docs
- **Access control** — public, protected (link + token), or private (authenticated)
- **Custom domains** — `docs.yourdomain.com`
- **Live preview** — see your published site at [docs.entire.vc/team-relay/Demo](https://docs.entire.vc/team-relay/Demo) (example)

### Enterprise Ready
- **Authentication** — OAuth/OIDC, email/password, 2FA
- **Audit logs** — who did what and when
- **Webhooks** — integrate with your automation
- **Monitoring** — Prometheus metrics + Grafana dashboards
- **Docker Compose** — one command to deploy

---

## Quick Start

Full walkthrough — DNS, production hardening, systemd, troubleshooting — lives in the
**[Installation Guide](docs/installation.md)**. The short version:

> **arm64 hosts** (Apple Silicon, Graviton, Ampere, Raspberry Pi): `control-plane`,
> `web-publish`, and `relay-server` all publish native `linux/arm64` images — nothing to
> export, nothing to pin. See
> [Installation → Architecture](docs/installation.md#architecture) for details.

```bash
git clone https://github.com/entire-vc/evc-team-relay.git
cd evc-team-relay/infra
cp env.example .env
# Edit .env — at minimum DOMAIN_BASE, ACME_EMAIL, and RELAY_PRIVATE_KEY
# (generate with: openssl genpkey -algorithm ed25519 -out relay_private.pem
#  && openssl base64 -A -in relay_private.pem)

cp relay/relay.toml.example relay/relay.toml
# Edit relay.toml: MinIO credentials from .env, and the [[auth]] public_key
# derived from the same key (see docs/installation.md step 3)

# Pull the published images instead of building from source — faster, and
# byte-identical to what the release workflow shipped. Building from source
# works too: every dependency is public. Point releases only; run from
# evc-team-relay/ (one level up from infra/).
bash ../scripts/pull-published-images.sh

docker compose up -d
```

**Services** (once DNS points your bare `DOMAIN_BASE`, `cp.DOMAIN_BASE`, and `docs.DOMAIN_BASE` at your server and Caddy has issued certs):
- Relay Server: `wss://yourdomain.com` (your `DOMAIN_BASE` itself — no `relay.` subdomain)
- Control Plane API: `https://cp.yourdomain.com`
- Web Publish: `https://docs.yourdomain.com`

Monitoring (Prometheus + Grafana) is on the internal Docker network only by default — see
[Configuration → Monitoring](docs/configuration.md#monitoring) to reach it.

Then install the [Team Relay Sync plugin](https://community.obsidian.md/plugins/team-relay-sync) from Obsidian community plugins and connect.

---

## Comparison

| | Obsidian Sync | Notion | Confluence | Git sync | **Team Relay** |
|---|---|---|---|---|---|
| Real-time collab | ✗ | ✅ | ✅ | ✗ | ✅ |
| Works in Obsidian | ✅ | ✗ | ✗ | ✅ | ✅ |
| Web publish | via Publish ($8/mo) | ✅ | ✅ | manual | ✅ |
| Self-hosted | ✗ | ✗ | ✅ ($$) | ✅ | ✅ |
| Offline-first | ✅ | ✗ | ✗ | ✅ | ✅ |
| Data sovereignty | ✗ | ✗ | partial | ✅ | ✅ |
| Pricing | $8/user/mo | $8/user/mo | $6/user/mo | free | **free (self-hosted)** |

---

## Don't Want to Self-Host?

→ [**Hosted Team Relay**](https://entire.vc) — zero ops, all features, flat pricing.

---

## Want Solo Sync Without a Server?

→ [**EVC Local Sync**](https://github.com/entire-vc/evc-local-sync-plugin) — bidirectional vault ↔ local folder sync, no server needed.

---

## Documentation

Technical documentation is available in [`docs/`](./docs/):
- [Installation](./docs/installation.md)
- [Configuration](./docs/configuration.md) — includes [Web Publishing](./docs/configuration.md#web-publishing) and [Monitoring](./docs/configuration.md#monitoring)
- [Reverse Proxy](./docs/reverse-proxy.md) — running behind an external TLS-terminating proxy or CDN
- [API Reference](./docs/api.md)
- [AI Agent Integration](./docs/ai-agent-integration.md) — MCP setup and authentication
- [Agent Keys](./docs/agent-keys.md) — create and configure a key in Team Relay Sync

---

## MCP

The [Team Relay MCP server](https://github.com/entire-vc/evc-team-relay-mcp) connects MCP-compatible clients to shared Team Relay notes. Run it from [PyPI](https://pypi.org/project/evc-team-relay-mcp/) with [uv](https://docs.astral.sh/uv/):

```bash
uvx evc-team-relay-mcp
```

Configure your Team Relay control plane URL and authenticate with an Agent Key created in **Team Relay Sync → Settings → Agent Keys**, or with email/password credentials. See [AI Agent Integration](docs/ai-agent-integration.md) for client configuration and [Agent Keys](docs/agent-keys.md) for key setup.

## Integrations

### Team Relay Sync (Obsidian)

[Team Relay Sync](https://community.obsidian.md/plugins/team-relay-sync) brings real-time CRDT collaboration, shared folders, agent keys, and web publishing inside Obsidian.

Install from **Settings → Community Plugins → Browse → Team Relay Sync**, or [open the plugin listing in Obsidian](obsidian://show-plugin?id=team-relay-sync). Manual and BRAT installation instructions are in the [repository](https://github.com/entire-vc/evc-team-relay-obsidian).

### BB plugin (`bb-plugin-team-relay`)

The [BB plugin](https://github.com/entire-vc/bb-plugin-team-relay) lets you browse, search, attach, and edit shared Team Relay Markdown vaults alongside BB threads, with native agent tools and the `bb relay` CLI. Requires **BB 0.50.1+**.

Install with a `bb` CLI connected to your BB server:

```bash
bb plugin install git:https://github.com/entire-vc/bb-plugin-team-relay.git@v0.1.0
```

Then open **Team Relay** in the BB sidebar and choose **Connect with browser**, or run `bb relay login`.

### OpenClaw skill (`evc-team-relay-openclaw-skill`)

The [OpenClaw skill](https://clawhub.ai/venturecrew/evc-team-relay) integrates OpenClaw agents with Team Relay through bash scripts and the REST API. See the [repository](https://github.com/entire-vc/evc-team-relay-openclaw-skill) for configuration and usage.

```bash
openclaw skills install @venturecrew/evc-team-relay
```

If your client supports MCP, use the [MCP server](#mcp) instead.

---


## Community

- 🌐 [entire.vc](https://entire.vc)
- 💬 [Discussions](https://github.com/entire-vc/.github/discussions)
- 📧 <support@entire.vc>
- 🛟 [Where to get help and what to expect](https://github.com/entire-vc/evc-team-relay/blob/main/SUPPORT.md)
- Weekly vetted AI tools & MCP digest → https://spark.entire.vc/drops

## License

Apache 2.0 — Copyright (c) 2026 Entire VC

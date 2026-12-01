# Stovo Public Connectors

[![CI](https://github.com/stovo-team/stovo-public-connectors/actions/workflows/ci.yml/badge.svg)](https://github.com/stovo-team/stovo-public-connectors/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Official collection of production-grade data source connector implementations for **Stovo Insight** built with the [Stovo Connector SDK](https://github.com/stovo-team/stovo-connector-sdk).

Stovo deployment loads connector implementations into the existing Insight API process and uses the versioned HTTP/JSON contract over its private Docker network. The SDK also supports a standalone host process or container for independent installations.

---

## Included Connectors

| Connector | Kind | Status | Description |
| :--- | :--- | :--- | :--- |
| **Gmail** | `gmail` | Production-ready | Mailbox message ingestion, history sync, search citations, draft creation & policy-gated sending. |
| **Google Calendar** | `calendar` | In development | Calendar availability and meeting scheduling. |
| **WhatsApp Business** | `whatsapp` | In development | WhatsApp Business messaging and inquiry ingestion. |

---

## Gmail Connector (`connectors/gmail`)

Implements **Issue #151 (Connector: Gmail ingestion and draft replies)**.

### Features & Security Invariants

1. **Least-Privilege OAuth 2.0**:
   - `https://www.googleapis.com/auth/gmail.readonly` - Mailbox reading, snapshots, and history tracking.
   - `https://www.googleapis.com/auth/gmail.compose` - Creating drafts and reply drafts.
   - `https://www.googleapis.com/auth/gmail.send` - Sending emails (strictly gated).
   - Automatic token refresh and graceful handling of expired/revoked credentials.

2. **Incremental History Sync & Checkpoint Recovery**:
   - Streams updates (`create`, `update`, `delete`) using Gmail's `startHistoryId` tracking.
   - If a `historyId` expires or becomes too old (Gmail 404), the connector raises `GmailHistoryExpiredError` to trigger an automatic full resynchronization.

3. **MIME & Size Bounds**:
   - Email text bodies are bounded to **200KB** (`[TRUNCATED: Exceeded 200KB limit]`) to protect ingestion and vector indexing pipelines.
   - Attachments larger than 25MB are clamped and metadata is safely sanitized.

4. **Secret Redaction**:
   - Access tokens, refresh tokens, client secrets, and bearer headers are automatically redacted (`[REDACTED]`) from all logs and error messages.

5. **Policy-Gated Sending & Idempotency**:
   - Sending an email directly requires **explicit policy authorization** (`allow_send_policy=True`). Without it, requests are rejected with `GmailPolicyDeniedError`.
   - Every send operation requires an `idempotency_key` to guarantee duplicate requests are never transmitted twice.

---

## Running with the Multi-Connector Host

### Option A: Local CLI

Scan the `./connectors` directory and host all discovered connectors on a single HTTP port:

```bash
# Start host runner (discovers gmail automatically)
stovo-connector host --dir ./connectors --port 8080 --token my-secret
```

### Runtime plugins

The host can add or replace connector implementations without restarting its process. Keep plugin implementations in `connectors/runtime/<kind>/connector.py` (with sibling modules as needed). The Stovo deployment loads this host inside the API process; its sync timer checks out repository revisions and requests a reload at:

```bash
curl -X POST http://127.0.0.1:8000/internal/connector-host/connectors/reload \
  -H "Authorization: Bearer $INTELLIGENCE_CONNECTOR_SERVICE_TOKEN"
```

The host validates and discovers the full plugin directory before swapping the live registry. Built-in connector kinds cannot be replaced by runtime plugins. `/connectors` reports the live kinds; protocol calls use the root paths with `X-Connector-Kind`. The internal route is not exposed by the Stovo Caddy configuration.

Every user-scoped connector must implement `principal_for(tenant_id, connection_id)` and return the owning Stovo principal. The host includes it in `/scopes`; Stovo uses it to bind ingestion work to the source owner. This is connector contract metadata, separate from any external account credentials. Plugin imports must use dependencies already present in the Stovo API image.

In the Stovo deployment, a host timer checks this repository every five minutes, switches to a complete repository revision, and calls the protected reload route. Connector additions and updates are discovered by the running Stovo scheduler and worker without restarting Stovo Insight.

Or run over a zero-overhead local Unix Domain Socket (no open TCP ports):

```bash
stovo-connector host --dir ./connectors --uds /var/run/stovo/connectors.sock --token my-secret
```

Each connector is mounted under `/connectors/{kind}/*`:
- `GET  /connectors/gmail/scopes`
- `GET  /connectors/gmail/backfill/begin`
- `GET  /connectors/gmail/events`
- `POST /connectors/gmail/authorization:check`
- `POST /connectors/gmail/citations:resolve`

The authenticated host also exposes Gmail connection management for an Insight server: `POST /connectors/gmail/connections` registers a mailbox from the server-side Google OAuth callback, `GET /connectors/gmail/connections?tenant_id=...` returns mailbox metadata only, and `DELETE /connectors/gmail/connections/{tenant_id}/{connection_id}` removes it. The host persists its managed Gmail credential file at `CONNECTOR_STATE_FILE` (default `/data/gmail-connections.json`) with mode `0600`; mount `/data` on a private persistent volume and set `CONNECTOR_AUTH_TOKEN`. The management API is not safe to expose publicly.

### Option B: Docker Compose

```yaml
services:
  stovo-connectors:
    image: ghcr.io/stovo-team/stovo-public-connectors:latest
    ports:
      - "8080:8080"
    environment:
      - CONNECTOR_AUTH_TOKEN=my-secret
      - CONNECTOR_STATE_FILE=/data/gmail-connections.json
    volumes:
      - connector-state:/data
    restart: unless-stopped

volumes:
  connector-state:
```

---

## Connecting to Stovo Insight

In your Stovo Insight configuration (`intelligence.toml` or workspace source binding):

```toml
[[sources]]
kind = "remote"
name = "corporate-gmail"
base_url = "http://connectors-host:8080/connectors/gmail"
auth_token = "my-secret"
```

---

## Development & Testing

Run the automated test suite with `uv` or `pytest`:

```bash
uv run --all-extras pytest
```

All 25 tests run completely offline with mocked transports and zero external network calls.

---

## License

[Apache-2.0](LICENSE) © 2026 Stovo Team

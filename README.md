# Stovo Public Connectors

[![CI](https://github.com/stovo-team/stovo-public-connectors/actions/workflows/ci.yml/badge.svg)](https://github.com/stovo-team/stovo-public-connectors/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

Official collection of production-grade, out-of-process data source connectors for **Stovo Insight** built with the [Stovo Connector SDK](https://github.com/stovo-team/stovo-connector-sdk).

All connectors run inside a **single lightweight process or container (~50MB RAM)** and communicate with Stovo Insight over standard HTTP/JSON or local Unix Domain Sockets (UDS).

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

"""Comprehensive contract and integration tests for Gmail Connector."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import pytest
import httpx

from connectors.gmail import (
    GmailAttachment,
    GmailAuthRevokedError,
    GmailClient,
    GmailConnectionConfig,
    GmailConnector,
    GmailDraftRequest,
    GmailHistoryExpiredError,
    GmailMessage,
    GmailOAuthScope,
    GmailPolicyDeniedError,
    GmailQuotaExceededError,
    GmailScopeMissingError,
    GmailSendRequest,
    redact_secrets,
)
from stovo_connector_sdk import (
    AuthorizationOperation,
    SourceEventKind,
    TextLocator,
)


def make_test_config(
    tenant_id: str = "tenant-test",
    connection_id: str = "conn-gmail-1",
    scopes: list[str] | None = None,
    allow_send: bool = False,
    expired_token: bool = False,
) -> GmailConnectionConfig:
    now = datetime.now(timezone.utc)
    expiry = now - timedelta(hours=1) if expired_token else now + timedelta(hours=1)
    if scopes is None:
        scopes = [
            GmailOAuthScope.READONLY.value,
            GmailOAuthScope.COMPOSE.value,
            GmailOAuthScope.SEND.value,
        ]
    return GmailConnectionConfig(
        tenant_id=tenant_id,
        principal_id="owner-principal",
        connection_id=connection_id,
        email_address="agent@example.com",
        client_id="test_client_id_123",
        client_secret="test_client_secret_xyz",
        access_token="initial_access_token_abc",
        refresh_token="valid_refresh_token_789",
        token_expiry=expiry,
        granted_scopes=scopes,
        allow_send_policy=allow_send,
    )


def test_secret_redaction():
    """Verify that credentials and tokens are redacted from log messages."""
    raw = 'Bearer ya29.a0AfH6SM... and {"client_secret": "my-secret-123", "refresh_token": "rf_999"}'
    redacted = redact_secrets(raw)
    assert "ya29" not in redacted
    assert "my-secret-123" not in redacted
    assert "rf_999" not in redacted
    assert "[REDACTED]" in redacted


@pytest.mark.asyncio
async def test_oauth_token_refresh_success():
    """Verify automatic access token refresh when token has expired."""
    config = make_test_config(expired_token=True)

    def mock_transport(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com/token" in str(request.url):
            return httpx.Response(
                200,
                json={"access_token": "refreshed_access_token_456", "expires_in": 3600},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))
    gmail_client = GmailClient(config, http_client=client)

    token = await gmail_client.ensure_valid_token()
    assert token == "refreshed_access_token_456"
    assert config.access_token == "refreshed_access_token_456"
    assert config.token_expiry > datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_oauth_token_revoked():
    """Verify that revoked refresh token raises GmailAuthRevokedError."""
    config = make_test_config(expired_token=True)

    def mock_transport(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com/token" in str(request.url):
            return httpx.Response(
                400,
                json={"error": "invalid_grant", "error_description": "Token has been revoked"},
            )
        return httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))
    gmail_client = GmailClient(config, http_client=client)

    with pytest.raises(GmailAuthRevokedError):
        await gmail_client.ensure_valid_token()


@pytest.mark.asyncio
async def test_google_403_quota_error_enters_connection_cooldown():
    config = make_test_config()
    calls = 0

    def mock_transport(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            403,
            json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}},
        )

    gmail_client = GmailClient(
        config,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_transport)),
    )
    with pytest.raises(GmailQuotaExceededError) as first_error:
        await gmail_client._request("GET", "messages")
    assert first_error.value.retry_after_seconds == 60
    with pytest.raises(GmailQuotaExceededError):
        await gmail_client._request("GET", "messages")
    assert calls == 1


@pytest.mark.asyncio
async def test_scope_least_privilege_enforcement():
    """Verify operations fail when required OAuth scope is absent."""
    # Only compose granted (no readonly, no send)
    config = make_test_config(scopes=[GmailOAuthScope.COMPOSE.value], allow_send=True)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    gmail_client = GmailClient(config, http_client=client)

    # Listing messages requires readonly
    with pytest.raises(GmailScopeMissingError):
        await gmail_client.list_messages_page()

    # Sending requires send scope
    with pytest.raises(GmailScopeMissingError):
        await gmail_client.send_message(
            GmailSendRequest(
                to=["test@example.com"],
                subject="Test",
                body_text="Hello",
                idempotency_key="key_1",
            )
        )


@pytest.mark.asyncio
async def test_send_policy_gate_and_idempotency():
    """Verify sending requires explicit policy, and duplicate sends are suppressed."""
    # allow_send_policy is False by default
    config = make_test_config(allow_send=False)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"id": "msg_sent_1"})))
    gmail_client = GmailClient(config, http_client=client)

    req = GmailSendRequest(
        to=["client@example.com"],
        subject="Booking Confirmation",
        body_text="Your appointment is confirmed.",
        idempotency_key="idempotent_tx_100",
    )

    # 1. Blocked without explicit policy
    with pytest.raises(GmailPolicyDeniedError):
        await gmail_client.send_message(req)

    # 2. Allowed when policy is explicitly authorized
    config.allow_send_policy = True
    res1 = await gmail_client.send_message(req)
    assert res1.get("id") == "msg_sent_1"

    # 3. Duplicate send with same idempotency key is suppressed
    res2 = await gmail_client.send_message(req)
    assert res2.get("status") == "duplicate_suppressed"


@pytest.mark.asyncio
async def test_mime_and_text_bounding():
    """Verify that huge emails are bounded to 200KB and malformed attachments handled."""
    config = make_test_config()
    huge_text = "A" * 250_000

    import base64
    b64_huge = base64.urlsafe_b64encode(huge_text.encode("utf-8")).decode("ascii")

    msg_payload = {
        "id": "18c9918a",
        "threadId": "th_1",
        "historyId": "5000",
        "internalDate": "1700000000000",
        "payload": {
            "headers": [
                {"name": "Subject", "value": "Big File"},
                {"name": "From", "value": "boss@corp.com"},
                {"name": "To", "value": "agent@example.com"},
            ],
            "parts": [
                {
                    "mimeType": "text/plain",
                    "body": {"data": b64_huge},
                },
                {
                    "mimeType": "application/pdf",
                    "filename": "large_report.pdf",
                    "body": {"size": 40 * 1024 * 1024, "attachmentId": "att_big"},
                },
            ],
        },
    }

    def mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=msg_payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))
    gmail_client = GmailClient(config, http_client=client)

    msg = await gmail_client.get_message("18c9918a")
    assert msg.subject == "Big File"
    assert "[TRUNCATED: Exceeded 200KB limit]" in msg.body_text
    assert len(msg.body_text) <= 201_000
    assert len(msg.attachments) == 1
    # Attachment bounded to MAX_ATTACHMENT_SIZE (25MB)
    assert msg.attachments[0].size_bytes == 25 * 1024 * 1024


@pytest.mark.asyncio
async def test_gmail_connector_backfill_and_pagination():
    """Verify GmailConnector begin_backfill and continue_backfill lifecycle."""
    config = make_test_config()

    def mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/profile"):
            return httpx.Response(200, json={"historyId": "1000"})
        if "messages/msg_1" in url:
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "threadId": "th_1",
                    "historyId": "1001",
                    "snippet": "Hello agent",
                    "internalDate": "1700000000000",
                    "payload": {
                        "headers": [
                            {"name": "Subject", "value": "Hello"},
                            {"name": "From", "value": "sender@test.com"},
                            {"name": "To", "value": "agent@example.com"},
                        ]
                    },
                },
            )
        elif "messages" in url and "pageToken" not in url:
            return httpx.Response(
                200,
                json={"messages": [{"id": "msg_1"}], "nextPageToken": "token_page_2"},
            )
        elif "messages" in url and "pageToken=token_page_2" in url:
            return httpx.Response(
                200,
                json={"messages": [{"id": "msg_1"}], "nextPageToken": None},
            )
        return httpx.Response(404)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))
    client = GmailClient(config, http_client=http_client)
    connector = GmailConnector(connections=[config], clients={(config.tenant_id, config.connection_id): client})

    # 1. Begin backfill
    bf1 = await connector.begin_backfill(config.tenant_id, config.connection_id, page_size=10)
    assert len(bf1.snapshots) == 1
    assert bf1.snapshots[0].resource_id == "msg_msg_1"
    assert bf1.snapshots[0].metadata["subject"] == "Hello"
    assert bf1.cursor is not None
    assert bf1.scope_reset is True

    # 2. Continue backfill
    bf2 = await connector.continue_backfill(
        cursor=bf1.cursor,
        backfill_id=bf1.backfill_id,
        tenant_id=config.tenant_id,
        connection_id=config.connection_id,
    )
    assert len(bf2.snapshots) == 1
    assert bf2.cursor is None
    assert bf2.fence_cursor == bf1.fence_cursor


@pytest.mark.asyncio
async def test_gmail_connector_history_events_and_expired_recovery():
    """Verify incremental event stream and handling of expired startHistoryId."""
    config = make_test_config()

    def mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "startHistoryId=999999" in url:
            # Simulated expired historyId
            return httpx.Response(404, json={"error": {"message": "History id is too old"}})
        if "history" in url:
            return httpx.Response(
                200,
                json={
                    "historyId": "1050",
                    "history": [
                        {
                            "id": "1045",
                            "messagesAdded": [{"message": {"id": "msg_new_1", "threadId": "th_2"}}],
                        },
                        {
                            "id": "1046",
                            "messagesDeleted": [{"message": {"id": "msg_del_1", "threadId": "th_3"}}],
                        },
                    ],
                },
            )
        return httpx.Response(404)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_transport))
    client = GmailClient(config, http_client=http_client)
    connector = GmailConnector(connections=[config], clients={(config.tenant_id, config.connection_id): client})

    from connectors.gmail.connector import _encode_cursor, _decode_cursor

    # Normal events replay
    events_resp = await connector.list_events(
        cursor=_encode_cursor({"history": "1040", "sequence": 0}),
        tenant_id=config.tenant_id,
        connection_id=config.connection_id,
    )
    assert len(events_resp.events) == 2
    assert events_resp.events[0].kind == SourceEventKind.CREATE
    assert events_resp.events[1].kind == SourceEventKind.DELETE
    assert _decode_cursor(events_resp.cursor)["history"] == "1050"

    # Expired history raises GmailHistoryExpiredError to trigger recovery
    with pytest.raises(GmailHistoryExpiredError):
        await connector.list_events(
            cursor=_encode_cursor({"history": "999999", "sequence": 0}),
            tenant_id=config.tenant_id,
            connection_id=config.connection_id,
        )


@pytest.mark.asyncio
async def test_gmail_history_cursor_preserves_page_and_sequence():
    from connectors.gmail.connector import _encode_cursor, _decode_cursor

    config = make_test_config()
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        if request.url.params.get("pageToken") == "next-page":
            return httpx.Response(200, json={"historyId": "200", "history": [{
                "id": "150", "messagesAdded": [{"message": {"id": "m2", "threadId": "t2"}}],
            }]})
        return httpx.Response(200, json={"historyId": "200", "nextPageToken": "next-page", "history": [{
            "id": "150", "messagesAdded": [{"message": {"id": "m1", "threadId": "t1"}}],
        }]})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = GmailClient(config, http_client=http_client)
    connector = GmailConnector(connections=[config], clients={(config.tenant_id, config.connection_id): client})
    first = await connector.list_events(_encode_cursor({"history": "100", "sequence": 0}), tenant_id=config.tenant_id, connection_id=config.connection_id)
    second = await connector.list_events(first.cursor, tenant_id=config.tenant_id, connection_id=config.connection_id)
    assert first.has_more and not second.has_more
    assert [first.events[0].source_sequence, second.events[0].source_sequence] == [1, 2]
    assert seen[1]["startHistoryId"] == "100" and seen[1]["pageToken"] == "next-page"
    assert _decode_cursor(second.cursor) == {"history": "200", "sequence": 2}
    await connector.aclose()


@pytest.mark.asyncio
async def test_gmail_connector_citations_and_auth():
    """Verify citations URL formatting and authorization checks."""
    config = make_test_config()
    connector = GmailConnector(connections=[config])

    # Citation resolution
    cit = await connector.resolve_citation(
        resource_id="msg_18c9918a",
        revision_id="1001",
        locator=TextLocator(start=0, end=50),
        tenant_id=config.tenant_id,
        connection_id=config.connection_id,
    )
    assert "https://mail.google.com/mail/u/0/#all/18c9918a" in cit.url

    # Bulk authorization
    decisions = await connector.bulk_authorize(
        principal_id="owner-principal",
        operation=AuthorizationOperation.READ,
        resource_ids=["msg_1", "msg_2"],
        tenant_id=config.tenant_id,
        connection_id=config.connection_id,
    )
    assert len(decisions) == 2
    assert all(d.allowed for d in decisions)
    denied = await connector.bulk_authorize(
        principal_id="other-principal", operation=AuthorizationOperation.READ,
        resource_ids=["msg_1"], tenant_id=config.tenant_id,
        connection_id=config.connection_id,
    )
    assert not denied[0].allowed

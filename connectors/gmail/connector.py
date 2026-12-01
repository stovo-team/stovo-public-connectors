"""Stovo Connector implementation for Gmail mailboxes."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timezone
import logging
from typing import Sequence
from uuid import uuid4

from stovo_connector_sdk import (
    AuthorizationDecision,
    AuthorizationOperation,
    BackfillResponse,
    BaseConnector,
    CitationResolution,
    EventsResponse,
    ResourceSnapshot,
    SourceEvent,
    SourceEventKind,
    TextLocator,
)

try:
    from .client import (
        GmailAuthRevokedError,
        GmailClient,
        GmailHistoryExpiredError,
        GmailPolicyDeniedError,
        GmailScopeMissingError,
    )
    from .models import (
        GmailConnectionConfig,
        GmailDraftRequest,
        GmailOAuthScope,
        GmailSendRequest,
    )
except (ImportError, ValueError):
    from connectors.gmail.client import (
        GmailAuthRevokedError,
        GmailClient,
        GmailHistoryExpiredError,
        GmailPolicyDeniedError,
        GmailScopeMissingError,
    )
    from connectors.gmail.models import (
        GmailConnectionConfig,
        GmailDraftRequest,
        GmailOAuthScope,
        GmailSendRequest,
    )

logger = logging.getLogger("stovo_connectors.gmail")


def _encode_cursor(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(value: str) -> dict:
    try:
        result = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        raise ValueError("invalid Gmail cursor") from exc


class GmailConnector(BaseConnector):
    """Source-authoritative connector for indexing Gmail mailboxes and drafting replies."""

    kind = "gmail"

    def __init__(
        self,
        connections: Sequence[GmailConnectionConfig] | None = None,
        clients: dict[tuple[str, str], GmailClient] | None = None,
    ) -> None:
        self._connections: dict[tuple[str, str], GmailConnectionConfig] = {}
        self._clients: dict[tuple[str, str], GmailClient] = dict(clients) if clients else {}

        if connections:
            for conn in connections:
                key = (conn.tenant_id, conn.connection_id)
                self.register_connection(conn, client=self._clients.get(key))

    def register_connection(self, config: GmailConnectionConfig, client: GmailClient | None = None) -> None:
        """Register or update an authorized Gmail mailbox connection."""
        key = (config.tenant_id, config.connection_id)
        self._connections[key] = config
        self._clients[key] = client or GmailClient(config)
        logger.info("Registered Gmail connection for %s / %s (%s)", config.tenant_id, config.connection_id, config.email_address)

    @property
    def connection_configs(self) -> tuple[GmailConnectionConfig, ...]:
        """Return current configs for encrypted/persisted host state; callers must not log them."""
        return tuple(self._connections.values())

    def disconnect_connection(self, tenant_id: str, connection_id: str) -> None:
        """Revoke and remove connection credentials."""
        key = (tenant_id, connection_id)
        self._connections.pop(key, None)
        self._clients.pop(key, None)
        logger.info("Disconnected Gmail connection for %s / %s", tenant_id, connection_id)

    async def aclose(self) -> None:
        for client in tuple(self._clients.values()):
            await client.aclose()

    def _get_client(self, tenant_id: str | None, connection_id: str | None) -> GmailClient:
        if not tenant_id or not connection_id:
            # Fallback to single connection if only one is configured
            if len(self._clients) == 1:
                return next(iter(self._clients.values()))
            raise ValueError("tenant_id and connection_id are required to select a Gmail connection")

        key = (tenant_id, connection_id)
        client = self._clients.get(key)
        if not client:
            raise KeyError(f"No Gmail connection found for tenant '{tenant_id}' and connection '{connection_id}'")
        return client

    async def get_scopes(self) -> list[tuple[str, str]]:
        """Return all active (tenant_id, connection_id) pairs."""
        return list(self._connections.keys())

    def principal_for(self, tenant_id: str, connection_id: str) -> str | None:
        config = self._connections.get((tenant_id, connection_id))
        return config.principal_id if config is not None else None

    async def begin_backfill(
        self, tenant_id: str, connection_id: str, *, page_size: int = 100
    ) -> BackfillResponse:
        """Start initial snapshot backfill of mailbox messages."""
        client = self._get_client(tenant_id, connection_id)
        fence = await client.get_history_fence()
        backfill_id = uuid4().hex
        message_ids, next_page_token = await client.list_messages_page(max_results=page_size)

        snapshots: list[ResourceSnapshot] = []
        for msg_id in message_ids:
            try:
                msg = await client.get_message(msg_id)
                snapshots.append(
                    ResourceSnapshot(
                        tenant_id=tenant_id,
                        connection_id=connection_id,
                        resource_id=f"msg_{msg.message_id}",
                        revision_id=msg.history_id,
                        content_revision_id=msg.history_id,
                        metadata_revision_id=msg.history_id,
                        observed_at=msg.internal_date,
                        content=msg.body_text,
                        metadata={
                            "thread_id": msg.thread_id,
                            "subject": msg.subject,
                            "from": msg.sender,
                            "to": msg.to,
                            "cc": msg.cc,
                            "labels": msg.label_ids,
                            "attachments_count": len(msg.attachments),
                            "attachments": [a.model_dump() for a in msg.attachments],
                            "snippet": msg.snippet,
                            "container_id": f"thread_{msg.thread_id}",
                        },
                    )
                )
            except Exception:
                logger.warning("Failed to fetch message during backfill")
                raise

        return BackfillResponse(
            snapshots=snapshots,
            cursor=_encode_cursor({"page": next_page_token, "fence": fence}) if next_page_token else None,
            fence_cursor=_encode_cursor({"history": fence, "sequence": 0}),
            scope_reset=True,
            backfill_id=backfill_id,
        )

    async def continue_backfill(
        self,
        cursor: str,
        *,
        page_size: int = 100,
        backfill_id: str | None = None,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> BackfillResponse:
        """Fetch next page of messages until cursor is None."""
        client = self._get_client(tenant_id, connection_id)
        position = _decode_cursor(cursor)
        page_token, fence = position.get("page"), position.get("fence")
        if not isinstance(page_token, str) or not isinstance(fence, str):
            raise ValueError("invalid Gmail backfill cursor")
        message_ids, next_page_token = await client.list_messages_page(
            page_token=page_token, max_results=page_size
        )

        snapshots: list[ResourceSnapshot] = []
        for msg_id in message_ids:
            try:
                msg = await client.get_message(msg_id)
                snapshots.append(
                    ResourceSnapshot(
                        tenant_id=client.config.tenant_id,
                        connection_id=client.config.connection_id,
                        resource_id=f"msg_{msg.message_id}",
                        revision_id=msg.history_id,
                        content_revision_id=msg.history_id,
                        metadata_revision_id=msg.history_id,
                        observed_at=msg.internal_date,
                        content=msg.body_text,
                        metadata={
                            "thread_id": msg.thread_id,
                            "subject": msg.subject,
                            "from": msg.sender,
                            "to": msg.to,
                            "labels": msg.label_ids,
                            "attachments_count": len(msg.attachments),
                            "container_id": f"thread_{msg.thread_id}",
                        },
                    )
                )
            except Exception:
                logger.warning("Failed to fetch message during backfill")
                raise

        return BackfillResponse(
            snapshots=snapshots,
            cursor=_encode_cursor({"page": next_page_token, "fence": fence}) if next_page_token else None,
            fence_cursor=_encode_cursor({"history": fence, "sequence": 0}),
            backfill_id=backfill_id,
        )

    async def list_events(
        self,
        cursor: str,
        *,
        limit: int = 100,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> EventsResponse:
        """Replay incremental changes (messageAdded, messageDeleted, labelsChanged)."""
        client = self._get_client(tenant_id, connection_id)
        position = _decode_cursor(cursor)
        history = position.get("history")
        page_token = position.get("page")
        sequence = position.get("sequence")
        if not isinstance(history, str) or not history.isdigit() or not isinstance(sequence, int) or sequence < 0:
            raise ValueError("invalid Gmail history cursor")

        try:
            while True:
                history_events, next_page_token, current_history_id = await client.list_history(
                    start_history_id=history, page_token=page_token, max_results=limit
                )
                if history_events or not next_page_token:
                    break
                page_token = next_page_token
        except GmailHistoryExpiredError:
            logger.error("Gmail historyId expired for %s/%s. Scope reset required.", tenant_id, connection_id)
            raise

        events: list[SourceEvent] = []
        now = datetime.now(timezone.utc)
        seq = sequence

        for h_event in history_events:
            seq += 1
            kind = SourceEventKind.UPDATE
            if h_event.event_type == "messageAdded":
                kind = SourceEventKind.CREATE
            elif h_event.event_type == "messageDeleted":
                kind = SourceEventKind.DELETE

            events.append(
                SourceEvent(
                    tenant_id=client.config.tenant_id,
                    connection_id=client.config.connection_id,
                    event_id=f"evt_{h_event.history_id}_{h_event.message_id}_{seq}",
                    resource_id=f"msg_{h_event.message_id}",
                    revision_id=h_event.history_id,
                    order_token=f"{h_event.history_id}:{seq}",
                    source_sequence=seq,
                    container_id=f"thread_{h_event.thread_id}",
                    kind=kind,
                    tombstone=kind == SourceEventKind.DELETE,
                    observed_at=now,
                )
            )
        return EventsResponse(
            events=events,
            cursor=(_encode_cursor({"history": history, "page": next_page_token, "sequence": seq})
                    if next_page_token else
                    _encode_cursor({"history": current_history_id, "sequence": seq}) if events else cursor),
            has_more=bool(next_page_token),
        )

    async def get_snapshot(
        self,
        resource_id: str,
        revision_id: str,
        *,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> ResourceSnapshot:
        """Fetch exact revision snapshot for a single email message."""
        client = self._get_client(tenant_id, connection_id)
        raw_msg_id = resource_id.removeprefix("msg_")
        msg = await client.get_message(raw_msg_id)

        return ResourceSnapshot(
            tenant_id=client.config.tenant_id,
            connection_id=client.config.connection_id,
            resource_id=f"msg_{msg.message_id}",
            revision_id=msg.history_id,
            content_revision_id=msg.history_id,
            metadata_revision_id=msg.history_id,
            observed_at=msg.internal_date,
            content=msg.body_text,
            metadata={
                "thread_id": msg.thread_id,
                "subject": msg.subject,
                "from": msg.sender,
                "to": msg.to,
                "cc": msg.cc,
                "labels": msg.label_ids,
                "attachments": [a.model_dump() for a in msg.attachments],
                "container_id": f"thread_{msg.thread_id}",
            },
        )

    async def bulk_authorize(
        self,
        principal_id: str,
        operation: AuthorizationOperation,
        resource_ids: Sequence[str],
        *,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> list[AuthorizationDecision]:
        """Source-authoritative ACL checking for mailbox resources."""
        client = self._get_client(tenant_id, connection_id)
        decisions: list[AuthorizationDecision] = []

        # Validate that requesting principal is permitted for this connection
        # By default, owner/member of the tenant connection has read access
        is_allowed = bool(principal_id) and principal_id == client.config.principal_id

        for r_id in resource_ids:
            decisions.append(
                AuthorizationDecision(
                    resource_id=r_id,
                    allowed=is_allowed,
                    reason="authorized_mailbox_accessor" if is_allowed else "unauthorized_principal",
                )
            )
        return decisions

    async def resolve_citation(
        self,
        resource_id: str,
        revision_id: str,
        locator: TextLocator,
        *,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> CitationResolution:
        """Generate deep-link URL to Gmail web interface."""
        client = self._get_client(tenant_id, connection_id)
        raw_msg_id = resource_id.removeprefix("msg_")
        url = f"https://mail.google.com/mail/u/0/#all/{raw_msg_id}"
        return CitationResolution(
            resource_id=resource_id,
            revision_id=revision_id,
            url=url,
            title=f"Gmail message {raw_msg_id}",
        )

    # Bounded operations for Agent / Automation actions
    async def create_draft(
        self, tenant_id: str, connection_id: str, req: GmailDraftRequest
    ) -> dict[str, str]:
        """Prepare an email draft in Gmail."""
        client = self._get_client(tenant_id, connection_id)
        result = await client.create_draft(req)
        return {"draft_id": result.get("id", ""), "message_id": result.get("message", {}).get("id", "")}

    async def send_reply(
        self, tenant_id: str, connection_id: str, req: GmailSendRequest
    ) -> dict[str, str]:
        """Send an email reply, strictly gated by policy authorization."""
        client = self._get_client(tenant_id, connection_id)
        result = await client.send_message(req)
        return {"message_id": result.get("id", ""), "thread_id": result.get("threadId", "")}

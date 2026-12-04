"""Client abstraction for Gmail API with OAuth, history sync, quota, and policy controls."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
import email
from email.message import EmailMessage
import email.policy
import logging
import re
from typing import Any
import httpx
from stovo_connector_sdk.base import ConnectorCursorExpired, ConnectorRateLimited

from .models import (
    GmailAttachment,
    GmailConnectionConfig,
    GmailDraftRequest,
    GmailHistoryEvent,
    GmailMessage,
    GmailOAuthScope,
    GmailSendRequest,
)

logger = logging.getLogger("stovo_connectors.gmail")

# Safety constraints
MAX_TEXT_LENGTH = 200_000  # 200 KB per message text content
MAX_ATTACHMENT_SIZE = 25 * 1024 * 1024  # 25 MB max attachment size
MAX_RETRIES = 3
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


class GmailClientError(Exception):
    """Base error for Gmail client operations."""


class GmailAuthRevokedError(GmailClientError):
    """OAuth refresh token expired or access was revoked by user."""


class GmailHistoryExpiredError(GmailClientError, ConnectorCursorExpired):
    """The startHistoryId is out of date; requires full resynchronization."""


class GmailQuotaExceededError(GmailClientError, ConnectorRateLimited):
    """Gmail API rate limit or quota exceeded; retry after cooldown."""

    def __init__(self, message: str, *, retry_after_seconds: int = 60) -> None:
        GmailClientError.__init__(self, message)
        self.retry_after_seconds = max(1, int(retry_after_seconds))


class GmailPolicyDeniedError(GmailClientError):
    """Operation denied by explicit security policy (e.g. sending without policy)."""


class GmailScopeMissingError(GmailClientError):
    """Requested operation requires an OAuth scope that was not granted."""


def _is_quota_error(response: httpx.Response) -> bool:
    """Recognize Google quota errors, which Gmail reports as HTTP 403."""
    try:
        payload = response.json()
    except ValueError:
        return False
    error = payload.get("error", {})
    reasons = [
        item.get("reason", "")
        for item in error.get("errors", [])
        if isinstance(item, dict)
    ]
    reasons.extend(
        item.get("reason", "")
        for item in error.get("details", [])
        if isinstance(item, dict)
    )
    return any(reason in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"} for reason in reasons)


def _retry_after_seconds(response: httpx.Response, *, default: int) -> int:
    try:
        return max(1, min(int(float(response.headers.get("Retry-After", default))), 3600))
    except (TypeError, ValueError):
        return default


def redact_secrets(text: str) -> str:
    """Redact tokens, credentials, and authorization headers from logs and errors."""
    if not text:
        return ""
    # Bearer tokens
    text = re.sub(r"(Bearer\s+)[A-Za-z0-9_\-\.]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    # Refresh / client secrets in query or JSON
    text = re.sub(r'("(?:client_secret|refresh_token|access_token)"\s*:\s*")[^"]+(")', r'\1[REDACTED]\2', text)
    text = re.sub(r'(client_secret|refresh_token|access_token)=[^&\s]+', r'\1=[REDACTED]', text)
    return text


class GmailClient:
    """Interacts with Gmail API while enforcing least-privilege scopes and quotas."""

    def __init__(
        self,
        config: GmailConnectionConfig,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self._http = http_client or httpx.AsyncClient(timeout=15.0)
        self._sent_idempotency_keys: set[str] = set()
        self._quota_limited_until: datetime | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def ensure_valid_token(self) -> str:
        """Refresh OAuth token if expired or near expiration."""
        now = datetime.now(timezone.utc)
        if self.config.token_expiry > now + timedelta(seconds=60):
            return self.config.access_token

        logger.info(
            "Refreshing OAuth access token for tenant %s connection %s",
            self.config.tenant_id,
            self.config.connection_id,
        )

        try:
            resp = await self._http.post(
                TOKEN_ENDPOINT,
                data={
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                    "refresh_token": self.config.refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        except Exception as err:
            safe_err = redact_secrets(str(err))
            raise GmailClientError(f"Token refresh transport failure: {safe_err}") from None

        if resp.status_code == 400 and "invalid_grant" in resp.text:
            raise GmailAuthRevokedError("Gmail OAuth access token revoked or refresh token expired.")

        if not resp.is_success:
            safe_body = redact_secrets(resp.text)
            raise GmailClientError(f"OAuth token refresh failed ({resp.status_code}): {safe_body}")

        data = resp.json()
        new_token = data["access_token"]
        expires_in = data.get("expires_in", 3600)
        self.config.access_token = new_token
        self.config.token_expiry = now + timedelta(seconds=expires_in)
        return new_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute request with exponential backoff on quota and transient failures."""
        url = f"{GMAIL_API_BASE}/{path.lstrip('/')}"
        last_error = None

        now = datetime.now(timezone.utc)
        if self._quota_limited_until and now < self._quota_limited_until:
            retry_after = max(1, int((self._quota_limited_until - now).total_seconds()))
            raise GmailQuotaExceededError("Gmail API quota cooldown is active.", retry_after_seconds=retry_after)

        for attempt in range(MAX_RETRIES):
            token = await self.ensure_valid_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }

            try:
                resp = await self._http.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except Exception as err:
                last_error = err
                await asyncio.sleep(0.5 * (2 ** attempt))
                continue

            if resp.status_code in (429, 503):
                # Rate limit / Quota exceeded or service temporarily unavailable
                wait_time = float(resp.headers.get("Retry-After", 0.5 * (2 ** attempt)))
                logger.warning("Gmail API returned %d, retrying in %.2fs", resp.status_code, wait_time)
                await asyncio.sleep(min(wait_time, 10.0))
                continue

            if resp.status_code == 403 and _is_quota_error(resp):
                retry_after = _retry_after_seconds(resp, default=60)
                self._quota_limited_until = datetime.now(timezone.utc) + timedelta(seconds=retry_after)
                raise GmailQuotaExceededError(
                    "Gmail API quota exceeded; retry after cooldown.",
                    retry_after_seconds=retry_after,
                )

            if resp.status_code == 404 and "history" in path:
                # History ID is expired or out of date
                raise GmailHistoryExpiredError("Gmail historyId is invalid or expired.")

            if resp.status_code == 401:
                # Token might have been revoked mid-session
                self.config.token_expiry = datetime.now(timezone.utc) - timedelta(seconds=10)
                if attempt == 0:
                    continue
                raise GmailAuthRevokedError("Gmail API returned 401 Unauthorized.")

            if not resp.is_success:
                safe_err = redact_secrets(resp.text)
                raise GmailClientError(f"Gmail API error ({resp.status_code}): {safe_err}")

            return resp.json() if resp.text else {}

        raise GmailQuotaExceededError(f"Gmail API request exceeded retry quota: {redact_secrets(str(last_error))}")

    def _parse_message_payload(self, msg_data: dict[str, Any]) -> GmailMessage:
        """Parse Gmail message payload into GmailMessage, bounding MIME and text."""
        msg_id = msg_data.get("id", "")
        thread_id = msg_data.get("threadId", "")
        history_id = str(msg_data.get("historyId", "0"))
        label_ids = msg_data.get("labelIds", [])
        snippet = msg_data.get("snippet", "")
        internal_date_ms = int(msg_data.get("internalDate", "0"))
        dt = datetime.fromtimestamp(internal_date_ms / 1000.0, tz=timezone.utc) if internal_date_ms else datetime.now(timezone.utc)

        payload = msg_data.get("payload", {})
        headers_list = payload.get("headers", [])
        headers_map = {h.get("name", "").lower(): h.get("value", "") for h in headers_list}

        subject = headers_map.get("subject", "")
        sender = headers_map.get("from", "")
        to_raw = headers_map.get("to", "")
        cc_raw = headers_map.get("cc", "")

        to_list = [addr.strip() for addr in to_raw.split(",") if addr.strip()]
        cc_list = [addr.strip() for addr in cc_raw.split(",") if addr.strip()]

        # Extract body text and attachments recursively
        body_text_parts: list[str] = []
        attachments: list[GmailAttachment] = []

        def extract_parts(part: dict[str, Any]) -> None:
            mime_type = part.get("mimeType", "")
            filename = part.get("filename", "")
            body = part.get("body", {})

            if filename:
                # Attachment item
                size = int(body.get("size", 0))
                att_id = body.get("attachmentId", f"att_{len(attachments)}")
                attachments.append(
                    GmailAttachment(
                        attachment_id=att_id,
                        filename=filename,
                        mime_type=mime_type or "application/octet-stream",
                        size_bytes=min(size, MAX_ATTACHMENT_SIZE),
                    )
                )

            if mime_type == "text/plain" and "data" in body:
                import base64
                try:
                    data = base64.urlsafe_b64decode(body["data"].encode("ASCII")).decode("utf-8", errors="replace")
                    body_text_parts.append(data)
                except Exception:
                    pass
            elif mime_type == "text/html" and "data" in body and not body_text_parts:
                import base64
                try:
                    raw_html = base64.urlsafe_b64decode(body["data"].encode("ASCII")).decode("utf-8", errors="replace")
                    # Simple strip of html tags
                    clean_text = re.sub(r"<[^>]+>", " ", raw_html)
                    clean_text = re.sub(r"\s+", " ", clean_text).strip()
                    body_text_parts.append(clean_text)
                except Exception:
                    pass

            for subpart in part.get("parts", []):
                extract_parts(subpart)

        extract_parts(payload)

        full_body = "\n\n".join(body_text_parts).strip()
        if not full_body:
            full_body = snippet

        # Bounded body text
        if len(full_body) > MAX_TEXT_LENGTH:
            full_body = full_body[:MAX_TEXT_LENGTH] + "\n...[TRUNCATED: Exceeded 200KB limit]"

        return GmailMessage(
            message_id=msg_id,
            thread_id=thread_id,
            history_id=history_id,
            label_ids=label_ids,
            snippet=snippet,
            subject=subject,
            sender=sender,
            to=to_list,
            cc=cc_list,
            internal_date=dt,
            body_text=full_body,
            attachments=attachments,
            is_deleted="TRASH" in label_ids,
        )

    async def list_messages_page(
        self,
        page_token: str | None = None,
        max_results: int = 100,
        query: str = "",
    ) -> tuple[list[str], str | None]:
        """Fetch a page of message IDs."""
        if not self.config.has_scope(GmailOAuthScope.READONLY):
            raise GmailScopeMissingError("Listing messages requires gmail.readonly scope.")

        params: dict[str, Any] = {"maxResults": min(max_results, 500)}
        if page_token:
            params["pageToken"] = page_token
        if query:
            params["q"] = query

        data = await self._request("GET", "messages", params=params)
        messages_meta = data.get("messages", [])
        ids = [m["id"] for m in messages_meta if "id" in m]
        next_token = data.get("nextPageToken")
        return ids, next_token

    async def get_history_fence(self) -> str:
        """Capture the mailbox history position before enumerating messages."""
        data = await self._request("GET", "profile")
        history_id = str(data.get("historyId", ""))
        if not history_id.isdigit():
            raise GmailClientError("Gmail profile did not provide a history position")
        return history_id

    async def get_message(self, message_id: str) -> GmailMessage:
        """Fetch full details and MIME structure for a message."""
        if not self.config.has_scope(GmailOAuthScope.READONLY):
            raise GmailScopeMissingError("Fetching message content requires gmail.readonly scope.")

        data = await self._request("GET", f"messages/{message_id}", params={"format": "full"})
        return self._parse_message_payload(data)

    async def list_history(
        self,
        start_history_id: str,
        page_token: str | None = None,
        max_results: int = 100,
    ) -> tuple[list[GmailHistoryEvent], str | None, str]:
        """Fetch incremental changes starting from start_history_id."""
        if not self.config.has_scope(GmailOAuthScope.READONLY):
            raise GmailScopeMissingError("History sync requires gmail.readonly scope.")

        params: dict[str, Any] = {
            "startHistoryId": start_history_id,
            "maxResults": min(max_results, 500),
        }
        if page_token:
            params["pageToken"] = page_token

        data = await self._request("GET", "history", params=params)
        history_records = data.get("history", [])
        current_history_id = str(data.get("historyId", start_history_id))
        next_page_token = data.get("nextPageToken")

        events: list[GmailHistoryEvent] = []
        for record in history_records:
            h_id = str(record.get("id", current_history_id))

            # Added messages
            for item in record.get("messagesAdded", []):
                msg = item.get("message", {})
                events.append(
                    GmailHistoryEvent(
                        history_id=h_id,
                        message_id=msg.get("id", ""),
                        thread_id=msg.get("threadId", ""),
                        event_type="messageAdded",
                        label_ids=msg.get("labelIds", []),
                    )
                )

            # Deleted messages
            for item in record.get("messagesDeleted", []):
                msg = item.get("message", {})
                events.append(
                    GmailHistoryEvent(
                        history_id=h_id,
                        message_id=msg.get("id", ""),
                        thread_id=msg.get("threadId", ""),
                        event_type="messageDeleted",
                        label_ids=[],
                    )
                )

            # Label changes
            for item in record.get("labelsAdded", []) + record.get("labelsRemoved", []):
                msg = item.get("message", {})
                events.append(
                    GmailHistoryEvent(
                        history_id=h_id,
                        message_id=msg.get("id", ""),
                        thread_id=msg.get("threadId", ""),
                        event_type="labelsChanged",
                        label_ids=item.get("labelIds", []),
                    )
                )

        return events, next_page_token, current_history_id

    async def create_draft(self, req: GmailDraftRequest) -> dict[str, Any]:
        """Create draft email (reply or new thread) with least privilege."""
        if not self.config.has_scope(GmailOAuthScope.COMPOSE) and not self.config.has_scope(GmailOAuthScope.SEND):
            raise GmailScopeMissingError("Draft creation requires gmail.compose or gmail.send scope.")

        import base64
        msg = EmailMessage()
        msg["To"] = ", ".join(req.to)
        msg["Subject"] = req.subject
        if req.in_reply_to_message_id:
            msg["In-Reply-To"] = f"<{req.in_reply_to_message_id}>"
            msg["References"] = f"<{req.in_reply_to_message_id}>"
        msg.set_content(req.body_text)

        raw_bytes = msg.as_bytes()
        encoded_raw = base64.urlsafe_b64encode(raw_bytes).decode("ascii")

        body: dict[str, Any] = {
            "message": {
                "raw": encoded_raw,
            }
        }
        if req.thread_id:
            body["message"]["threadId"] = req.thread_id

        data = await self._request("POST", "drafts", json_body=body)
        return data

    async def send_message(self, req: GmailSendRequest) -> dict[str, Any]:
        """Send message directly, strictly gated by allow_send_policy and idempotency."""
        if not self.config.allow_send_policy:
            raise GmailPolicyDeniedError("Sending email is blocked: explicit policy authorization is not enabled.")

        if not self.config.has_scope(GmailOAuthScope.SEND):
            raise GmailScopeMissingError("Sending email requires gmail.send OAuth scope.")

        if req.idempotency_key in self._sent_idempotency_keys:
            logger.warning("Duplicate send request suppressed for key: %s", req.idempotency_key)
            return {"status": "duplicate_suppressed", "idempotency_key": req.idempotency_key}

        import base64
        msg = EmailMessage()
        msg["To"] = ", ".join(req.to)
        msg["Subject"] = req.subject
        if req.in_reply_to_message_id:
            msg["In-Reply-To"] = f"<{req.in_reply_to_message_id}>"
            msg["References"] = f"<{req.in_reply_to_message_id}>"
        msg.set_content(req.body_text)

        raw_bytes = msg.as_bytes()
        encoded_raw = base64.urlsafe_b64encode(raw_bytes).decode("ascii")

        body: dict[str, Any] = {"raw": encoded_raw}
        if req.thread_id:
            body["threadId"] = req.thread_id

        result = await self._request("POST", "messages/send", json_body=body)
        self._sent_idempotency_keys.add(req.idempotency_key)
        return result

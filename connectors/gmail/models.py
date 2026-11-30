"""Data models and schemas for Gmail Connector."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


class GmailOAuthScope(str, Enum):
    """Google OAuth scopes for least-privilege access."""
    READONLY = "https://www.googleapis.com/auth/gmail.readonly"
    COMPOSE = "https://www.googleapis.com/auth/gmail.compose"
    SEND = "https://www.googleapis.com/auth/gmail.send"


class GmailAttachment(BaseModel):
    """Attachment metadata bounded for size and security."""
    attachment_id: str
    filename: str
    mime_type: str
    size_bytes: int = Field(ge=0)


class GmailMessage(BaseModel):
    """Normalized email message metadata and content."""
    message_id: str
    thread_id: str
    history_id: str
    label_ids: list[str] = Field(default_factory=list)
    snippet: str = ""
    subject: str = ""
    sender: str = ""
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    internal_date: datetime
    body_text: str = ""
    attachments: list[GmailAttachment] = Field(default_factory=list)
    is_deleted: bool = False


class GmailConnectionConfig(BaseModel):
    """Multi-tenant connection credentials and granted scopes."""
    tenant_id: str
    principal_id: str
    connection_id: str
    email_address: str
    client_id: str
    client_secret: str
    access_token: str
    refresh_token: str
    token_expiry: datetime
    granted_scopes: list[str] = Field(default_factory=list)
    last_history_id: str | None = None
    allow_send_policy: bool = False  # Explicit authorization policy required for sending

    def has_scope(self, scope: GmailOAuthScope) -> bool:
        return scope.value in self.granted_scopes


class GmailDraftRequest(BaseModel):
    """Draft message preparation request."""
    thread_id: str | None = None
    to: list[str]
    subject: str
    body_text: str
    in_reply_to_message_id: str | None = None


class GmailSendRequest(BaseModel):
    """Bounded email send request requiring explicit policy and idempotency."""
    to: list[str]
    subject: str
    body_text: str
    idempotency_key: str
    thread_id: str | None = None
    in_reply_to_message_id: str | None = None


class GmailHistoryEvent(BaseModel):
    """Incremental change item from Gmail history API."""
    history_id: str
    message_id: str
    thread_id: str
    event_type: str  # messageAdded, messageDeleted, labelsAdded, labelsRemoved
    label_ids: list[str] = Field(default_factory=list)
    message: GmailMessage | None = None

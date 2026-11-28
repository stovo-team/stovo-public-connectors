"""Gmail connector module."""

from .client import (
    GmailAuthRevokedError,
    GmailClient,
    GmailClientError,
    GmailHistoryExpiredError,
    GmailPolicyDeniedError,
    GmailQuotaExceededError,
    GmailScopeMissingError,
    redact_secrets,
)
from .connector import GmailConnector
from .models import (
    GmailAttachment,
    GmailConnectionConfig,
    GmailDraftRequest,
    GmailHistoryEvent,
    GmailMessage,
    GmailOAuthScope,
    GmailSendRequest,
)

__all__ = [
    "GmailAttachment",
    "GmailAuthRevokedError",
    "GmailClient",
    "GmailClientError",
    "GmailConnectionConfig",
    "GmailConnector",
    "GmailDraftRequest",
    "GmailHistoryEvent",
    "GmailHistoryExpiredError",
    "GmailMessage",
    "GmailOAuthScope",
    "GmailPolicyDeniedError",
    "GmailQuotaExceededError",
    "GmailScopeMissingError",
    "GmailSendRequest",
    "redact_secrets",
]

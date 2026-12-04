"""Stovo Connector SDK.

Build custom data connectors for Stovo Insight.
"""

from .base import BaseConnector, ConnectorRateLimited
from .discovery import discover_connectors
from .models import (
    AuthorizationDecision,
    AuthorizationOperation,
    BackfillResponse,
    CitationResolution,
    EventsResponse,
    ResourceSnapshot,
    ScopeItem,
    SourceEvent,
    SourceEventKind,
    TextLocator,
)
from .server import create_connector_app, create_connector_router, create_multi_connector_app

__all__ = [
    "BaseConnector",
    "ConnectorRateLimited",
    "create_connector_app",
    "create_connector_router",
    "create_multi_connector_app",
    "discover_connectors",
    "ResourceSnapshot",
    "SourceEvent",
    "SourceEventKind",
    "AuthorizationOperation",
    "AuthorizationDecision",
    "TextLocator",
    "CitationResolution",
    "ScopeItem",
    "BackfillResponse",
    "EventsResponse",
]

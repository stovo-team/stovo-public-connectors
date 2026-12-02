"""Tests for Multi-Connector Host mounting and routing."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence
import pytest
from fastapi.testclient import TestClient

from examples.minimal_connector import DummyDocsConnector
from stovo_connector_sdk.base import BaseConnector
from stovo_connector_sdk.models import (
    AuthorizationDecision,
    AuthorizationOperation,
    BackfillResponse,
    CitationResolution,
    EventsResponse,
    ResourceSnapshot,
    TextLocator,
)
from stovo_connector_sdk.server import create_multi_connector_app
from connectors.gmail import GmailConnector, GmailConnectionConfig


class DummyIssuesConnector(BaseConnector):
    kind = "issues"

    async def get_scopes(self) -> list[tuple[str, str]]:
        return [("tenant-acme", "connection-issues-1")]

    async def begin_backfill(
        self, tenant_id: str, connection_id: str, *, page_size: int = 100
    ) -> BackfillResponse:
        now = datetime.now(timezone.utc)
        return BackfillResponse(
            snapshots=[
                ResourceSnapshot(
                    tenant_id=tenant_id,
                    connection_id=connection_id,
                    resource_id="issue-101",
                    revision_id="r1",
                    content_revision_id="r1",
                    metadata_revision_id="r1",
                    observed_at=now,
                    content="Bug report: crash on startup",
                    metadata={"title": "Issue #101", "container_id": "bugs"},
                )
            ],
            cursor=None,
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
        return BackfillResponse(snapshots=[], cursor=None)

    async def list_events(
        self,
        cursor: str,
        *,
        limit: int = 100,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> EventsResponse:
        return EventsResponse(events=[], cursor=cursor, has_more=False)

    async def get_snapshot(
        self,
        resource_id: str,
        revision_id: str,
        *,
        tenant_id: str | None = None,
        connection_id: str | None = None,
    ) -> ResourceSnapshot:
        now = datetime.now(timezone.utc)
        return ResourceSnapshot(
            tenant_id=tenant_id or "tenant-acme",
            connection_id=connection_id or "connection-issues-1",
            resource_id=resource_id,
            revision_id=revision_id,
            content_revision_id=revision_id,
            metadata_revision_id=revision_id,
            observed_at=now,
            content="Issue content",
            metadata={"container_id": "bugs"},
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
        return [
            AuthorizationDecision(resource_id=r_id, allowed=True, policy_revision="1")
            for r_id in resource_ids
        ]


@pytest.fixture
def multi_client() -> TestClient:
    docs_conn = DummyDocsConnector()
    docs_conn.kind = "docs"
    issues_conn = DummyIssuesConnector()

    app = create_multi_connector_app(
        connectors=[docs_conn, issues_conn],
        auth_token="multi-secret-999",
    )
    return TestClient(app)


def test_multi_host_health(multi_client: TestClient) -> None:
    resp = multi_client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert set(data["connectors"]) == {"docs", "issues"}


@pytest.mark.asyncio
async def test_managed_gmail_connection_is_protected_and_persisted(tmp_path) -> None:
    import httpx
    state_file = tmp_path / "state" / "gmail.json"
    gmail = GmailConnector()
    app = create_multi_connector_app([gmail], auth_token="managed-secret", state_file=state_file)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        payload = {
            "tenant_id": "workspace-1", "principal_id": "owner-id",
            "connection_id": "gmail-1", "email_address": "user@example.com",
            "client_id": "client-id", "client_secret": "client-secret", "access_token": "access-token",
            "refresh_token": "refresh-token", "token_expiry": "2030-01-01T00:00:00Z",
            "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
        }
        assert (await client.post("/connectors/gmail/connections", json=payload)).status_code == 401
        response = await client.post("/connectors/gmail/connections", json=payload,
                               headers={"Authorization": "Bearer managed-secret"})
        assert response.status_code == 200
        assert "refresh-token" not in response.text
        scopes = await client.get("/connectors/gmail/scopes", headers={"Authorization": "Bearer managed-secret"})
        assert scopes.json()["scopes"] == [{
            "tenant_id": "workspace-1", "connection_id": "gmail-1", "principal_id": "owner-id",
        }]
        metadata = await client.get("/connectors/gmail/connections", params={"tenant_id": "workspace-1"},
                                    headers={"Authorization": "Bearer managed-secret"})
        assert metadata.json()["connections"] == [{"connection_id": "gmail-1", "principal_id": "owner-id",
                                                     "email_address": "user@example.com",
                                                     "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"]}]
        assert "refresh-token" not in metadata.text
    await gmail.aclose()
    assert state_file.stat().st_mode & 0o777 == 0o600

    restarted_gmail = GmailConnector()
    restarted = create_multi_connector_app([restarted_gmail], auth_token="managed-secret", state_file=state_file)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://test") as client:
        scopes = await client.get("/connectors/gmail/scopes", headers={"Authorization": "Bearer managed-secret"})
        assert scopes.json()["scopes"] == [{
            "tenant_id": "workspace-1", "connection_id": "gmail-1", "principal_id": "owner-id",
        }]
    await restarted_gmail.aclose()


@pytest.mark.asyncio
async def test_runtime_connector_reload_adds_kind_without_rebuilding_host():
    import httpx
    from examples.minimal_connector import DummyDocsConnector

    class RuntimeConnector(DummyDocsConnector):
        kind = "calendar"

        def __init__(self, tenant_id):
            self.tenant_id = tenant_id

        async def get_scopes(self):
            return [(self.tenant_id, "connection-1")]

        def principal_for(self, tenant_id, connection_id):
            return f"{tenant_id}-owner"

    available = {}
    docs = DummyDocsConnector()
    docs.kind = "docs"
    app = create_multi_connector_app(
        [docs],
        auth_token="reload-secret",
        connector_loader=lambda: available.copy(),
    )
    headers = {"Authorization": "Bearer reload-secret"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://connector.test"
    ) as client:
        assert (await client.get("/connectors", headers=headers)).json()["connectors"] == ["docs"]

        added = RuntimeConnector("tenant-v1")
        available["calendar"] = added
        response = await client.post("/connectors/reload", headers=headers)
        assert response.status_code == 200
        assert response.json()["loaded"] == ["calendar"]
        assert (await client.get("/connectors", headers=headers)).json()["connectors"] == ["calendar", "docs"]
        scopes = await client.get("/scopes", headers={**headers, "X-Connector-Kind": "calendar"})
        assert scopes.status_code == 200
        assert (await client.get("/connectors/calendar/scopes", headers=headers)).json() == {
            "scopes": [{
                "tenant_id": "tenant-v1",
                "connection_id": "connection-1",
                "principal_id": "tenant-v1-owner",
            }]
        }

        assert (await client.post("/connectors/reload")).status_code == 401

        available["calendar"] = RuntimeConnector("tenant-v2")
        available["drive"] = DummyDocsConnector()
        available["drive"].kind = "drive"
        response = await client.post("/connectors/reload", headers=headers)
        assert response.status_code == 200
        assert response.json()["connectors"] == ["calendar", "docs", "drive"]
        scopes = await client.get("/connectors/calendar/scopes", headers=headers)
        assert scopes.json()["scopes"][0]["tenant_id"] == "tenant-v2"
        available.clear()
        response = await client.post("/connectors/reload", headers=headers)
        assert response.json()["connectors"] == ["docs"]
        assert (await client.get("/connectors/calendar/scopes", headers=headers)).status_code == 404


def test_multi_host_auth_rejection(multi_client: TestClient) -> None:
    resp = multi_client.get("/connectors/docs/scopes")
    assert resp.status_code == 401

    resp = multi_client.get(
        "/connectors/docs/scopes", headers={"Authorization": "Bearer wrong-token"}
    )
    assert resp.status_code == 401


def test_multi_host_routing(multi_client: TestClient) -> None:
    auth_header = {"Authorization": "Bearer multi-secret-999"}

    # Scopes for docs
    resp = multi_client.get("/connectors/docs/scopes", headers=auth_header)
    assert resp.status_code == 200
    docs_scopes = resp.json()["scopes"]
    assert len(docs_scopes) == 1
    assert docs_scopes[0]["connection_id"] == "connection-docs-1"

    # Scopes for issues
    resp = multi_client.get("/connectors/issues/scopes", headers=auth_header)
    assert resp.status_code == 200
    issues_scopes = resp.json()["scopes"]
    assert len(issues_scopes) == 1
    assert issues_scopes[0]["connection_id"] == "connection-issues-1"

    # Unknown connector 404
    resp = multi_client.get("/connectors/unknown_xyz/scopes", headers=auth_header)
    assert resp.status_code == 404


def test_multi_host_backfill(multi_client: TestClient) -> None:
    headers = {
        "Authorization": "Bearer multi-secret-999",
        "X-Tenant-ID": "tenant-acme",
        "X-Connection-ID": "connection-issues-1",
    }
    resp = multi_client.get("/connectors/issues/backfill/begin?page_size=10", headers=headers)
    assert resp.status_code == 200
    snaps = resp.json()["snapshots"]
    assert len(snaps) == 1
    assert snaps[0]["resource_id"] == "issue-101"


def test_multi_host_header_routing(multi_client: TestClient) -> None:
    """Clients sending X-Connector-Kind header can hit root endpoints."""
    headers = {
        "Authorization": "Bearer multi-secret-999",
        "X-Connector-Kind": "issues",
        "X-Tenant-ID": "tenant-acme",
        "X-Connection-ID": "connection-issues-1",
    }
    resp = multi_client.get("/scopes", headers=headers)
    assert resp.status_code == 200
    scopes = resp.json()["scopes"]
    assert scopes[0]["connection_id"] == "connection-issues-1"

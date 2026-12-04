"""FastAPI HTTP service mounting Stovo Connector Protocol endpoints."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import logging
import os
from pathlib import Path
from typing import Annotated, Any, Callable
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from .base import BaseConnector, ConnectorCursorExpired, ConnectorRateLimited
from connectors.gmail.models import GmailConnectionConfig
from .models import (
    AuthorizeRequest,
    AuthorizeResponse,
    BackfillResponse,
    CitationRequest,
    CitationResolution,
    EventsResponse,
    ResourceSnapshot,
    ScopeItem,
    TextLocator,
)

logger = logging.getLogger("stovo_connector_sdk.server")


def _build_auth_verifier(auth_token: str | None) -> Callable[..., Any]:
    async def verify_auth(authorization: Annotated[str | None, Header()] = None) -> None:
        if auth_token is None:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing or invalid Bearer authorization header",
            )
        token = authorization.removeprefix("Bearer ").strip()
        if token != auth_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authorization token",
            )

    return verify_auth


def create_connector_router(
    connector: BaseConnector,
    verify_auth: Any | None = None,
) -> APIRouter:
    """Create an APIRouter implementing the Stovo Connector Protocol for a single connector."""
    dependencies = [Depends(verify_auth)] if verify_auth else []
    router = APIRouter(dependencies=dependencies)

    @router.get("/scopes", response_model=dict[str, list[ScopeItem]])
    async def get_scopes():
        scopes = await connector.get_scopes()
        return {"scopes": [
            ScopeItem(tenant_id=t, connection_id=c, principal_id=connector.principal_for(t, c))
            for t, c in scopes
        ]}

    @router.get("/backfill/begin", response_model=BackfillResponse)
    async def begin_backfill(
        page_size: int = Query(default=100, ge=1, le=1000),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        if not x_tenant_id or not x_connection_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="X-Tenant-ID and X-Connection-ID headers are required for backfill",
            )
        return await connector.begin_backfill(x_tenant_id, x_connection_id, page_size=page_size)

    @router.get("/backfill/continue", response_model=BackfillResponse)
    async def continue_backfill(
        cursor: str = Query(...),
        page_size: int = Query(default=100, ge=1, le=1000),
        backfill_id: str | None = Query(default=None),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        return await connector.continue_backfill(
            cursor,
            page_size=page_size,
            backfill_id=backfill_id,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    @router.get("/events", response_model=EventsResponse)
    async def list_events(
        cursor: str = Query(...),
        limit: int = Query(default=100, ge=1, le=1000),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        return await connector.list_events(
            cursor,
            limit=limit,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    @router.get("/changes")
    async def list_changes(
        after_sequence: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=1000),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        if not x_tenant_id or not x_connection_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="X-Tenant-ID and X-Connection-ID headers are required for list_changes",
            )
        events = await connector.list_changes(
            x_tenant_id, x_connection_id, after_sequence=after_sequence, limit=limit
        )
        return {"events": [e.model_dump(mode="json") for e in events]}

    @router.get("/resources/{resource_id}/snapshot", response_model=ResourceSnapshot)
    async def get_snapshot(
        resource_id: str,
        revision_id: str = Query(...),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        return await connector.get_snapshot(
            resource_id,
            revision_id,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    @router.post("/authorization:check", response_model=AuthorizeResponse)
    async def bulk_authorize(
        req: AuthorizeRequest,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        decisions = await connector.bulk_authorize(
            req.principal_id,
            req.operation,
            req.resource_ids,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )
        return AuthorizeResponse(decisions=decisions)

    @router.post("/citations:resolve", response_model=CitationResolution)
    async def resolve_citation(
        req: CitationRequest,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        locator = TextLocator(start=req.start, end=req.end)
        return await connector.resolve_citation(
            req.resource_id,
            req.revision_id,
            locator,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    return router


def create_connector_app(connector: BaseConnector, auth_token: str | None = None) -> FastAPI:
    """Create a FastAPI application serving the Stovo Connector Protocol for a single connector."""
    app = FastAPI(title="Stovo External Connector", version="0.1.0")

    @app.exception_handler(ConnectorRateLimited)
    async def connector_rate_limited(_request: Request, exc: ConnectorRateLimited):
        return JSONResponse(
            status_code=429,
            content={"detail": "upstream source rate limited; retry later"},
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )

    verify_auth = _build_auth_verifier(auth_token)
    router = create_connector_router(connector, verify_auth=verify_auth)
    app.include_router(router)
    return app


def create_multi_connector_app(
    connectors: Mapping[str, BaseConnector] | Sequence[BaseConnector],
    auth_token: str | None = None,
    state_file: str | Path | None = None,
    connector_loader: Callable[[], Mapping[str, BaseConnector]] | None = None,
    runtime_connector_kinds: set[str] | None = None,
) -> FastAPI:
    """Create a FastAPI application serving multiple connectors in a single process.

    Each connector is accessible under `/connectors/{kind}/*`.
    In addition, root endpoints can route using `X-Connector-Kind` header.
    """
    app = FastAPI(title="Stovo Multi-Connector Host", version="0.1.0")

    @app.exception_handler(ConnectorCursorExpired)
    async def cursor_expired(_request: Request, _exc: ConnectorCursorExpired):
        return JSONResponse(status_code=410, content={"detail": "source cursor expired"})

    @app.exception_handler(ConnectorRateLimited)
    async def connector_rate_limited(_request: Request, exc: ConnectorRateLimited):
        return JSONResponse(
            status_code=429,
            content={"detail": "upstream source rate limited; retry later"},
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )

    verify_auth = _build_auth_verifier(auth_token)

    # Normalize to dictionary {kind: connector}
    connector_map: dict[str, BaseConnector] = {}
    if isinstance(connectors, Mapping):
        connector_map = dict(connectors)
    else:
        for c in connectors:
            k = getattr(c, "kind", None) or c.__class__.__name__.lower().removesuffix("connector")
            connector_map[k] = c
    app.state.connector_map = connector_map
    app.state.connector_loader = connector_loader
    app.state.runtime_connector_kinds = set(runtime_connector_kinds or ())

    def current_connectors() -> dict[str, BaseConnector]:
        return app.state.connector_map

    if "gmail" in connector_map and state_file is not None and not auth_token:
        raise ValueError("Gmail connection management requires a bearer auth token")

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "connectors": list(current_connectors().keys()),
        }

    @app.get("/connectors", dependencies=[Depends(verify_auth)])
    async def list_connectors():
        return {"connectors": sorted(current_connectors().keys())}

    @app.post("/connectors/reload", dependencies=[Depends(verify_auth)])
    async def reload_connectors():
        loader = app.state.connector_loader
        if loader is None:
            raise HTTPException(status_code=409, detail="Connector plugin reload is not configured")
        try:
            discovered = loader()
        except Exception as err:
            logger.exception("runtime_connector_discovery_failed")
            raise HTTPException(
                status_code=422,
                detail="Connector discovery failed; see connector host logs",
            ) from err
        current = current_connectors()
        invalid = sorted(
            kind for kind in discovered
            if kind == "reload" or not kind or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in kind)
        )
        if invalid:
            raise HTTPException(status_code=422, detail=f"Invalid connector kinds: {', '.join(invalid)}")
        runtime_kinds = app.state.runtime_connector_kinds
        duplicates = sorted(set(discovered).intersection(current).difference(runtime_kinds))
        if duplicates:
            raise HTTPException(
                status_code=409,
                detail=f"Connector kind already loaded: {', '.join(duplicates)}",
            )
        next_connectors = {kind: connector for kind, connector in current.items() if kind not in runtime_kinds}
        next_connectors.update(discovered)
        if runtime_kinds:
            def belongs_to_runtime_connector(route) -> bool:
                route_prefix = getattr(route, "path", "")
                if not route_prefix:
                    route_prefix = getattr(getattr(route, "include_context", None), "prefix", "")
                return any(
                    route_prefix == f"/connectors/{kind}"
                    or route_prefix.startswith(f"/connectors/{kind}/")
                    for kind in runtime_kinds
                )

            app.router.routes = [
                route for route in app.router.routes
                if not belongs_to_runtime_connector(route)
            ]
        for kind, connector in discovered.items():
            app.include_router(
                create_connector_router(connector, verify_auth=verify_auth),
                prefix=f"/connectors/{kind}",
                tags=[kind],
            )
        app.state.connector_map = next_connectors
        app.state.runtime_connector_kinds = set(discovered)
        return {"loaded": sorted(discovered), "connectors": sorted(next_connectors)}

    # Mount per-connector routers under /connectors/{kind}
    for kind, conn in connector_map.items():
        router = create_connector_router(conn, verify_auth=verify_auth)
        app.include_router(router, prefix=f"/connectors/{kind}", tags=[kind])

    gmail = connector_map.get("gmail")
    if gmail is not None and callable(getattr(gmail, "register_connection", None)):
        def persist_gmail_connections() -> None:
            if state_file is None:
                return
            destination = Path(state_file)
            destination.parent.mkdir(parents=True, exist_ok=True)
            entries = [item.model_dump(mode="json") for item in gmail.connection_configs]
            temporary = destination.with_suffix(destination.suffix + ".tmp")
            temporary.write_text(json.dumps(entries, separators=(",", ":")), encoding="utf-8")
            os.chmod(temporary, 0o600)
            temporary.replace(destination)

        if state_file is not None:
            source = Path(state_file)
            if source.exists():
                for item in json.loads(source.read_text(encoding="utf-8")):
                    gmail.register_connection(GmailConnectionConfig.model_validate(item))

        @app.post("/connectors/gmail/connections", dependencies=[Depends(verify_auth)])
        async def register_gmail_connection(config: GmailConnectionConfig):
            gmail.register_connection(config)
            persist_gmail_connections()
            return {"connected": True, "tenant_id": config.tenant_id,
                    "connection_id": config.connection_id, "email_address": config.email_address}

        @app.get("/connectors/gmail/connections", dependencies=[Depends(verify_auth)])
        async def list_gmail_connections(tenant_id: str = Query(..., min_length=1, max_length=256)):
            return {"connections": [
                {"connection_id": item.connection_id, "principal_id": item.principal_id,
                 "email_address": item.email_address,
                 "granted_scopes": item.granted_scopes}
                for item in gmail.connection_configs if item.tenant_id == tenant_id
            ]}

        @app.delete("/connectors/gmail/connections/{tenant_id}/{connection_id}", dependencies=[Depends(verify_auth)])
        async def delete_gmail_connection(tenant_id: str, connection_id: str):
            gmail.disconnect_connection(tenant_id, connection_id)
            persist_gmail_connections()
            return {"connected": False, "tenant_id": tenant_id, "connection_id": connection_id}

    # Helper to resolve connector for root fallback
    def _resolve_connector(
        x_connector_kind: str | None = None,
        connector_param: str | None = None,
    ) -> BaseConnector:
        target_kind = x_connector_kind or connector_param
        if target_kind:
            if target_kind not in current_connectors():
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Connector '{target_kind}' not found on this host",
                )
            return current_connectors()[target_kind]

        if len(current_connectors()) == 1:
            return next(iter(current_connectors().values()))

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-Connector-Kind header is required when multiple connectors are hosted",
        )

    # Root fallback endpoints with header-based dispatch
    @app.get("/scopes", response_model=dict[str, list[ScopeItem]], dependencies=[Depends(verify_auth)])
    async def root_scopes(
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        connector: str | None = Query(default=None),
    ):
        conn = _resolve_connector(x_connector_kind, connector)
        scopes = await conn.get_scopes()
        return {"scopes": [
            ScopeItem(
                tenant_id=t,
                connection_id=c,
                principal_id=conn.principal_for(t, c),
            )
            for t, c in scopes
        ]}

    @app.get("/backfill/begin", response_model=BackfillResponse, dependencies=[Depends(verify_auth)])
    async def root_begin_backfill(
        page_size: int = Query(default=100, ge=1, le=1000),
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        connector: str | None = Query(default=None),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        conn = _resolve_connector(x_connector_kind, connector)
        if not x_tenant_id or not x_connection_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="X-Tenant-ID and X-Connection-ID headers are required for backfill",
            )
        return await conn.begin_backfill(x_tenant_id, x_connection_id, page_size=page_size)

    @app.get("/backfill/continue", response_model=BackfillResponse, dependencies=[Depends(verify_auth)])
    async def root_continue_backfill(
        cursor: str = Query(...),
        page_size: int = Query(default=100, ge=1, le=1000),
        backfill_id: str | None = Query(default=None),
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        connector: str | None = Query(default=None),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        conn = _resolve_connector(x_connector_kind, connector)
        return await conn.continue_backfill(
            cursor,
            page_size=page_size,
            backfill_id=backfill_id,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    @app.get("/events", response_model=EventsResponse, dependencies=[Depends(verify_auth)])
    async def root_list_events(
        cursor: str = Query(...),
        limit: int = Query(default=100, ge=1, le=1000),
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        connector: str | None = Query(default=None),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        conn = _resolve_connector(x_connector_kind, connector)
        return await conn.list_events(
            cursor,
            limit=limit,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    @app.get("/resources/{resource_id}/snapshot", response_model=ResourceSnapshot, dependencies=[Depends(verify_auth)])
    async def root_get_snapshot(
        resource_id: str, revision_id: str,
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        if not x_tenant_id or not x_connection_id:
            raise HTTPException(status_code=400, detail="Tenant and connection are required")
        conn = _resolve_connector(x_connector_kind, None)
        return await conn.get_snapshot(resource_id, revision_id, tenant_id=x_tenant_id,
                                       connection_id=x_connection_id)

    @app.post("/authorization:check", response_model=AuthorizeResponse, dependencies=[Depends(verify_auth)])
    async def root_bulk_authorize(
        req: AuthorizeRequest,
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        connector: str | None = Query(default=None),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        conn = _resolve_connector(x_connector_kind, connector)
        decisions = await conn.bulk_authorize(
            req.principal_id,
            req.operation,
            req.resource_ids,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )
        return AuthorizeResponse(decisions=decisions)

    @app.post("/citations:resolve", response_model=CitationResolution, dependencies=[Depends(verify_auth)])
    async def root_resolve_citation(
        req: CitationRequest,
        x_connector_kind: Annotated[str | None, Header(alias="X-Connector-Kind")] = None,
        connector: str | None = Query(default=None),
        x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
        x_connection_id: Annotated[str | None, Header(alias="X-Connection-ID")] = None,
    ):
        conn = _resolve_connector(x_connector_kind, connector)
        locator = TextLocator(start=req.start, end=req.end)
        return await conn.resolve_citation(
            req.resource_id,
            req.revision_id,
            locator,
            tenant_id=x_tenant_id,
            connection_id=x_connection_id,
        )

    return app

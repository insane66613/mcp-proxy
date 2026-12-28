"""Regression tests for SDK-owned stateful session identity and idle accounting."""

import asyncio
import contextlib
import math
from http import HTTPStatus
from types import SimpleNamespace

import anyio
import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp_proxy import mcp_server as proxy_server
from mcp_proxy.mcp_server import create_single_instance_routes

_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "session-regression", "version": "1"},
    },
}
_PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}


def _app(
    *,
    get_enabled: bool = True,
    get_started: asyncio.Event | None = None,
    foreign_404_gate: tuple[asyncio.Event, asyncio.Event] | None = None,
) -> tuple[ASGIApp, StreamableHTTPSessionManager]:
    server = Server("session-regression")
    routes, manager = create_single_instance_routes(
        server,
        stateless_instance=False,
        session_idle_timeout=30.0,
        streamable_http_get=get_enabled,
    )
    app = Starlette(routes=routes)

    async def authenticated(scope: Scope, receive: Receive, send: Send) -> None:
        # Synthetic users only; no production middleware or credentials.
        principal = Request(scope).headers.get("x-test-principal")
        if principal is not None:
            scope = {
                **scope,
                "user": AuthenticatedUser(
                    AccessToken(
                        token=principal,
                        client_id=principal,
                        scopes=[],
                        subject=principal,
                    )
                ),
            }

        async def observe(message: Message) -> None:
            if (
                get_started is not None
                and scope.get("method") == "GET"
                and message.get("type") == "http.response.start"
            ):
                get_started.set()
            if (
                foreign_404_gate is not None
                and principal == "other"
                and message.get("type") == "http.response.start"
                and message.get("status") == HTTPStatus.NOT_FOUND
            ):
                foreign_404_gate[0].set()
                await foreign_404_gate[1].wait()
            await send(message)

        await app(scope, receive, observe)

    return authenticated, manager


async def _initialize(client: AsyncClient, principal: str = "owner") -> dict[str, str]:
    headers = {**_HEADERS, "x-test-principal": principal}
    response = await client.post("/mcp", headers=headers, json=_INIT)
    assert response.status_code == HTTPStatus.OK
    headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
    initialized = await client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert initialized.status_code == HTTPStatus.ACCEPTED
    return headers


@pytest.mark.asyncio
async def test_existing_session_requires_original_authenticated_principal() -> None:
    """Foreign POST and DELETE cannot use or end an authenticated session."""
    app, manager = _app(get_enabled=False)
    async with (
        manager.run(),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        owner = await _initialize(client)
        session_id = owner["Mcp-Session-Id"]
        transport = manager._server_instances[session_id]  # noqa: SLF001
        assert transport.idle_scope is not None
        deadline = transport.idle_scope.deadline
        foreign = {**owner, "x-test-principal": "other"}
        anonymous = {key: value for key, value in owner.items() if key != "x-test-principal"}
        for headers in (foreign, anonymous):
            denied = await client.post("/mcp", headers=headers, json=_PING)
            assert denied.status_code == HTTPStatus.NOT_FOUND
            denied_delete = await client.delete("/mcp", headers=headers)
            assert denied_delete.status_code == HTTPStatus.NOT_FOUND
            assert transport.idle_scope.deadline == deadline
        assert (await client.post("/mcp", headers=owner, json=_PING)).status_code == HTTPStatus.OK
        assert (await client.delete("/mcp", headers=owner)).status_code == HTTPStatus.OK
        assert session_id not in manager._session_owners  # noqa: SLF001
        assert (
            await client.post("/mcp", headers=owner, json=_PING)
        ).status_code == HTTPStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_open_get_keeps_sdk_idle_deadline_suspended_after_overlapping_post() -> None:
    """An overlapping POST must not restart idle countdown while a GET is open."""
    started = asyncio.Event()
    app, manager = _app(get_started=started)
    async with (
        manager.run(),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client,
    ):
        headers = await _initialize(client)
        stream = asyncio.create_task(client.get("/mcp", headers=headers))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert not stream.done()
            transport = manager._server_instances[headers["Mcp-Session-Id"]]  # noqa: SLF001
            assert transport.idle_scope is not None
            assert math.isinf(transport.idle_scope.deadline)
            assert (
                await client.post("/mcp", headers=headers, json=_PING)
            ).status_code == HTTPStatus.OK
            assert not stream.done()
            assert math.isinf(transport.idle_scope.deadline)
        finally:
            stream.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stream


def _pressure_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    # Only the proxy's admission-grace clock is synthetic. SDK idle timers and
    # transports remain real, including the asynchronous send gate.
    clock = [0.0]
    monkeypatch.setattr(proxy_server, "MAX_HTTP_SESSIONS", 1)
    monkeypatch.setattr(
        proxy_server,
        "anyio",
        SimpleNamespace(
            Lock=anyio.Lock,
            move_on_after=anyio.move_on_after,
            current_time=lambda: clock[0],
        ),
    )
    return clock


@pytest.mark.asyncio
async def test_owner_completion_retains_grace_when_foreign_404_finishes_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected request cannot erase an overlapping valid completion."""
    clock = _pressure_clock(monkeypatch)
    seen, release = asyncio.Event(), asyncio.Event()
    app, manager = _app(get_enabled=False, foreign_404_gate=(seen, release))
    async with (
        manager.run(),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        owner = await _initialize(client)
        clock[0] = 31.0
        foreign = asyncio.create_task(
            client.post("/mcp", headers={**owner, "x-test-principal": "other"}, json=_PING),
        )
        try:
            await asyncio.wait_for(seen.wait(), timeout=5)
            accepted = await client.post("/mcp", headers=owner, json=_PING)
            assert accepted.status_code == HTTPStatus.OK
        finally:
            release.set()
        assert (await foreign).status_code == HTTPStatus.NOT_FOUND
        candidate = await client.post("/mcp", headers=_HEADERS, json=_INIT)
        assert candidate.status_code == HTTPStatus.TOO_MANY_REQUESTS
        assert (await client.post("/mcp", headers=owner, json=_PING)).status_code == HTTPStatus.OK


@pytest.mark.asyncio
async def test_pre_auth_body_rejection_does_not_renew_pressure_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body-limit rejection before owner verification is not valid activity."""
    clock = _pressure_clock(monkeypatch)
    app, manager = _app(get_enabled=False)
    async with (
        manager.run(),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        owner = await _initialize(client)
        clock[0] = 31.0
        # No large allocation: the declared size exceeds the SDK's 4 MiB cap.
        rejected = await client.post(
            "/mcp",
            headers={
                **owner,
                "x-test-principal": "other",
                "Content-Length": str(4 * 1024 * 1024 + 1),
            },
            json=_PING,
        )
        assert rejected.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        candidate = await client.post("/mcp", headers=_HEADERS, json=_INIT)
        assert candidate.status_code == HTTPStatus.OK
        assert (
            await client.post("/mcp", headers=owner, json=_PING)
        ).status_code == HTTPStatus.NOT_FOUND

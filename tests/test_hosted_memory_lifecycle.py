"""Regression tests for hosted MCP memory retention and lifecycle fixes."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import threading
import time
from types import SimpleNamespace

import anyio
import httpx
from mcp.server.transport_security import TransportSecuritySettings
import pytest

from iwiki_mcp import server
from iwiki_mcp.engine import http_client, memory
from iwiki_mcp.http import AuthenticatedMCPMiddleware, ShieldedStatelessSessionManager
from iwiki_mcp.postgres.auth import AuthContext


def _stateless_app(monkeypatch, tool_fn, *, tool_name="mem_probe"):
    """Build an isolated IdleFastMCP stateless ASGI app with one probe tool."""
    probe_mcp = server.IdleFastMCP("mem-probe")
    probe_mcp.settings.json_response = True
    probe_mcp.settings.stateless_http = True
    probe_mcp.settings.transport_security = TransportSecuritySettings(
        allowed_hosts=["127.0.0.1:*"],
        allowed_origins=[],
    )
    probe_mcp.tool(name=tool_name)(tool_fn)
    app = probe_mcp.streamable_http_app()
    assert isinstance(probe_mcp._session_manager, ShieldedStatelessSessionManager)
    return app, probe_mcp


def _tool_call_body(req_id: int, name: str, arguments: dict) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def test_stateless_transport_cleans_up_on_cancellation(monkeypatch):
    async def slow_echo(payload: str = "") -> dict:
        await asyncio.sleep(0.08)
        return {"n": len(payload)}

    app, probe_mcp = _stateless_app(monkeypatch, slow_echo)
    headers = {"Accept": "application/json, text/event-stream"}
    async with probe_mcp.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            baseline_tasks = len(asyncio.all_tasks())
            for i in range(10):
                body = _tool_call_body(i + 1, "mem_probe", {"payload": "x" * 16384})
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(
                        client.post("/mcp", json=body, headers=headers),
                        timeout=0.01,
                    )
            await asyncio.sleep(0.15)
            assert len(asyncio.all_tasks()) <= baseline_tasks


async def test_stateless_transport_cleans_up_on_send_failure(monkeypatch):
    async def quick_echo() -> dict:
        return {"ok": True}

    app, probe_mcp = _stateless_app(monkeypatch, quick_echo)
    raw_body = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
        b'"params":{"name":"mem_probe","arguments":{}}}'
    )
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": [
            (b"host", b"127.0.0.1:8765"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
        ],
    }

    async with probe_mcp.session_manager.run():
        baseline_tasks = len(asyncio.all_tasks())
        for _ in range(10):
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return {"type": "http.disconnect"}

            async def failing_send(_message):
                raise RuntimeError("client disconnected during send")

            with pytest.raises(RuntimeError, match="client disconnected"):
                await app(scope, receive, failing_send)

        await asyncio.sleep(0.05)
        assert len(asyncio.all_tasks()) <= baseline_tasks


async def test_stateless_transport_prevents_queued_tool_execution_after_cancel(
    monkeypatch,
):
    limiter = anyio.CapacityLimiter(1)
    first_started = anyio.Event()
    release_first = anyio.Event()
    executed: list[int] = []

    async def gated_tool(item: int) -> dict:
        async with limiter:
            executed.append(item)
            if item == 1:
                first_started.set()
                await release_first.wait()
            return {"item": item}

    app, probe_mcp = _stateless_app(monkeypatch, gated_tool)
    headers = {"Accept": "application/json, text/event-stream"}

    async with probe_mcp.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            baseline_tasks = len(asyncio.all_tasks())
            first_task = asyncio.create_task(
                client.post(
                    "/mcp",
                    json=_tool_call_body(1, "mem_probe", {"item": 1}),
                    headers=headers,
                )
            )
            await first_started.wait()

            queued = [
                asyncio.create_task(
                    client.post(
                        "/mcp",
                        json=_tool_call_body(idx, "mem_probe", {"item": idx}),
                        headers=headers,
                    )
                )
                for idx in range(2, 7)
            ]
            await asyncio.sleep(0.05)
            for task in queued:
                task.cancel()
            await asyncio.gather(*queued, return_exceptions=True)

            release_first.set()
            first_response = await first_task
            assert first_response.status_code == 200
            await asyncio.sleep(0.05)

            assert executed == [1]
            assert len(asyncio.all_tasks()) <= baseline_tasks


async def test_middleware_releases_request_payload_before_tool_dispatch(tmp_path):
    observed_closure_types: list[type] = []
    observed_body_len = 0

    async def inner_app(scope, receive, send):
        nonlocal observed_body_len
        first = await receive()
        observed_body_len = len(first["body"])
        # After reading the replayed chunk, the closure must not hold parsed JSON
        # dicts or raw body bytes while tool execution runs.
        for cell in send.__closure__ or ():
            val = cell.cell_contents
            if isinstance(val, (dict, list, bytes, bytearray)):
                observed_closure_types.append(type(val))
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    class _AuthStore:
        def authenticate(self, token):
            assert token == "tok"
            return AuthContext(
                iwiki_id="wiki-1",
                token_id="tid-1",
                read_domains=("docs",),
                write_domains=("docs",),
                primary="docs",
            )

    config = SimpleNamespace(
        server=SimpleNamespace(allowed_origins=[]),
        storage=SimpleNamespace(
            host="localhost",
            port=5432,
            database="fixture",
            user="fixture",
            sslmode="disable",
            password="fixture",
        ),
        models=SimpleNamespace(
            embed_model="fixture",
            embed_dimensions=3,
            rerank_model="",
        ),
    )
    middleware = AuthenticatedMCPMiddleware(
        inner_app,
        config=config,
        auth_store=_AuthStore(),
        project_dir=str(tmp_path),
    )
    transport = httpx.ASGITransport(app=middleware)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8765"
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer tok"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "wiki_status",
                    "arguments": {"blob": "z" * 4096},
                },
            },
        )
    assert response.status_code == 200
    assert observed_body_len > 4096
    assert observed_closure_types == []


async def test_heavy_codegraph_limiter_serializes_concurrent_finalize(monkeypatch):
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()
    trim_calls: list[bool] = []

    def fake_finalize(session_id: str, require_session_binding: bool = False):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.06)
        with lock:
            in_flight -= 1
        return {"session_id": session_id, "ok": True}

    monkeypatch.setattr(server, "_HOSTED_POOL", object())
    monkeypatch.setattr(
        memory, "trim_native_heap", lambda *, force=False, **kw: trim_calls.append(force)
    )
    wrapped = server._threaded(
        fake_finalize,
        heavy_limiter=anyio.CapacityLimiter(1),
        force_trim=True,
    )
    results = await asyncio.gather(wrapped("s1"), wrapped("s2"))
    assert len(results) == 2
    assert max_in_flight == 1
    assert trim_calls == [True, True]


def test_wiki_code_refresh_links_uses_hosted_pool_connection_factory(monkeypatch):
    calls: list[dict] = []

    class _FakePool:
        @contextmanager
        def connection(self):
            yield object()

    class _FakePublisher:
        def refresh_wiki_links(self):
            return {"status": "ready"}

    def fake_create_publisher(binding, owner_id, settings, **kwargs):
        calls.append(kwargs)
        return _FakePublisher()

    fake_pool = _FakePool()
    fake_binding = server.base.PostgresBinding(
        host="localhost",
        port=5432,
        database="iwiki",
        user="runtime",
        sslmode="disable",
        password="secret",
        iwiki_id="wiki-1",
        read=("docs",),
        write=("docs",),
        primary="docs",
        project_dir=".",
        embed_model="m",
        embed_dimensions=3,
        rerank_model="",
    )
    auth = AuthContext(
        iwiki_id="wiki-1",
        token_id="tok-1",
        read_domains=("docs",),
        write_domains=("docs",),
        primary="docs",
    )
    monkeypatch.setattr(server, "_HOSTED_POOL", fake_pool)
    monkeypatch.setattr(server, "_resolved_binding", lambda: fake_binding)
    monkeypatch.setattr(server, "_request_auth_context", lambda: auth)
    monkeypatch.setattr(server, "_maybe_sweep_code_graph_cleanup", lambda: None)
    monkeypatch.setattr(
        server._codegraph_application,
        "create_postgres_publisher",
        fake_create_publisher,
    )

    result = server.wiki_code_refresh_links("docs")
    assert result == {"status": "ready"}
    assert len(calls) == 1
    assert calls[0]["connection_factory"] == fake_pool.connection


def test_shared_engine_http_client_reuses_client_and_respects_monkeypatch(monkeypatch):
    http_client.close_shared_client()
    created: list[object] = []

    class _FakeClient:
        def __init__(self, *, limits):
            self.limits = limits
            self.is_closed = False
            self.calls = 0
            created.append(self)

        def post(self, url, *, json, headers, timeout):
            self.calls += 1
            return httpx.Response(200, json={"calls": self.calls})

        def close(self):
            self.is_closed = True

    monkeypatch.setattr(http_client.httpx, "Client", _FakeClient)
    r1 = http_client.post("https://example.invalid/v1", json={}, headers={}, timeout=5.0)
    r2 = http_client.post("https://example.invalid/v1", json={}, headers={}, timeout=5.0)
    assert len(created) == 1
    assert r1.json() == {"calls": 1}
    assert r2.json() == {"calls": 2}

    monkeypatched_calls = 0

    def fake_post(url, *, json, headers, timeout):
        nonlocal monkeypatched_calls
        monkeypatched_calls += 1
        return httpx.Response(200, json={"patched": True})

    monkeypatch.setattr(httpx, "post", fake_post)
    r3 = http_client.post("https://example.invalid/v1", json={}, headers={}, timeout=5.0)
    assert monkeypatched_calls == 1
    assert r3.json() == {"patched": True}

    http_client.close_shared_client()
    assert created[0].is_closed is True


def test_trim_native_heap_throttles_and_respects_force(monkeypatch):
    calls: list[int] = []
    # Uptime < 30s must still allow the initial non-forced trim.
    now = [5.0]
    monkeypatch.setattr(memory, "_LAST_TRIM_MONOTONIC", None)
    monkeypatch.setattr(memory, "_LIBC_INITIALIZED", True)
    monkeypatch.setattr(memory, "_MALLOC_TRIM", lambda pad: calls.append(pad) or 1)
    monkeypatch.setattr(memory.time, "monotonic", lambda: now[0])

    assert memory.trim_native_heap(min_interval_seconds=30.0) is True
    assert calls == [0]

    # Within throttle interval: skipped unless forced.
    now[0] = 15.0
    assert memory.trim_native_heap(min_interval_seconds=30.0) is False
    assert calls == [0]

    assert memory.trim_native_heap(force=True, min_interval_seconds=30.0) is True
    assert calls == [0, 0]

    # After interval elapses: skipped non-blocking if another trim is active.
    now[0] = 50.0
    assert memory._EXEC_LOCK.acquire(blocking=False)
    try:
        assert memory.trim_native_heap(min_interval_seconds=30.0) is False
        assert calls == [0, 0]
    finally:
        memory._EXEC_LOCK.release()

    # Subsequent call runs since the skipped trim did not advance the timestamp.
    assert memory.trim_native_heap(min_interval_seconds=30.0) is True
    assert calls == [0, 0, 0]


async def test_stateless_transport_preserves_session_state_until_in_flight_worker_finishes(
    tmp_path,
):
    probe = server.IdleFastMCP("race-probe")
    probe.settings.json_response = True
    probe.settings.stateless_http = True
    probe.settings.transport_security = TransportSecuritySettings(
        allowed_hosts=["127.0.0.1:*"],
        allowed_origins=[],
    )
    started = threading.Event()
    proceed = threading.Event()
    observed: list[tuple[bool, bool, str | None]] = []

    def slow_sync_tool() -> dict:
        started.set()
        proceed.wait(timeout=2.0)
        state = server._SESSION_BINDING.get()
        ctx = server._AUTH_CONTEXT.get()
        observed.append(
            (
                ctx is not None,
                state is not None and state.auth_context() is not None,
                state.binding_source() if state is not None else None,
            )
        )
        return {"ok": True}

    probe.tool(name="slow_sync")(server._threaded(slow_sync_tool))

    class _AuthStore:
        def authenticate(self, token):
            assert token == "tok"
            return AuthContext(
                iwiki_id="w1",
                token_id="t1",
                read_domains=("d1",),
                write_domains=("d1",),
                primary="d1",
            )

    inner = probe.streamable_http_app()
    cfg = SimpleNamespace(
        server=SimpleNamespace(allowed_origins=[]),
        storage=SimpleNamespace(
            host="localhost",
            port=5432,
            database="fixture",
            user="fixture",
            sslmode="disable",
            password="fixture",
        ),
        models=SimpleNamespace(
            embed_model="fixture",
            embed_dimensions=3,
            rerank_model="",
        ),
    )
    app = AuthenticatedMCPMiddleware(
        inner, config=cfg, auth_store=_AuthStore(), project_dir=str(tmp_path)
    )
    async with probe.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            baseline_tasks = len(asyncio.all_tasks())
            headers = {
                "Authorization": "Bearer tok",
                "Accept": "application/json, text/event-stream",
            }
            req_task = asyncio.create_task(
                client.post(
                    "/mcp",
                    json=_tool_call_body(1, "slow_sync", {}),
                    headers=headers,
                )
            )
            while not started.is_set():
                await asyncio.sleep(0.01)

            req_task.cancel()
            await asyncio.sleep(0.05)
            # Middleware must keep the session lock held while the worker thread runs.
            assert not req_task.done()

            proceed.set()
            with pytest.raises(asyncio.CancelledError):
                await req_task
            await asyncio.sleep(0.02)
            assert observed == [(True, True, "token_default")]
            assert len(asyncio.all_tasks()) <= baseline_tasks

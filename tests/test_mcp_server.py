"""The MCP surface: bearer-key auth over HTTP, tool listing, and Outcome → tool-result mapping.

Two layers, neither needing Telegram, Mongo, Redis, an LLM or Garmin:
- tools run through the SDK's in-memory Client (no HTTP, so auth is skipped
  and current_user_id is patched);
- auth runs the real Streamable HTTP app in-process over an ASGI transport.
"""

import contextlib

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

import mcp_server
import workout_service
from prefs import DEFAULTS
from rate_limiter import RateLimitExceeded
from workout_service import Failure, FailureCode, Success

UID = 42
WORKOUT = {"name": "6x400", "steps": []}


@pytest.fixture
def env(monkeypatch):
    """A signed-in, Garmin-linked user 42 with uploads enabled; quota unlimited."""
    store = {UID: {"telegram_id": UID, "garmin_auth": "tok", "prefs": {"add_warmup": True}}}
    state = {"consumed": 0, "refunded": 0}

    async def fake_get_user(uid):
        return store.get(uid)

    async def fake_consume(uid):
        state["consumed"] += 1
        return "receipt"

    async def fake_refund(uid, receipt):
        state["refunded"] += 1

    monkeypatch.setattr(mcp_server, "current_user_id", lambda: UID)
    monkeypatch.setattr(mcp_server, "ALLOW_UPLOAD", True)
    monkeypatch.setattr(mcp_server.user, "get_user", fake_get_user)
    monkeypatch.setattr(mcp_server.rate_limiter, "consume", fake_consume)
    monkeypatch.setattr(mcp_server.rate_limiter, "refund", fake_refund)
    return store, state


def _text(result) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


@pytest.mark.asyncio
async def test_lists_tools_with_read_only_hints():
    async with Client(mcp_server.mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) == {"whoami", "get_usage", "preview_workout", "create_workout"}
    assert tools["whoami"].annotations.read_only_hint is True
    assert tools["create_workout"].annotations.read_only_hint is False


@pytest.mark.asyncio
async def test_whoami(env):
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("whoami", {})
    assert not r.is_error
    assert r.structured_content["telegram_id"] == UID
    assert r.structured_content["garmin_linked"] is True
    assert r.structured_content["prefs"] == DEFAULTS | {"add_warmup": True}


@pytest.mark.asyncio
async def test_create_workout_success(env, monkeypatch):
    async def fake_process(uid, data, text, **_):
        assert (uid, text) == (UID, "6x400")
        return Success(workout_id="123", processing_ms=1500.4)

    monkeypatch.setattr(workout_service, "process_workout", fake_process)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("create_workout", {"plan_text": "6x400"})
    assert not r.is_error
    assert r.structured_content["workout_id"] == "123"
    assert r.structured_content["url"].endswith("/workout/123?workoutType=running")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", list(FailureCode))
async def test_every_failure_code_is_a_tool_error_naming_it(env, monkeypatch, code):
    exc = RateLimitExceeded("hourly", 10, 60) if code is FailureCode.RATE_LIMITED else None

    async def fake_process(*_, **__):
        return Failure(code, rate_limit=exc)

    monkeypatch.setattr(workout_service, "process_workout", fake_process)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("create_workout", {"plan_text": "x"})
    assert r.is_error
    assert f"{code.value}:" in _text(r)


@pytest.mark.asyncio
async def test_create_refuses_when_uploads_disabled(env, monkeypatch):
    monkeypatch.setattr(mcp_server, "ALLOW_UPLOAD", False)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("create_workout", {"plan_text": "6x400"})
    assert r.is_error and "preview_workout" in _text(r)


@pytest.mark.asyncio
async def test_create_requires_garmin_link(env):
    store, _ = env
    del store[UID]["garmin_auth"]
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("create_workout", {"plan_text": "6x400"})
    assert r.is_error and "@HeyGarminBot" in _text(r)


@pytest.mark.asyncio
async def test_preview_applies_prefs_and_consumes_quota(env, monkeypatch):
    _, state = env
    seen = {}

    async def fake_parse(text):
        return dict(WORKOUT)

    def fake_apply(workout, user_prefs):
        seen["prefs"] = user_prefs
        return workout | {"applied": True}

    monkeypatch.setattr(mcp_server, "parse_plan", fake_parse)
    monkeypatch.setattr(mcp_server.prefs, "apply", fake_apply)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("preview_workout", {"plan_text": "6x400"})
    assert not r.is_error
    assert r.structured_content == {"workout": WORKOUT | {"applied": True}, "uploaded": False}
    assert seen["prefs"]["add_warmup"] is True
    assert state == {"consumed": 1, "refunded": 0}


@pytest.mark.asyncio
async def test_preview_refunds_when_nothing_was_billed(env, monkeypatch):
    _, state = env

    async def busy(text):
        raise mcp_server.LLMBusy()

    monkeypatch.setattr(mcp_server, "parse_plan", busy)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("preview_workout", {"plan_text": "6x400"})
    assert r.is_error and "llm_busy:" in _text(r)
    assert state == {"consumed": 1, "refunded": 1}
    assert UID not in mcp_server._inflight  # lock released on the error path


# --- HTTP auth: the real Streamable HTTP app, in-process ---------------------


@contextlib.asynccontextmanager
async def http_app(monkeypatch):
    """The real Streamable HTTP app with its lifespan running. A context manager,
    not a fixture: anyio cancel scopes must exit in the task that entered them."""
    monkeypatch.setattr(mcp_server.mcp, "_token_verifier", mcp_server.DevKeyVerifier({"good": UID}))
    app = mcp_server.mcp.streamable_http_app(stateless_http=True, json_response=True)
    async with app.router.lifespan_context(app):
        yield app


def _http(app, headers=None) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:8000", headers=headers
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [None, {"Authorization": "Bearer wrong"}])
async def test_http_rejects_missing_or_bad_key(monkeypatch, headers):
    async with http_app(monkeypatch) as app, _http(app, headers) as h:
        r = await h.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_http_good_key_resolves_to_telegram_id(monkeypatch):
    async def fake_get_user(uid):
        return {"telegram_id": uid}

    monkeypatch.setattr(mcp_server.user, "get_user", fake_get_user)
    async with http_app(monkeypatch) as app, _http(app, {"Authorization": "Bearer good"}) as h:
        async with Client(streamable_http_client("http://127.0.0.1:8000/mcp", http_client=h)) as c:
            r = await c.call_tool("whoami", {})
    assert not r.is_error, r
    assert r.structured_content["telegram_id"] == UID

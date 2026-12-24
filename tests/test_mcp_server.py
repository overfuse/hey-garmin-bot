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
    state = {"consumed": 0, "refunded": 0, "logs": []}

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
    async def fake_log(**kwargs):
        state["logs"].append(kwargs)

    monkeypatch.setattr(workout_service, "JEV_ENABLED", False)
    monkeypatch.setattr(workout_service, "consume", fake_consume)
    monkeypatch.setattr(workout_service, "refund", fake_refund)
    monkeypatch.setattr(workout_service, "log_workout_request", fake_log)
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

    monkeypatch.setattr(workout_service, "parse_plan", fake_parse)
    monkeypatch.setattr(workout_service.prefs, "apply", fake_apply)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("preview_workout", {"plan_text": "6x400"})
    assert not r.is_error
    assert r.structured_content == {"workout": WORKOUT | {"applied": True}, "uploaded": False}
    assert seen["prefs"]["add_warmup"] is True
    assert (state["consumed"], state["refunded"]) == (1, 0)
    assert [(e["preview"], e["workout_json"]) for e in state["logs"]] == [(True, WORKOUT | {"applied": True})]


@pytest.mark.asyncio
async def test_preview_refunds_when_nothing_was_billed(env, monkeypatch):
    _, state = env

    async def busy(text):
        raise workout_service.LLMBusy()

    monkeypatch.setattr(workout_service, "parse_plan", busy)
    async with Client(mcp_server.mcp) as c:
        r = await c.call_tool("preview_workout", {"plan_text": "6x400"})
    assert r.is_error and "llm_busy:" in _text(r)
    assert (state["consumed"], state["refunded"]) == (1, 1)
    assert UID not in mcp_server._inflight  # lock released on the error path


# --- HTTP auth: the real Streamable HTTP app, in-process ---------------------


async def _no_db_keys(key):
    return None


@contextlib.asynccontextmanager
async def http_app(monkeypatch, security=None):
    """The real Streamable HTTP app with its lifespan running. A context manager,
    not a fixture: anyio cancel scopes must exit in the task that entered them."""
    monkeypatch.setattr(mcp_server.mcp, "_token_verifier", mcp_server.KeyVerifier({"good": UID}, lookup=_no_db_keys))
    app = mcp_server.mcp.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    async with app.router.lifespan_context(app):
        yield app


def _http(app, headers=None, base_url="http://127.0.0.1:8000") -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=base_url, headers=headers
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


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.mark.asyncio
async def test_healthz_needs_no_key(monkeypatch):
    async with http_app(monkeypatch) as app, _http(app) as h:
        r = await h.get("/healthz")
    assert (r.status_code, r.text) == (200, "ok")


# --- Deploy config: Host allow-list off localhost ------------------------------


def test_transport_security_localhost_defers_to_sdk():
    assert mcp_server.transport_security("127.0.0.1", "") is None


def test_transport_security_requires_public_url_off_localhost():
    with pytest.raises(RuntimeError, match="MCP_PUBLIC_URL"):
        mcp_server.transport_security("0.0.0.0", "")
    with pytest.raises(RuntimeError, match="not an http"):
        mcp_server.transport_security("0.0.0.0", "mcp.example.com")


def test_transport_security_pins_public_domain():
    sec = mcp_server.transport_security("0.0.0.0", "https://mcp.example.com")
    assert sec.enable_dns_rebinding_protection
    assert "mcp.example.com" in sec.allowed_hosts
    assert sec.allowed_origins == ["https://mcp.example.com"]


@pytest.mark.asyncio
async def test_public_domain_accepted_other_hosts_rejected(monkeypatch):
    sec = mcp_server.transport_security("0.0.0.0", "https://mcp.example.com")
    good = {"Authorization": "Bearer good"}
    async with http_app(monkeypatch, sec) as app:
        async with _http(app, good, base_url="https://mcp.example.com") as h:
            ok = await h.post("/mcp", json=LIST, headers=ACCEPT)
            health = await h.get("/healthz")
        async with _http(app, good, base_url="https://evil.example.net") as h:
            bad = await h.post("/mcp", json=LIST, headers=ACCEPT)
        # Railway's deploy healthcheck arrives as healthcheck.railway.app: /healthz
        # must stay outside the allow-list or every deploy fails its check.
        async with _http(app, base_url="http://healthcheck.railway.app") as h:
            railway_check = await h.get("/healthz")
    assert ok.status_code == 200
    assert health.status_code == 200
    assert railway_check.status_code == 200
    assert bad.status_code == 421  # Misdirected Request: Host not on the allow-list


# --- KeyVerifier: dev keys, then Mongo-issued keys -----------------------------


@pytest.mark.asyncio
async def test_verifier_resolves_issued_key_to_telegram_id():
    async def lookup(key):
        return 777 if key == "hgb_issued" else None

    v = mcp_server.KeyVerifier({"dev": UID}, lookup=lookup)
    assert (await v.verify_token("dev")).subject == str(UID)
    assert (await v.verify_token("hgb_issued")).subject == "777"
    assert await v.verify_token("hgb_unknown") is None


@pytest.mark.asyncio
async def test_verifier_rejects_when_key_store_is_down():
    async def broken(key):
        raise ConnectionError("mongo down")

    v = mcp_server.KeyVerifier({}, lookup=broken)
    assert await v.verify_token("hgb_anything") is None

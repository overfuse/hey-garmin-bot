"""Browser sign-in for MCP clients, end to end: the real app and SDK endpoints over ASGI,
a real mongod (the store leans on Mongo's atomic operators, which a fake would only
pretend to check), and Telegram's login played by a mock transport with its own key.

Skipped where mongod isn't installed.
"""

import base64
import contextlib
import hashlib
import json
import re
import shutil
import socket
import subprocess
import time
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
import motor.motor_asyncio
import pymongo
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.mcpserver import MCPServer

import bot
import mcp_oauth
import mcp_oauth_store as store
import mcp_server

pytestmark = pytest.mark.skipif(shutil.which("mongod") is None, reason="needs mongod")

BASE = "https://mcp.example.com"
UID, OTHER = 42, 43
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
FORGED = rsa.generate_private_key(public_exponent=65537, key_size=2048)
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
RPC = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def mongod(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        ["mongod", "--dbpath", str(tmp_path_factory.mktemp("db")), "--port", str(port), "--bind_ip", "127.0.0.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    uri = f"mongodb://127.0.0.1:{port}"
    try:
        pymongo.MongoClient(uri, serverSelectionTimeoutMS=20000).admin.command("ping")
        yield uri
    finally:
        proc.terminate()
        proc.wait(10)


@pytest.fixture
def env(mongod, monkeypatch):
    client = motor.motor_asyncio.AsyncIOMotorClient(mongod)
    db = client[f"t{time.time_ns()}"]
    for name in ("clients", "pending", "codes", "grants"):
        monkeypatch.setattr(store, f"{name}_col", db[name])

    users = {uid: {"telegram_id": uid, "garmin_auth": "tok", "state": bot.AUTHORIZED} for uid in (UID, OTHER)}
    events = []

    async def get_user(uid):
        return users.get(uid)

    async def log(uid, event, outcome="ok", detail=None):
        events.append((uid, event, detail))

    monkeypatch.setattr(mcp_oauth.user, "get_user", get_user)
    monkeypatch.setattr(mcp_oauth, "log_auth_event", log)
    monkeypatch.setattr(bot, "get_user", get_user)
    monkeypatch.setattr(bot, "log_auth_event", log)
    yield SimpleNamespace(users=users, events=events, claims={}, signer=KEY, token_requests=[])
    client.close()


def telegram(env):
    """Telegram's token and JWKS endpoints."""

    def handle(request):
        if request.url.path.endswith("jwks.json"):
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            return httpx2.Response(200, json={"keys": [jwk | {"kid": "k1", "alg": "RS256", "use": "sig"}]})
        env.token_requests.append(parse_qs(request.content.decode()))
        now = int(time.time())
        claims = {"iss": "https://oauth.telegram.org", "aud": "111", "sub": "999", "id": UID,
                  "name": "Andrey", "iat": now, "exp": now + 600} | env.claims
        claims = {k: v for k, v in claims.items() if v is not None}
        token = jwt.encode(claims, env.signer, algorithm="RS256", headers={"kid": "k1"})
        return httpx2.Response(200, json={"id_token": token, "access_token": "x", "token_type": "Bearer"})

    return httpx2.MockTransport(handle)


@contextlib.asynccontextmanager
async def serve(env):
    kwargs, sign_in = mcp_server.build_auth(BASE, {}, "111", "s3cret")
    sign_in.telegram._transport = telegram(env)
    server = MCPServer(name="t", **kwargs)
    for path, methods, handler in sign_in.routes:
        server.custom_route(path, methods=methods)(handler)
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=mcp_server.transport_security("0.0.0.0", BASE)
    )
    async with app.router.lifespan_context(app):
        yield lambda: httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE)


async def register(http, **over):
    body = {"client_name": "Claude", "redirect_uris": ["https://claude.ai/cb"],
            "token_endpoint_auth_method": "none"} | over
    return await http.post("/register", json=body)


async def open_sign_in(browser, client_id, redirect_uri="https://claude.ai/cb", **over):
    """/authorize → /oauth/start; returns the URL Telegram's login is opened at."""
    r = await browser.get("/authorize", params={
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "state": "st",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": f"{BASE}/mcp"} | over)
    assert r.status_code == 302, r.text
    return r.headers["location"]


async def to_consent(browser, client_id, **kw):
    r = await browser.get(await open_sign_in(browser, client_id, **kw))
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.headers["location"].startswith("https://oauth.telegram.org/auth?")
    r = await browser.get("/oauth/callback", params={"code": "tg", "state": q["state"][0]})
    assert r.status_code == 303, r.text
    return await browser.get(r.headers["location"])


def fields(page):
    return dict(re.findall(r'name="(s|csrf)" value="([^"]+)"', page.text))


async def decide(browser, page, decision="allow"):
    return await browser.post("/oauth/consent", data=fields(page) | {"decision": decision})


async def exchange(http, client_id, code, **over):
    return await http.post("/token", data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": "https://claude.ai/cb", "code_verifier": VERIFIER} | over)


async def refresh(http, client_id, token):
    return await http.post("/token", data={
        "grant_type": "refresh_token", "client_id": client_id, "refresh_token": token})


async def get_code(http, client_id):
    r = await decide(http, await to_consent(http, client_id))
    assert r.status_code == 303, r.text
    return parse_qs(urlsplit(r.headers["location"]).query)["code"][0]


async def connect(http):
    client_id = (await register(http)).json()["client_id"]
    r = await exchange(http, client_id, await get_code(http, client_id))
    assert r.status_code == 200, r.text
    return client_id, r.json()


async def call(http, token):
    return (await http.post("/mcp", json=RPC, headers=ACCEPT | {"Authorization": f"Bearer {token}"})).status_code


# --- the flow --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discovery_leads_from_401_to_the_endpoints(env):
    async with serve(env) as new, new() as http:
        r = await http.post("/mcp", json=RPC, headers=ACCEPT)
        assert r.status_code == 401
        url = re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"])[1]
        prm = (await http.get(url)).json()
        assert prm["resource"] == f"{BASE}/mcp"
        assert prm["authorization_servers"] == [BASE]
        meta = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert meta["issuer"] == BASE and meta["registration_endpoint"] == f"{BASE}/register"
        assert meta["code_challenge_methods_supported"] == ["S256"]


@pytest.mark.asyncio
async def test_sign_in_allow_and_call(env):
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        page = await to_consent(http, client_id)
        assert page.status_code == 200
        assert "Claude" in page.text and "claude.ai" in page.text and "Andrey" in page.text
        assert page.headers["x-frame-options"] == "DENY"
        r = await decide(http, page)
        back = urlsplit(r.headers["location"])
        assert (back.netloc, back.path, parse_qs(back.query)["state"]) == ("claude.ai", "/cb", ["st"])
        r = await exchange(http, client_id, parse_qs(back.query)["code"][0])
        tokens = r.json()
        assert tokens["expires_in"] == 3600
        assert await call(http, tokens["access_token"]) == 200
        found = await mcp_server.KeyVerifier({}, find_grant=store.find_by_access).verify_token(tokens["access_token"])
        assert found.subject == str(UID)
        assert (UID, "mcp_app_connect", "Claude") in env.events
        # PKCE towards Telegram too
        assert env.token_requests[0]["code_verifier"]
        stored = str([d async for d in store.grants_col.find()])
        assert tokens["access_token"] not in stored and tokens["refresh_token"] not in stored


@pytest.mark.asyncio
async def test_deny_returns_access_denied_and_grants_nothing(env):
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        r = await decide(http, await to_consent(http, client_id), "deny")
        assert parse_qs(urlsplit(r.headers["location"]).query) == {"error": ["access_denied"], "state": ["st"]}
        assert await store.codes_col.count_documents({}) == 0


@pytest.mark.asyncio
async def test_no_garmin_login_gets_no_allow_button(env):
    env.users[UID].pop("garmin_auth")
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        page = await to_consent(http, client_id)
        assert page.status_code == 403 and "csrf" not in page.text
        env.users[UID]["garmin_auth"] = "tok"  # logs in through the bot, then reloads
        assert "csrf" in (await http.get(str(page.url))).text


# --- attacks -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sign_in_is_bound_to_the_browser_that_started_it(env):
    async with serve(env) as new, new() as attacker, new() as victim:
        client_id = (await register(attacker)).json()["client_id"]
        start = await open_sign_in(attacker, client_id)
        r = await attacker.get(start)
        state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
        assert (await victim.get(start)).status_code == 400
        assert (await victim.get("/oauth/callback", params={"code": "c", "state": state})).status_code == 400
        page = await attacker.get("/oauth/callback", params={"code": "c", "state": state}, follow_redirects=True)
        assert (await victim.get(str(page.url))).status_code == 400
        assert (await decide(victim, page)).status_code == 400


@pytest.mark.asyncio
async def test_consent_needs_the_csrf_token_and_counts_once(env):
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        page = await to_consent(http, client_id)
        bad = await http.post("/oauth/consent", data={"s": fields(page)["s"], "csrf": "x", "decision": "allow"})
        assert bad.status_code == 400
        assert (await decide(http, page)).status_code == 303
        assert (await decide(http, page)).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims", [{"aud": "222"}, {"iss": "https://evil.example"}, {"exp": 1}, {"id": None}, {"id": "abc"}, "forged"]
)
async def test_bad_telegram_tokens_are_refused(env, claims):
    if claims == "forged":
        env.signer = FORGED
    else:
        env.claims = claims
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        r = await http.get(await open_sign_in(http, client_id))
        state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
        r = await http.get("/oauth/callback", params={"code": "c", "state": state})
        assert r.status_code == 502
        assert await store.pending_col.count_documents({"telegram_id": {"$ne": None}}) == 0


@pytest.mark.asyncio
async def test_code_is_single_use_and_bound_to_client_and_pkce(env):
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        other = (await register(http)).json()["client_id"]
        code = await get_code(http, client_id)
        assert (await exchange(http, other, code)).json()["error"] == "invalid_grant"
        assert (await exchange(http, client_id, code, code_verifier="w" * 64)).json()["error"] == "invalid_grant"
        assert (await exchange(http, client_id, code)).status_code == 200
        assert (await exchange(http, client_id, code)).json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_registration_refuses_dangerous_redirects(env):
    async with serve(env) as new, new() as http:
        for uri in ("http://evil.example/cb", "javascript:alert(1)", "data:text/html,x", "https://a@b.example/"):
            r = await register(http, redirect_uris=[uri])
            assert (r.status_code, r.json()["error"]) == (400, "invalid_redirect_uri"), uri
        assert (await register(http, client_name="x" * 9000)).status_code == 400
        for uri in ("http://localhost:3118/callback", "http://127.0.0.1/cb", "cursor://anysphere/cb"):
            assert (await register(http, redirect_uris=[uri])).status_code == 201, uri


@pytest.mark.asyncio
async def test_unregistered_redirect_is_never_followed_but_loopback_ports_vary(env):
    async with serve(env) as new, new() as http:
        client_id = (await register(http, redirect_uris=["http://localhost:1111/callback"])).json()["client_id"]
        assert "/oauth/start" in await open_sign_in(http, client_id, "http://localhost:2222/callback")
        for uri in ("http://localhost:1111/other", "https://evil.example/cb", "http://127.0.0.1:1111/callback"):
            r = await http.get("/authorize", params={
                "client_id": client_id, "redirect_uri": uri, "response_type": "code",
                "code_challenge": CHALLENGE, "code_challenge_method": "S256"})
            assert r.status_code == 400, uri


@pytest.mark.asyncio
async def test_other_resource_is_refused(env):
    async with serve(env) as new, new() as http:
        client_id = (await register(http)).json()["client_id"]
        assert "error=invalid_target" in await open_sign_in(http, client_id, resource="https://other.example/mcp")


@pytest.mark.asyncio
async def test_client_name_is_escaped_and_stripped(env):
    async with serve(env) as new, new() as http:
        name = "<script>x</script>\u202e[Claude](http://x) & co"
        client_id = (await register(http, client_name=name)).json()["client_id"]
        page = await to_consent(http, client_id)
        assert "<script" not in page.text and "\u202e" not in page.text and "&amp; co" in page.text


# --- token lifetime ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_rotates_and_late_reuse_disconnects(env, monkeypatch):
    async with serve(env) as new, new() as http:
        client_id, first = await connect(http)
        second = (await refresh(http, client_id, first["refresh_token"])).json()
        assert second["refresh_token"] != first["refresh_token"]
        assert await call(http, second["access_token"]) == 200
        # A retry right away (lost response, parallel process) works...
        retry = await refresh(http, client_id, first["refresh_token"])
        assert retry.status_code == 200
        assert (await refresh(http, client_id, second["refresh_token"])).status_code == 200
        # ...but a used token turning up later means it leaked.
        now = store._now()
        monkeypatch.setattr(store, "_now", lambda: now + timedelta(minutes=5))
        assert (await refresh(http, client_id, first["refresh_token"])).json()["error"] == "invalid_grant"
        assert await call(http, second["access_token"]) == 401
        assert (await refresh(http, client_id, retry.json()["refresh_token"])).status_code == 400


@pytest.mark.asyncio
async def test_refresh_token_is_bound_to_its_client(env):
    async with serve(env) as new, new() as http:
        _, tokens = await connect(http)
        other = (await register(http)).json()["client_id"]
        assert (await refresh(http, other, tokens["refresh_token"])).json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_expiry(env, monkeypatch):
    async with serve(env) as new, new() as http:
        client_id, tokens = await connect(http)
        now = store._now()
        monkeypatch.setattr(store, "_now", lambda: now + timedelta(minutes=61))
        assert await call(http, tokens["access_token"]) == 401
        monkeypatch.setattr(store, "_now", lambda: now + timedelta(days=91))
        assert (await refresh(http, client_id, tokens["refresh_token"])).status_code == 400


@pytest.mark.asyncio
async def test_tokens_are_refused_when_oauth_is_off(env):
    async with serve(env) as new, new() as http:
        _, tokens = await connect(http)
    assert await mcp_server.KeyVerifier({}).verify_token(tokens["access_token"]) is None


# --- disconnecting in the bot ----------------------------------------------------------


class Message:
    def __init__(self, uid, command):
        self.from_user, self.command, self.sent = SimpleNamespace(id=uid), command, []

    async def reply(self, text, reply_markup=None):
        self.sent.append((text, reply_markup))

    edit_text = reply


def press(uid, data):
    async def answer(*_):
        pass

    return SimpleNamespace(from_user=SimpleNamespace(id=uid), answer=answer, message=Message(uid, []),
                           matches=[re.match(r"^mcpx:([0-9a-f]{16})$", data)])


@pytest.mark.asyncio
async def test_bot_lists_and_disconnects_one_app(env, monkeypatch):
    monkeypatch.setattr(bot, "MCP_OAUTH_ENABLED", True)
    monkeypatch.setattr(bot, "MCP_PUBLIC_URL", BASE)
    async with serve(env) as new, new() as http:
        _, a = await connect(http)
        _, b = await connect(http)
        msg = Message(UID, ["mcp"])
        await bot.mcp_handler(None, msg)
        text, markup = msg.sent[0]
        assert f"{BASE}/mcp" in text and "hgb_" not in text
        buttons = [row[0].callback_data for row in markup.inline_keyboard]
        assert len(buttons) == 2
        await bot.mcp_disconnect(None, press(OTHER, buttons[0]))  # someone else's button
        assert await call(http, a["access_token"]) == 200
        query = press(UID, buttons[0])
        await bot.mcp_disconnect(None, query)
        assert await call(http, a["access_token"]) == 401
        assert await call(http, b["access_token"]) == 200
        assert len(query.message.sent[0][1].inline_keyboard) == 1


@pytest.mark.asyncio
async def test_logout_disconnects_apps_and_voids_codes(env, monkeypatch):
    async def noop(uid):
        return False

    monkeypatch.setattr(bot, "delete_user", noop)
    monkeypatch.setattr(bot.mcp_keys, "revoke", noop)
    async with serve(env) as new, new() as http:
        client_id, tokens = await connect(http)
        code = await get_code(http, client_id)
        await bot.logout_handler(None, Message(UID, ["logout"]))
        assert await call(http, tokens["access_token"]) == 401
        assert (await refresh(http, client_id, tokens["refresh_token"])).status_code == 400
        assert (await exchange(http, client_id, code)).json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_indexes_are_created(env):
    await store.create_indexes()
    assert "expires_at_1" in await store.grants_col.index_information()


def test_half_configured_login_refuses_to_start():
    with pytest.raises(RuntimeError, match="TELEGRAM_OIDC"):
        mcp_server.build_auth(BASE, {}, "111", "")

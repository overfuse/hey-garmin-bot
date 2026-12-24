"""MCP server: the workout pipeline as tools for Grok Bot, Claude and other MCP clients.

PROTOTYPE (MCP.md, phases 0-1). A second front-end beside bot.py over the same
core: workout_service.process_workout owns quota → parse → upload → refresh,
this module only maps MCP calls in and typed Outcomes out. Garmin login stays
in Telegram — no Garmin password ever passes through here.

Auth is a bearer credential that resolves to a telegram_id. Either an OAuth token
from the browser sign-in (mcp_oauth.py; on when TELEGRAM_OIDC_CLIENT_ID and
TELEGRAM_OIDC_CLIENT_SECRET are set), or a key from the bot's /mcp command
(mcp_keys.py: hashed, one per user, in Mongo). MCP_DEV_KEYS="key1:telegram_id,..."
adds static keys checked first, for local runs without issuing a key.

Two ways in: free text (preview_workout / create_workout, parsed by our LLM) and
JSON the client model structured itself (*_from_json, no LLM; the schema is
workout_input.py).

Uploads are OFF unless MCP_ALLOW_UPLOAD=1: the create tools refuse and the
previews are the tools to try. A text preview still makes a billable LLM call,
so it consumes quota like a real request; a JSON preview is free.

Run locally (needs Mongo: docker compose up -d mongo):
    RATE_LIMIT_DISABLED=1 MCP_DEV_KEYS=devkey:42 uv run python mcp_server.py
"""

import asyncio
import hmac
import os
from datetime import timezone
from typing import Any, TypedDict
from urllib.parse import urlsplit

from dotenv import load_dotenv

# Before the project imports: several modules read env at import time.
load_dotenv()

from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.auth.provider import AccessToken  # noqa: E402
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp_types import ToolAnnotations  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402

import mcp_keys  # noqa: E402
import mcp_oauth  # noqa: E402
import mcp_oauth_store  # noqa: E402
import prefs  # noqa: E402
import rate_limiter  # noqa: E402
import token_crypto  # noqa: E402
import user  # noqa: E402
import workout_service  # noqa: E402
from garmin import workout_url  # noqa: E402
from rate_limiter import RateLimiterUnavailable  # noqa: E402
from workout_input import WorkoutInput  # noqa: E402
from workout_service import Failure, FailureCode  # noqa: E402

HOST = os.getenv("MCP_HOST", "127.0.0.1")
# PORT is what Railway injects and routes its domain to; MCP_PORT overrides locally.
PORT = int(os.getenv("MCP_PORT") or os.getenv("PORT") or "8000")
# Public URL of this server (https://<domain>, no path). Required off-localhost:
# it is the Host allow-list below and the OAuth resource id in metadata.
PUBLIC_URL = os.getenv("MCP_PUBLIC_URL", "")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
ALLOW_UPLOAD = os.getenv("MCP_ALLOW_UPLOAD", "") == "1"
# Mongo calls are bounded so a missing local Mongo fails a tool call fast
# instead of hanging on motor's 30s server selection.
DB_TIMEOUT_S = 5.0


def transport_security(host: str, public_url: str) -> TransportSecuritySettings | None:
    """Host/Origin allow-list (DNS-rebinding protection) for the bind address.

    The SDK enables it by itself only when bound to localhost; on 0.0.0.0 it
    would be off and any Host header accepted. Off-localhost we pin it to the
    public domain, and refuse to start without one — the same fail-closed
    policy as REDIS_URL and TOKEN_ENC_KEY. MCP clients (Grok, Claude) call
    server-side and send no Origin, which the SDK allows.
    """
    if host in _LOCAL_HOSTS:
        return None  # the SDK's own localhost allow-list
    if not public_url:
        raise RuntimeError(
            f"MCP_PUBLIC_URL is required when MCP_HOST={host!r} (e.g. https://<domain>); "
            "it is the Host allow-list for DNS-rebinding protection."
        )
    parts = urlsplit(public_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RuntimeError(f"MCP_PUBLIC_URL {public_url!r} is not an http(s) URL")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[parts.netloc, f"{parts.hostname}:*"],
        allowed_origins=[f"{parts.scheme}://{parts.netloc}"],
    )


def _parse_dev_keys(raw: str) -> dict[str, int]:
    keys: dict[str, int] = {}
    for pair in filter(None, (p.strip() for p in raw.split(","))):
        key, _, tid = pair.rpartition(":")
        if not key or not tid.isdigit():
            raise ValueError(f"MCP_DEV_KEYS entry {pair!r} is not key:telegram_id")
        keys[key] = int(tid)
    return keys


class KeyVerifier:
    """Bearer credential → telegram_id: static dev keys, then OAuth tokens and /mcp keys in Mongo."""

    def __init__(self, dev_keys: dict[str, int], lookup=mcp_keys.lookup, find_grant=None):
        self._dev_keys = dev_keys
        self._lookup = lookup
        self._find_grant = find_grant  # None: OAuth is off, its tokens are refused

    async def verify_token(self, token: str) -> AccessToken | None:
        # Compare against every dev key so timing doesn't reveal which one is close.
        match = None
        for key, tid in self._dev_keys.items():
            if hmac.compare_digest(key.encode(), token.encode()):
                match = tid
        if match is None and token.startswith(mcp_oauth_store.ACCESS_PREFIX):
            return await self._verify_oauth(token)
        if match is None:
            try:
                match = await asyncio.wait_for(self._lookup(token), DB_TIMEOUT_S)
            except Exception as e:
                # The client sees a 401 either way; the log tells an outage
                # apart from a bad key.
                print(f"[mcp auth] key lookup failed: {type(e).__name__}: {e}", flush=True)
                return None
        if match is None:
            return None
        return AccessToken(token=token, client_id="api-key", scopes=[], subject=str(match))

    async def _verify_oauth(self, token: str) -> AccessToken | None:
        if self._find_grant is None:
            return None
        try:
            found = await asyncio.wait_for(self._find_grant(token), DB_TIMEOUT_S)
        except Exception as e:
            print(f"[mcp auth] token lookup failed: {type(e).__name__}: {e}", flush=True)
            return None
        if found is None:
            return None
        grant, expires_at = found
        return AccessToken(
            token=token,
            client_id=grant["client_id"],
            scopes=grant["scopes"],
            expires_at=int(expires_at.replace(tzinfo=timezone.utc).timestamp()),
            subject=str(grant["telegram_id"]),
        )


def build_auth(base_url: str, dev_keys: dict[str, int], client_id: str, client_secret: str):
    """(MCPServer auth kwargs, sign-in pages or None). OAuth is on when Telegram login is configured."""
    if bool(client_id) != bool(client_secret):
        raise RuntimeError("Set both TELEGRAM_OIDC_CLIENT_ID and TELEGRAM_OIDC_CLIENT_SECRET, or neither.")
    base_url = base_url.rstrip("/")
    if not client_id:
        # Keys only. issuer_url is a required field; nothing is served at it.
        settings = AuthSettings(issuer_url=base_url, resource_server_url=None)
        return {"token_verifier": KeyVerifier(dev_keys), "auth": settings}, None
    resource_url = f"{base_url}/mcp"
    verifier = KeyVerifier(dev_keys, find_grant=mcp_oauth_store.find_by_access)
    settings = AuthSettings(
        issuer_url=base_url,
        resource_server_url=resource_url,
        # Tokens are opaque and come from our own store, so each is for this server.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    provider = mcp_oauth.Provider(base_url, resource_url, verifier.verify_token)
    telegram = mcp_oauth.TelegramLogin(client_id, client_secret, base_url + mcp_oauth.CALLBACK_PATH)
    return {"auth_server_provider": provider, "auth": settings}, mcp_oauth.SignIn(base_url, telegram)


def current_user_id() -> int:
    """telegram_id of the caller. Tests monkeypatch this (in-memory clients skip HTTP auth)."""
    tok = get_access_token()
    if tok is None or tok.subject is None:
        raise ToolError("unauthenticated")
    return int(tok.subject)


async def _load_user(uid: int) -> dict | None:
    try:
        return await asyncio.wait_for(user.get_user(uid), DB_TIMEOUT_S)
    except Exception as e:
        raise ToolError(f"user store unavailable ({type(e).__name__}); try again later") from e


# What the model should do next, per failure. English on purpose: the client
# model words the reply in the user's language.
_FAILURE_HINT: dict[FailureCode, str] = {
    FailureCode.RATE_LIMITED: "The user is over their workout quota.",
    FailureCode.LIMITER_DOWN: "Temporary server problem; try again later.",
    FailureCode.LLM_BUSY: "Server busy; retry in a minute. No quota was used.",
    FailureCode.CONFIG_ERROR: "Server misconfiguration; not the user's fault. No quota was used.",
    FailureCode.PROVIDER_QUOTA: "Server's AI provider is out of credits; try later. No quota was used.",
    FailureCode.PARSE_TIMEOUT: "Parsing timed out; a shorter or clearer plan may help.",
    FailureCode.PARSE_FAILED: "Could not turn the text into a workout; rephrase the plan.",
    FailureCode.NOT_A_WORKOUT: "The text doesn't look like a workout plan. No quota was used.",
    FailureCode.TOKEN_UNREADABLE: "The stored Garmin login is unusable; the user must log in again in @HeyGarminBot (/start).",
    FailureCode.AUTH_EXPIRED: "The Garmin session expired; the user must log in again in @HeyGarminBot (/start).",
    FailureCode.UPLOAD_FAILED: "Garmin rejected the upload; try again later or simplify the plan.",
}


def _failure_message(f: Failure) -> str:
    msg = f"{f.code.value}: {_FAILURE_HINT[f.code]}"
    if f.rate_limit is not None:
        msg += f" {f.rate_limit}"
    return msg


_auth_kwargs, sign_in = build_auth(
    PUBLIC_URL or f"http://{HOST}:{PORT}",
    _parse_dev_keys(os.getenv("MCP_DEV_KEYS", "")),
    os.getenv("TELEGRAM_OIDC_CLIENT_ID", "").strip(),
    os.getenv("TELEGRAM_OIDC_CLIENT_SECRET", "").strip(),
)

mcp = MCPServer(
    name="hey-garmin",
    instructions=(
        "Creates running workouts in the signed-in user's Garmin Connect account. Two ways: "
        "if you can work out the structure yourself, send JSON with create_workout_from_json "
        "(preview_workout_from_json checks it for free). Otherwise pass the user's plan text "
        "as written (e.g. '10' WU, 6x400 @ 3:50 r90s, CD') to create_workout, which parses "
        "it. Use one or the other for a workout, not both. Everything except "
        "preview_workout_from_json and the read-only account tools counts against the "
        "user's quota."
    ),
    **_auth_kwargs,
)

if sign_in is not None:
    for _path, _methods, _handler in sign_in.routes:
        mcp.custom_route(_path, methods=_methods)(_handler)


class WhoAmI(TypedDict):
    telegram_id: int
    registered: bool
    garmin_linked: bool
    prefs: dict[str, bool | str]
    uploads_enabled: bool


class Window(TypedDict):
    used: int
    limit: int


class Usage(TypedDict):
    hourly: Window
    daily: Window
    monthly: Window


class Preview(TypedDict):
    workout: dict[str, Any]
    uploaded: bool


class Created(TypedDict):
    workout_id: str
    url: str
    processing_ms: int


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> PlainTextResponse:
    """Liveness for Railway's deploy healthcheck. Unauthenticated (custom routes skip
    the bearer check) and touches nothing: Mongo/Redis trouble surfaces per tool call."""
    return PlainTextResponse("ok")


# Phase 0: one workout per user at a time, in this process only. Phase 1
# moves this to a Redis lock shared with bot.py (MCP.md, "What has to change").
_inflight: set[int] = set()


def _claim(uid: int) -> None:
    if uid in _inflight:
        raise ToolError("A workout for this user is already being processed; wait for it.")
    _inflight.add(uid)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def whoami() -> WhoAmI:
    """Who the connector is acting for: Telegram id, whether Garmin is linked, workout prefs."""
    uid = current_user_id()
    data = await _load_user(uid)
    return {
        "telegram_id": uid,
        "registered": data is not None,
        "garmin_linked": bool(data) and user.has_garmin_auth(data),
        "prefs": prefs.resolve((data or {}).get("prefs")),
        "uploads_enabled": ALLOW_UPLOAD,
    }


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def get_usage() -> Usage:
    """The user's workout quota: used and limit per hourly/daily/monthly window."""
    uid = current_user_id()
    try:
        stats = await rate_limiter.get_user_stats(uid)
    except RateLimiterUnavailable as e:
        raise ToolError("Quota service unavailable; try again later.") from e
    return {w: stats[w] for w in ("hourly", "daily", "monthly")}  # drop the "disabled" note


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def preview_workout(plan_text: str) -> Preview:
    """Parse a workout plan into the structured workout that WOULD be uploaded, without
    uploading it. Use it to check the structure with the user first. Counts against quota."""
    uid = current_user_id()
    data = await _load_user(uid)
    _claim(uid)
    try:
        outcome = await workout_service.preview_workout(uid, data or {}, plan_text)
    finally:
        _inflight.discard(uid)
    if isinstance(outcome, Failure):
        raise ToolError(_failure_message(outcome))
    return {"workout": outcome.workout, "uploaded": False}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def create_workout(plan_text: str) -> Created:
    """Turn a free-text workout plan into a Garmin Connect workout in the user's account
    and return its link. Pass the plan as the user wrote it. Counts against quota."""
    return await _create(workout_service.process_workout, plan_text, preview_tool="preview_workout")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def preview_workout_from_json(workout: WorkoutInput) -> Preview:
    """Check a workout you structured yourself and return exactly what would be uploaded,
    without uploading it. Free: no AI call, no quota. The user's settings are applied, so
    the warm-up and cool-down can differ from what you sent (by default they end on the
    lap button, without distance, time or pace)."""
    data = await _load_user(current_user_id())
    return {"workout": workout_service.preview_structured(data or {}, workout.to_workout()), "uploaded": False}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def create_workout_from_json(workout: WorkoutInput) -> Created:
    """Create a Garmin Connect workout in the user's account from JSON you structured
    yourself, and return its link. Units are metres, seconds and min:sec per km.
    Invalid JSON returns an error naming the field: fix it and call again, nothing was
    created or counted. A successful call creates a new workout every time. Counts
    against quota."""
    return await _create(
        workout_service.upload_structured, workout.to_workout(), preview_tool="preview_workout_from_json"
    )


async def _create(run, payload: str | dict, preview_tool: str) -> Created:
    """What both create tools share; `run` is the workout_service entry point for `payload`."""
    uid = current_user_id()
    if not ALLOW_UPLOAD:
        raise ToolError(f"Uploads are disabled on this server (MCP_ALLOW_UPLOAD); use {preview_tool}.")
    data = await _load_user(uid)
    if not data or not user.has_garmin_auth(data):
        raise ToolError("Garmin isn't linked for this user: log in once in @HeyGarminBot (/start).")
    _claim(uid)
    try:
        outcome = await run(uid, data, payload)
    finally:
        _inflight.discard(uid)
    if isinstance(outcome, Failure):
        raise ToolError(_failure_message(outcome))
    return {
        "workout_id": str(outcome.workout_id),
        "url": workout_url(outcome.workout_id),
        "processing_ms": round(outcome.processing_ms),
    }


async def main() -> None:
    # Same startup policy as bot.py: no Redis and no explicit
    # RATE_LIMIT_DISABLED=1 is a crash, not an unmetered server.
    security = transport_security(HOST, PUBLIC_URL)  # config errors before any I/O
    await rate_limiter.init()
    token_crypto.init()
    await mcp_keys.create_indexes()
    await mcp_oauth_store.create_indexes()
    print(
        f"✓ MCP on http://{HOST}:{PORT}/mcp (uploads {'ON' if ALLOW_UPLOAD else 'OFF'}, "
        f"browser sign-in {'ON' if sign_in else 'OFF'})",
        flush=True,
    )
    await mcp.run_streamable_http_async(
        host=HOST,
        port=PORT,
        stateless_http=True,
        json_response=True,
        transport_security=security,
    )


if __name__ == "__main__":
    asyncio.run(main())

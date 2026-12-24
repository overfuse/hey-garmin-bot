"""MCP server: the workout pipeline as tools for Grok Bot, Claude and other MCP clients.

PROTOTYPE (MCP.md, phases 0-1). A second front-end beside bot.py over the same
core: workout_service.process_workout owns quota → parse → upload → refresh,
this module only maps MCP calls in and typed Outcomes out. Garmin login stays
in Telegram — no Garmin password ever passes through here.

Auth is a bearer key that resolves to a telegram_id, plugged in through the
SDK's TokenVerifier seam so phase 2 (OAuth) swaps the verifier, not the tools.
Users get a key from the bot's /mcp command (mcp_keys.py: hashed, one per
user, in Mongo). MCP_DEV_KEYS="key1:telegram_id,..." adds static keys checked
first, for local runs without Mongo.

Uploads are OFF unless MCP_ALLOW_UPLOAD=1: create_workout refuses and
preview_workout (parse only) is the tool to try. A preview still makes a
billable LLM call, so it consumes quota like a real request.

Run locally (no Docker needed for preview; whoami/create need Mongo):
    RATE_LIMIT_DISABLED=1 MCP_DEV_KEYS=devkey:42 uv run python mcp_server.py
"""

import asyncio
import hmac
import os
from typing import Any, TypedDict
from urllib.parse import urlsplit

from dotenv import load_dotenv

# Before the project imports: several modules read env at import time.
load_dotenv()

from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.auth.provider import AccessToken  # noqa: E402
from mcp.server.auth.settings import AuthSettings  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp_types import ToolAnnotations  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402

import mcp_keys  # noqa: E402
import prefs  # noqa: E402
import rate_limiter  # noqa: E402
import token_crypto  # noqa: E402
import user  # noqa: E402
import workout_service  # noqa: E402
from garmin import workout_url  # noqa: E402
from rate_limiter import RateLimiterUnavailable, RateLimitExceeded  # noqa: E402
from workout_ai import LLMBusy, LLMQuotaExhausted, WorkoutAIConfigError, parse_plan  # noqa: E402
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
    """Bearer key → telegram_id: static dev keys first, then the /mcp keys in Mongo."""

    def __init__(self, dev_keys: dict[str, int], lookup=mcp_keys.lookup):
        self._dev_keys = dev_keys
        self._lookup = lookup

    async def verify_token(self, token: str) -> AccessToken | None:
        # Compare against every dev key so timing doesn't reveal which one is close.
        match = None
        for key, tid in self._dev_keys.items():
            if hmac.compare_digest(key.encode(), token.encode()):
                match = tid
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


mcp = MCPServer(
    name="hey-garmin",
    instructions=(
        "Turns free-text running workouts (e.g. '10' WU, 6x400 @ 3:50 r90s, CD') into "
        "structured Garmin Connect workouts for the signed-in user. Pass the user's plan "
        "text as written; don't pre-structure it. Each preview or upload counts against "
        "the user's quota."
    ),
    token_verifier=KeyVerifier(_parse_dev_keys(os.getenv("MCP_DEV_KEYS", ""))),
    auth=AuthSettings(
        # No authorization server yet (phase 2); the field is required.
        issuer_url=PUBLIC_URL or f"http://{HOST}:{PORT}",
        resource_server_url=None,
    ),
)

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
    _claim(uid)
    try:
        try:
            receipt = await rate_limiter.consume(uid)
        except RateLimitExceeded as e:
            raise ToolError(f"rate_limited: {_FAILURE_HINT[FailureCode.RATE_LIMITED]} {e}") from e
        except RateLimiterUnavailable as e:
            raise ToolError(f"limiter_down: {_FAILURE_HINT[FailureCode.LIMITER_DOWN]}") from e
        # Preview works without Mongo (defaults) so the protocol can be tried
        # with no Docker; a stored user's prefs apply when Mongo answers.
        try:
            data = await asyncio.wait_for(user.get_user(uid), DB_TIMEOUT_S)
        except Exception:
            data = None
        user_prefs = prefs.resolve((data or {}).get("prefs"))
        try:
            workout = await parse_plan(plan_text)
        except (LLMBusy, WorkoutAIConfigError, LLMQuotaExhausted) as e:
            # Raised before anything was billed: hand the quota back, as workout_service does.
            await rate_limiter.refund(uid, receipt)
            code = {
                LLMBusy: FailureCode.LLM_BUSY,
                WorkoutAIConfigError: FailureCode.CONFIG_ERROR,
                LLMQuotaExhausted: FailureCode.PROVIDER_QUOTA,
            }[type(e)]
            raise ToolError(f"{code.value}: {_FAILURE_HINT[code]}") from e
        except asyncio.TimeoutError as e:
            print(f"[mcp parse] user={uid} timeout", flush=True)
            raise ToolError(f"parse_timeout: {_FAILURE_HINT[FailureCode.PARSE_TIMEOUT]}") from e
        except Exception as e:
            print(f"[mcp parse] user={uid} err={type(e).__name__}: {e}", flush=True)
            raise ToolError(f"parse_failed:{_FAILURE_HINT[FailureCode.PARSE_FAILED]}") from e
        return {"workout": prefs.apply(workout, user_prefs), "uploaded": False}
    finally:
        _inflight.discard(uid)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def create_workout(plan_text: str) -> Created:
    """Turn a free-text workout plan into a Garmin Connect workout in the user's account
    and return its link. Pass the plan as the user wrote it. Counts against quota."""
    uid = current_user_id()
    if not ALLOW_UPLOAD:
        raise ToolError("Uploads are disabled on this server (MCP_ALLOW_UPLOAD); use preview_workout.")
    data = await _load_user(uid)
    if not data or not user.has_garmin_auth(data):
        raise ToolError("Garmin isn't linked for this user: log in once in @HeyGarminBot (/start).")
    _claim(uid)
    try:
        outcome = await workout_service.process_workout(uid, data, plan_text)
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
    print(f"✓ MCP on http://{HOST}:{PORT}/mcp (uploads {'ON' if ALLOW_UPLOAD else 'OFF'})", flush=True)
    await mcp.run_streamable_http_async(
        host=HOST,
        port=PORT,
        stateless_http=True,
        json_response=True,
        transport_security=security,
    )


if __name__ == "__main__":
    asyncio.run(main())

"""The core workout use case: free text in, Garmin workout out.

Owns everything between "an authorized user sent a plan" and "there is an
outcome to report": quota accounting, LLM parsing, stored-token decryption,
upload with a one-shot reactive token refresh, token persistence, and request
logging. Telegram stays in bot.py — this module never sees a Message; it
returns a typed Outcome and bot.py owns the copy.

The invariant the quota handling draws: REFUND IFF NOTHING WAS BILLED AND THE
FAILURE IS OURS. LLMBusy and WorkoutAIConfigError are raised strictly before
any provider call, and LLMQuotaExhausted means the provider bounced the request
at the door (empty account balance — no tokens consumed); all three refund.
Past those, a billable call went out, so the quota stays consumed — refunding
would make malformed input free to retry in a loop, the exact "failures cost
nothing" hole that consuming up-front closes.

One deliberate exception: NOT_A_WORKOUT from the Jev pre-gate refunds even
though the input is the user's fault. The only spend is the ~$0.00002 Jev call,
and a "thanks!" must not eat a workout from the user's quota.

A workout that arrives already structured (upload_structured, from MCP agents)
makes no LLM call but still consumes quota when uploaded: there the limit bounds
how many workouts a looping agent can write to a Garmin account. It is never
refunded, and previewing one (preview_structured) is free.
"""

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable

import prefs
from audit import log_auth_event
from garmin import GarminAuthExpired, refresh_token_async, upload_parsed_workout
from rate_limiter import RateLimiterUnavailable, RateLimitExceeded, consume, refund
from user import get_garmin_token, update_garmin_token
from workout_ai import (
    LLMBusy,
    LLMQuotaExhausted,
    WorkoutAIConfigError,
    parse_plan,
    workout_probability,
)
from workout_ai.config import JEV_ENABLED, JEV_REJECT_BELOW
from workout_log import log_workout_request


class FailureCode(Enum):
    RATE_LIMITED = "rate_limited"        # over quota; Failure.rate_limit says which window, how long
    LIMITER_DOWN = "limiter_down"        # Redis unreachable; fail closed, nothing processed
    LLM_BUSY = "llm_busy"                # load shed before any provider call; quota refunded
    CONFIG_ERROR = "config_error"        # our env/misconfig, pre-request; quota refunded
    PROVIDER_QUOTA = "provider_quota"    # provider account out of credits; quota refunded
    PARSE_TIMEOUT = "parse_timeout"      # provider call exceeded its budget; billed
    PARSE_FAILED = "parse_failed"        # provider couldn't produce a workout; billed
    NOT_A_WORKOUT = "not_a_workout"      # pre-gate judged the text chatter; no LLM call, refunded
    TOKEN_UNREADABLE = "token_unreadable"  # stored credential undecryptable; re-login required
    AUTH_EXPIRED = "auth_expired"        # 401 and the refresh also failed; re-login required
    UPLOAD_FAILED = "upload_failed"      # Garmin rejected the upload; billed


@dataclass
class Success:
    workout_id: str
    processing_ms: float


@dataclass
class Parsed:
    workout: dict  # the user's prefs already applied


@dataclass
class Failure:
    code: FailureCode
    detail: str = ""
    # Set for RATE_LIMITED only: the bot words the window and the wait itself,
    # in the user's language.
    rate_limit: RateLimitExceeded | None = None


class Progress(Enum):
    """Mid-flow events the bot may surface; it owns the wording."""

    SESSION_REFRESHED = "session_refreshed"  # 401 → token refreshed → retrying upload


Outcome = Success | Failure

# Mid-flow progress hook (e.g. "refreshed, retrying"). Async so the bot can
# surface it as a chat message without this module importing Telegram.
Notify = Callable[[Progress], Awaitable[None]]

# Fired once the request is admitted (quota consumed) and real work is about to
# start — the point where the bot shows its "Uploading..." notice. Kept as a
# hook so a rate-limited request never flashes a processing message.
OnAccepted = Callable[[], Awaitable[None]]


async def _noop_notify(_: Progress) -> None:
    return None


async def _noop_accepted() -> None:
    return None


async def _admit_and_parse(
    user_id: int,
    user_data: dict,
    plan_text: str,
    on_accepted: OnAccepted = _noop_accepted,
    preview: bool = False,
) -> Parsed | Failure:
    """Quota → not-a-workout gate → LLM parse → prefs. Shared by upload and preview,
    so both charge, refund and log failures by the same rules."""

    async def log(error: str) -> None:
        await log_workout_request(user_id=user_id, prompt=plan_text, error=error, preview=preview)

    # Consume quota BEFORE the billable work. We are limiting attempts, not
    # successes — an LLM call that later fails at Garmin still costs money.
    # The receipt lets us hand the quota back if the attempt was our fault.
    try:
        receipt = await consume(user_id)
    except RateLimitExceeded as e:
        return Failure(FailureCode.RATE_LIMITED, str(e), rate_limit=e)
    except RateLimiterUnavailable:
        # Fail closed: without a working limiter we cannot bound spend.
        return Failure(FailureCode.LIMITER_DOWN)

    user_prefs = prefs.resolve(user_data.get("prefs"))

    # Pre-gate before on_accepted so chatter never flashes "Uploading...".
    # Off entirely without OPENROUTER_API_KEY. None (breaker open, Jev error)
    # means "don't know": parse anyway.
    if JEV_ENABLED and user_prefs["reject_non_workouts"]:
        p = await workout_probability(plan_text)
        if p is not None and p < JEV_REJECT_BELOW:
            await refund(user_id, receipt)
            await log(error=f"not a workout (jev p={p:.2f})")
            return Failure(FailureCode.NOT_A_WORKOUT)

    await on_accepted()

    try:
        # Parse once. The refresh retry below reuses this result rather than
        # paying for a second LLM call.
        workout_json = await parse_plan(plan_text)
    except LLMBusy:
        # Load shed, not a failure of this request — nothing was billed. Logged
        # so the rate of shedding is visible; it's the signal to raise
        # LLM_CONCURRENCY (or that the provider is degraded).
        await refund(user_id, receipt)
        await log(error="LLM busy")
        return Failure(FailureCode.LLM_BUSY)
    except WorkoutAIConfigError as e:
        # Our misconfiguration (unknown provider, missing API key), raised
        # strictly before any provider request — nothing was billed, and
        # blaming the user's input for our env var would be a lie.
        await refund(user_id, receipt)
        print(f"[config] user={user_id} err={e}", flush=True)
        await log(error=f"config: {e}")
        return Failure(FailureCode.CONFIG_ERROR)
    except LLMQuotaExhausted as e:
        # The provider account ran dry. The request was bounced unbilled, and
        # the user's workout text had nothing to do with it — refund, and log
        # loudly: every request will fail this way until the balance is topped up.
        await refund(user_id, receipt)
        print(f"[quota] user={user_id} provider credits exhausted: {e}", flush=True)
        await log(error=f"provider quota: {e}")
        return Failure(FailureCode.PROVIDER_QUOTA)
    except asyncio.TimeoutError:
        await log(error="LLM timeout")
        return Failure(FailureCode.PARSE_TIMEOUT)
    except Exception as e:
        print(f"[parse] user={user_id} err={type(e).__name__}: {e}", flush=True)
        await log(error=f"{type(e).__name__}: {e}")
        return Failure(FailureCode.PARSE_FAILED)

    # Enforce the user's structure preferences on the parsed workout. Done
    # here — after the LLM, before upload and logging — so the logged
    # workout_json is exactly what went to Garmin. Pure dict surgery, cannot
    # fail, costs nothing when the prefs change nothing.
    return Parsed(prefs.apply(workout_json, user_prefs))


async def preview_workout(user_id: int, user_data: dict, plan_text: str) -> Parsed | Failure:
    """The workout process_workout would upload, without uploading it.

    Costs quota like a real request: the LLM call is just as billable. The
    caller is responsible for per-user single-flighting.
    """
    start = time.monotonic()
    parsed = await _admit_and_parse(user_id, user_data, plan_text, preview=True)
    if isinstance(parsed, Parsed):
        await log_workout_request(
            user_id=user_id,
            prompt=plan_text,
            workout_json=parsed.workout,
            processing_time_ms=(time.monotonic() - start) * 1000,
            preview=True,
        )
    return parsed


def preview_structured(user_data: dict, workout: dict) -> dict:
    """The workout upload_structured would upload. No LLM, no I/O, no quota."""
    return prefs.apply(workout, prefs.resolve(user_data.get("prefs")))


async def upload_structured(user_id: int, user_data: dict, workout: dict) -> Outcome:
    """Upload an already-validated workout dict: process_workout minus the parsing.

    Same caller contract as process_workout (single-flighting, user_data may be
    updated with a refreshed token).
    """
    try:
        await consume(user_id)
    except RateLimitExceeded as e:
        return Failure(FailureCode.RATE_LIMITED, str(e), rate_limit=e)
    except RateLimiterUnavailable:
        return Failure(FailureCode.LIMITER_DOWN)
    start = time.monotonic()
    # There is no user text to log; the workout itself is in workout_json.
    return await _upload(user_id, user_data, "[json]", preview_structured(user_data, workout), start)


async def _persist_refreshed_token(user_id: int, user_data: dict, token: str, how: str) -> None:
    """Keep a refreshed token, unless the user logged out or in again meanwhile."""
    if not await update_garmin_token(user_data, token):
        how += ", not stored: login changed"
    await log_auth_event(user_id, "token_refresh", detail=how)


async def process_workout(
    user_id: int,
    user_data: dict,
    plan_text: str,
    notify: Notify = _noop_notify,
    on_accepted: OnAccepted = _noop_accepted,
) -> Outcome:
    """Run one workout request end to end. Never raises on expected failures.

    May mutate and persist `user_data` (refreshed Garmin token). The caller is
    responsible for per-user single-flighting; this function assumes it is the
    only in-flight request for `user_id`.
    """
    start = 0.0

    async def accepted() -> None:
        nonlocal start
        await on_accepted()
        start = time.monotonic()  # excludes the gate and the notice, as shown to the user

    parsed = await _admit_and_parse(user_id, user_data, plan_text, accepted)
    if isinstance(parsed, Failure):
        return parsed
    return await _upload(user_id, user_data, plan_text, parsed.workout, start, notify)


async def _upload(
    user_id: int,
    user_data: dict,
    prompt: str,
    workout_json: dict,
    start: float,
    notify: Notify = _noop_notify,
) -> Outcome:
    """Decrypt the token, upload (refreshing it once on a 401), persist and log.
    `prompt` is only logged; `start` is when the reported processing time began."""
    try:
        token = await get_garmin_token(user_data)
    except Exception as e:
        # InvalidTag (tampered/swapped ciphertext) or a key mismatch after a
        # bad rotation. The stored credential is unusable; re-login is the fix.
        print(f"[token] user={user_id} decrypt failed: {type(e).__name__}: {e}", flush=True)
        await log_workout_request(user_id=user_id, prompt=prompt, error="token decrypt failed")
        return Failure(FailureCode.TOKEN_UNREADABLE)

    try:
        try:
            workout_id, refreshed = await upload_parsed_workout(token, workout_json)
        except GarminAuthExpired:
            # Token expired — refresh via OAuth1 (no SSO hit) and re-upload the
            # ALREADY-PARSED workout. Re-running the plan through the LLM here
            # would double the token spend for a single recorded request.
            #
            # refresh_token_async raises whatever curl_cffi/json/consumer lookup
            # throws, never GarminAuthExpired. Left unwrapped, a failed refresh
            # lands in the generic `except Exception` below and the user is told
            # to "try again" against a token that will never work. Retag it so
            # the auth handler owns the whole auth story.
            try:
                new_token = await refresh_token_async(token)
            except Exception as e:
                await log_auth_event(user_id, "token_refresh", outcome="fail", detail=type(e).__name__)
                raise GarminAuthExpired(f"refresh failed: {e}") from e
            await _persist_refreshed_token(user_id, user_data, new_token, "reactive-401")
            await notify(Progress.SESSION_REFRESHED)
            workout_id, refreshed = await upload_parsed_workout(new_token, workout_json)
    except GarminAuthExpired:
        await log_workout_request(user_id=user_id, prompt=prompt, error="auth refresh failed")
        return Failure(FailureCode.AUTH_EXPIRED)
    except Exception as e:
        # Garmin rejected the upload. The LLM call was still billed, so the
        # quota stays consumed — that spend was real.
        print(f"[upload] user={user_id} err={type(e).__name__}: {e}", flush=True)
        await log_workout_request(
            user_id=user_id,
            prompt=prompt,
            workout_json=workout_json,
            error=f"{type(e).__name__}: {e}",
        )
        return Failure(FailureCode.UPLOAD_FAILED)

    if refreshed:
        # garth refreshed OAuth2 inside the upload. Persist it or every
        # subsequent upload re-pays this refresh round-trip forever.
        await _persist_refreshed_token(user_id, user_data, refreshed, "garth-internal")

    processing_ms = (time.monotonic() - start) * 1000
    await log_workout_request(
        user_id=user_id,
        prompt=prompt,
        workout_json=workout_json,
        garmin_workout_id=workout_id,
        processing_time_ms=processing_ms,
    )
    return Success(workout_id=workout_id, processing_ms=processing_ms)

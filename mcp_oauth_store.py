"""Storage for the MCP server's OAuth sign-in: clients, sign-ins in progress, codes, grants.

A *grant* is one connected app: the user tapped Allow for one OAuth client. It
holds that connection's current tokens, so deleting it disconnects the app at
once and leaves the others alone. bot.py lists and deletes grants (/mcp,
/logout); mcp_oauth.py does everything else.

Tokens and codes are stored as SHA-256 only, for the reason given in
mcp_keys.py: they are random, so there is nothing to brute-force, and a
database leak doesn't hand out working credentials. Everything short-lived
has a TTL index, but Mongo's sweep lags by a minute or more, so reads check
`expires_at` themselves.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from db import db

clients_col = db["mcp_oauth_clients"]
pending_col = db["mcp_oauth_pending"]
codes_col = db["mcp_oauth_codes"]
grants_col = db["mcp_oauth_grants"]

ACCESS_PREFIX = "hgo_"
REFRESH_PREFIX = "hgr_"

PENDING_TTL = timedelta(minutes=10)
CODE_TTL = timedelta(minutes=2)
ACCESS_TTL = timedelta(hours=1)
# Sliding: every refresh extends it, so only an app unused this long signs out.
REFRESH_TTL = timedelta(days=90)
# Anyone may register a client; one that never gets a grant is dropped.
UNUSED_CLIENT_TTL = timedelta(days=7)
# Refresh tokens are single-use, but a client that lost our response (or two of
# its processes refreshing at once) legitimately retries. After this window a
# second use means the token leaked, and the whole grant is deleted.
REFRESH_REUSE_GRACE = timedelta(seconds=60)
# Tokens kept per grant. More than one, because of the retries above.
_MAX_LIVE = 10


def _now() -> datetime:
    # Mongo returns naive UTC datetimes with millisecond precision; use the same
    # everywhere so comparisons work on values that never went through it.
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- clients -------------------------------------------------------------------


async def save_client(client_id: str, info: dict) -> None:
    now = _now()
    await clients_col.insert_one(
        {"_id": client_id, "info": info, "created_at": now, "expires_at": now + UNUSED_CLIENT_TTL}
    )


async def get_client(client_id: str) -> dict | None:
    doc = await clients_col.find_one({"_id": client_id})
    if doc is None or (doc.get("expires_at") and doc["expires_at"] <= _now()):
        return None
    return doc["info"]


# --- sign-ins in progress --------------------------------------------------------


async def create_pending(data: dict) -> str:
    """Store an /authorize request; returns the id that carries it through the browser."""
    pid = secrets.token_urlsafe(32)
    await pending_col.insert_one({**data, "_id": digest(pid), "expires_at": _now() + PENDING_TTL})
    return pid


async def bind_pending(pid: str, browser: str) -> dict | None:
    """Tie the sign-in to the browser that opened it first. None for any other browser."""
    key = {"_id": digest(pid), "expires_at": {"$gt": _now()}}
    await pending_col.update_one({**key, "browser": None}, {"$set": {"browser": digest(browser)}})
    return await get_pending(pid, browser)


async def get_pending(pid: str, browser: str) -> dict | None:
    return await pending_col.find_one(
        {"_id": digest(pid), "browser": digest(browser), "expires_at": {"$gt": _now()}}
    )


async def sign_in_pending(pid: str, browser: str, telegram_id: int, name: str, csrf: str) -> bool:
    """Record who signed in. Once per sign-in: a replayed Telegram callback changes nothing."""
    result = await pending_col.update_one(
        {
            "_id": digest(pid),
            "browser": digest(browser),
            "telegram_id": None,
            "expires_at": {"$gt": _now()},
        },
        {"$set": {"telegram_id": telegram_id, "name": name, "csrf": csrf}},
    )
    return result.modified_count == 1


async def take_pending(pid: str, browser: str, csrf: str) -> dict | None:
    """Consume a signed-in request for the user's decision; atomic, so it counts once."""
    return await pending_col.find_one_and_delete(
        {
            "_id": digest(pid),
            "browser": digest(browser),
            "csrf": csrf,
            "telegram_id": {"$ne": None},
            "expires_at": {"$gt": _now()},
        }
    )


# --- authorization codes ---------------------------------------------------------


async def create_code(data: dict) -> str:
    code = secrets.token_urlsafe(32)
    await codes_col.insert_one({**data, "_id": digest(code), "expires_at": _now() + CODE_TTL})
    return code


async def get_code(code: str) -> dict | None:
    return await codes_col.find_one({"_id": digest(code), "expires_at": {"$gt": _now()}})


async def take_code(code: str) -> dict | None:
    return await codes_col.find_one_and_delete({"_id": digest(code), "expires_at": {"$gt": _now()}})


# --- grants ----------------------------------------------------------------------


def _new_tokens(now: datetime) -> tuple[str, str, dict, dict]:
    access = ACCESS_PREFIX + secrets.token_hex(32)
    refresh = REFRESH_PREFIX + secrets.token_hex(32)
    return (
        access,
        refresh,
        {"hash": digest(access), "expires_at": now + ACCESS_TTL},
        {"hash": digest(refresh), "used_at": None},
    )


async def create_grant(telegram_id: int, client_id: str, client_name: str, scopes: list[str]) -> tuple[str, str]:
    """Connect an app; returns (access token, refresh token). Reconnecting the same
    client replaces its grant rather than listing it twice."""
    now = _now()
    access, refresh, access_doc, refresh_doc = _new_tokens(now)
    grant_id = secrets.token_hex(8)
    await grants_col.insert_one(
        {
            "_id": grant_id,
            "telegram_id": telegram_id,
            "client_id": client_id,
            "client_name": client_name,
            "scopes": scopes,
            "created_at": now,
            "expires_at": now + REFRESH_TTL,
            "access": [access_doc],
            "refresh": [refresh_doc],
        }
    )
    await grants_col.delete_many(
        {"telegram_id": telegram_id, "client_id": client_id, "_id": {"$ne": grant_id}}
    )
    # The client is in use now: keep its registration for as long as it returns.
    await clients_col.update_one({"_id": client_id}, {"$unset": {"expires_at": ""}})
    return access, refresh


async def find_by_access(token: str) -> tuple[dict, datetime] | None:
    """(grant, token expiry) for a live access token. Rejects foreign tokens without a query."""
    if not token.startswith(ACCESS_PREFIX):
        return None
    h = digest(token)
    grant = await grants_col.find_one({"access.hash": h, "expires_at": {"$gt": _now()}})
    if grant is None:
        return None
    expires_at = next(a["expires_at"] for a in grant["access"] if a["hash"] == h)
    return (grant, expires_at) if expires_at > _now() else None


async def find_by_refresh(token: str) -> dict | None:
    if not token.startswith(REFRESH_PREFIX):
        return None
    return await grants_col.find_one({"refresh.hash": digest(token), "expires_at": {"$gt": _now()}})


async def rotate(token: str) -> tuple[str, str] | None:
    """Trade a refresh token for new tokens. None if it is unknown or was reused, in
    which case the grant is deleted: we can't tell the thief from the owner."""
    h, now = digest(token), _now()
    await grants_col.update_one(
        {"refresh": {"$elemMatch": {"hash": h, "used_at": None}}}, {"$set": {"refresh.$.used_at": now}}
    )
    grant = await grants_col.find_one({"refresh.hash": h, "expires_at": {"$gt": now}})
    if grant is None:
        return None
    used_at = next(r["used_at"] for r in grant["refresh"] if r["hash"] == h)
    if now - used_at > REFRESH_REUSE_GRACE:
        await grants_col.delete_one({"_id": grant["_id"]})
        print(f"[mcp oauth] refresh token reused; grant deleted user={grant['telegram_id']}", flush=True)
        return None
    access, refresh, access_doc, refresh_doc = _new_tokens(now)
    result = await grants_col.update_one(
        {"_id": grant["_id"]},  # gone if the user disconnected meanwhile
        {
            "$push": {
                "access": {"$each": [access_doc], "$slice": -_MAX_LIVE},
                "refresh": {"$each": [refresh_doc], "$slice": -_MAX_LIVE},
            },
            "$set": {"expires_at": now + REFRESH_TTL},
        },
    )
    return (access, refresh) if result.matched_count else None


async def list_grants(telegram_id: int) -> list[dict]:
    """The user's connected apps, oldest first."""
    cursor = grants_col.find(
        {"telegram_id": telegram_id, "expires_at": {"$gt": _now()}},
        {"client_name": 1, "created_at": 1},
    ).sort("created_at", 1)
    return await cursor.to_list(length=50)


async def delete_grant(telegram_id: int, grant_id: str) -> bool:
    result = await grants_col.delete_one({"_id": grant_id, "telegram_id": telegram_id})
    return result.deleted_count > 0


async def delete_all(telegram_id: int) -> int:
    """/logout: disconnect every app, and stop sign-ins that are half way through."""
    await pending_col.delete_many({"telegram_id": telegram_id})
    await codes_col.delete_many({"telegram_id": telegram_id})
    return (await grants_col.delete_many({"telegram_id": telegram_id})).deleted_count


async def create_indexes() -> None:
    for col in (clients_col, pending_col, codes_col, grants_col):
        await col.create_index("expires_at", expireAfterSeconds=0)
    await grants_col.create_index("access.hash")
    await grants_col.create_index("refresh.hash")
    await grants_col.create_index("telegram_id")

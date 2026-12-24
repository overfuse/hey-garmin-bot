"""Per-user MCP API keys: issued by the bot's /mcp, checked by mcp_server.py.

One key per Telegram user. The key is shown to the user once; only its
SHA-256 is stored, so a database leak doesn't hand out working keys. SHA-256
rather than a slow password hash on purpose: the key is 192 random bits, so
there is nothing to brute-force, and the lookup runs on every MCP request.

Own collection, NOT a field on the users document. save_user() replaces the
whole document from a copy loaded earlier (workout_service persists a
refreshed Garmin token mid-request), so a key rotated while a workout was in
flight would be silently put back. Keys also outlive re-login via /start,
which rewrites the user document; /logout revokes them explicitly.
"""

import hashlib
import secrets
from datetime import datetime, timezone

from db import db

PREFIX = "hgb_"

keys_col = db["mcp_keys"]


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    # Hex, not token_urlsafe: no "_"/"-" runs for Telegram's markdown to eat
    # when the key is shown in a `code` span.
    return PREFIX + secrets.token_hex(24)


async def issue(telegram_id: int) -> str:
    """Create or replace this user's key; return it (the only time it exists in clear)."""
    key = new_key()
    await keys_col.update_one(
        {"telegram_id": telegram_id},
        {"$set": {"key_hash": _hash(key), "created_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return key


async def revoke(telegram_id: int) -> bool:
    """Delete this user's key. True if there was one."""
    result = await keys_col.delete_one({"telegram_id": telegram_id})
    return result.deleted_count > 0


async def lookup(key: str) -> int | None:
    """telegram_id the key belongs to, or None. Cheap reject for anything not ours."""
    if not key.startswith(PREFIX):
        return None
    doc = await keys_col.find_one({"key_hash": _hash(key)}, {"telegram_id": 1})
    return doc["telegram_id"] if doc else None


async def create_indexes() -> None:
    await keys_col.create_index("key_hash", unique=True)
    await keys_col.create_index("telegram_id", unique=True)

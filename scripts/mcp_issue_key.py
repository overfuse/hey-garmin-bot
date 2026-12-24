"""Issue (or replace) a user's MCP key without the bot: same code path as /mcp.

For ops and testing — e.g. a key for a test user, or for yourself while the
bot is down. Prints the key once; only its hash is stored.

Usage:
    uv run python scripts/mcp_issue_key.py <telegram_id>
    uv run python scripts/mcp_issue_key.py <telegram_id> --revoke

Requires MONGODB_URI in the environment (or .env).
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

load_dotenv()

import mcp_keys  # noqa: E402
from audit import log_auth_event  # noqa: E402
from user import get_user, has_garmin_auth  # noqa: E402


async def main(telegram_id: int, revoke: bool) -> None:
    if revoke:
        found = await mcp_keys.revoke(telegram_id)
        if found:
            await log_auth_event(telegram_id, "mcp_key_revoke", detail="script")
        print("revoked" if found else "no key to revoke")
        return
    data = await get_user(telegram_id)
    if not data or not has_garmin_auth(data):
        # Still issued: whoami/preview work without Garmin; create_workout will say why not.
        print(f"⚠️  telegram_id={telegram_id} has no linked Garmin account", file=sys.stderr)
    await mcp_keys.create_indexes()
    key = await mcp_keys.issue(telegram_id)
    await log_auth_event(telegram_id, "mcp_key_issue", detail="script")
    print(key)


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1].isdigit():
        sys.exit(__doc__)
    asyncio.run(main(int(sys.argv[1]), "--revoke" in sys.argv[2:]))

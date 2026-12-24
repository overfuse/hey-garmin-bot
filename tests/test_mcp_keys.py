"""MCP keys (mcp_keys.py) and the bot's /mcp command, with Mongo faked in memory."""

from types import SimpleNamespace

import pytest

import bot
import mcp_keys


class FakeKeys:
    """The slice of a motor collection mcp_keys uses, with the unique indexes' semantics."""

    def __init__(self):
        self.docs: list[dict] = []

    async def update_one(self, flt, update, upsert=False):
        doc = next((d for d in self.docs if d["telegram_id"] == flt["telegram_id"]), None)
        if doc is None and upsert:
            doc = dict(flt)
            self.docs.append(doc)
        doc.update(update["$set"])

    async def delete_one(self, flt):
        before = len(self.docs)
        self.docs = [d for d in self.docs if d["telegram_id"] != flt["telegram_id"]]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    async def find_one(self, flt, projection=None):
        return next((d for d in self.docs if d["key_hash"] == flt["key_hash"]), None)


@pytest.fixture
def keys(monkeypatch):
    fake = FakeKeys()
    monkeypatch.setattr(mcp_keys, "keys_col", fake)
    return fake


@pytest.mark.asyncio
async def test_issued_key_resolves_and_only_its_hash_is_stored(keys):
    key = await mcp_keys.issue(42)
    assert key.startswith("hgb_") and len(key) == 4 + 48
    assert await mcp_keys.lookup(key) == 42
    assert key not in str(keys.docs)


@pytest.mark.asyncio
async def test_reissue_replaces_the_old_key(keys):
    old = await mcp_keys.issue(42)
    new = await mcp_keys.issue(42)
    assert len(keys.docs) == 1
    assert await mcp_keys.lookup(old) is None
    assert await mcp_keys.lookup(new) == 42


@pytest.mark.asyncio
async def test_keys_are_per_user(keys):
    a, b = await mcp_keys.issue(1), await mcp_keys.issue(2)
    assert (await mcp_keys.lookup(a), await mcp_keys.lookup(b)) == (1, 2)


@pytest.mark.asyncio
async def test_revoke(keys):
    key = await mcp_keys.issue(42)
    assert await mcp_keys.revoke(42) is True
    assert await mcp_keys.lookup(key) is None
    assert await mcp_keys.revoke(42) is False


@pytest.mark.asyncio
async def test_lookup_rejects_foreign_tokens_without_a_query(keys, monkeypatch):
    async def boom(*_, **__):
        raise AssertionError("queried Mongo for a non-hgb token")

    monkeypatch.setattr(keys, "find_one", boom)
    assert await mcp_keys.lookup("Bearer-something-else") is None


# --- /mcp in the bot ------------------------------------------------------------


class FakeMessage:
    def __init__(self, uid: int, command: list[str]):
        self.from_user = SimpleNamespace(id=uid)
        self.command = command
        self.replies: list[str] = []

    async def reply(self, text, **_):
        self.replies.append(text)


@pytest.fixture
def botenv(monkeypatch, keys):
    users = {42: {"telegram_id": 42, "state": bot.AUTHORIZED, "garmin_auth": "tok"}}
    events: list[tuple[str, str | None]] = []

    async def fake_get_user(uid):
        return users.get(uid)

    async def fake_log(uid, event, outcome="ok", detail=None):
        events.append((event, detail))

    async def fake_delete_user(uid):
        users.pop(uid, None)

    monkeypatch.setattr(bot, "get_user", fake_get_user)
    monkeypatch.setattr(bot, "delete_user", fake_delete_user)
    monkeypatch.setattr(bot, "log_auth_event", fake_log)
    monkeypatch.setattr(bot, "MCP_PUBLIC_URL", "")
    monkeypatch.setattr(bot, "MCP_OAUTH_ENABLED", False)

    async def no_apps(uid):
        return 0

    monkeypatch.setattr(bot.mcp_oauth_store, "delete_all", no_apps)
    return users, events


def _key_in(text: str) -> str:
    return next(w.strip("`") for w in text.split() if w.strip("`").startswith("hgb_"))


@pytest.mark.asyncio
async def test_mcp_issues_a_working_key(botenv):
    _, events = botenv
    msg = FakeMessage(42, ["mcp"])
    await bot.mcp_handler(None, msg)
    assert await mcp_keys.lookup(_key_in(msg.replies[0])) == 42
    assert "Connector URL" not in msg.replies[0] and "Адрес" not in msg.replies[0]
    assert events == [("mcp_key_issue", None)]


@pytest.mark.asyncio
async def test_mcp_shows_connector_url_when_configured(botenv, monkeypatch):
    monkeypatch.setattr(bot, "MCP_PUBLIC_URL", "https://mcp.example.com")
    msg = FakeMessage(42, ["mcp"])
    await bot.mcp_handler(None, msg)
    assert "`https://mcp.example.com/mcp`" in msg.replies[0]


@pytest.mark.asyncio
async def test_with_browser_sign_in_only_mcp_key_issues_a_key(botenv, keys, monkeypatch):
    async def no_grants(uid):
        return []

    monkeypatch.setattr(bot, "MCP_OAUTH_ENABLED", True)
    monkeypatch.setattr(bot, "MCP_PUBLIC_URL", "https://mcp.example.com")
    monkeypatch.setattr(bot.mcp_oauth_store, "list_grants", no_grants)
    plain, key = FakeMessage(42, ["mcp"]), FakeMessage(42, ["mcp", "key"])
    await bot.mcp_handler(None, plain)
    assert keys.docs == [] and "https://mcp.example.com/mcp" in plain.replies[0]
    await bot.mcp_handler(None, key)
    assert await mcp_keys.lookup(_key_in(key.replies[0])) == 42


@pytest.mark.asyncio
async def test_mcp_requires_garmin_login(botenv, keys):
    users, _ = botenv
    del users[42]["garmin_auth"]
    msg = FakeMessage(42, ["mcp"])
    await bot.mcp_handler(None, msg)
    assert keys.docs == []
    assert "/start" in msg.replies[0]


@pytest.mark.asyncio
async def test_mcp_revoke(botenv):
    issued = FakeMessage(42, ["mcp"])
    await bot.mcp_handler(None, issued)
    revoke = FakeMessage(42, ["mcp", "revoke"])
    await bot.mcp_handler(None, revoke)
    again = FakeMessage(42, ["mcp", "revoke"])
    await bot.mcp_handler(None, again)
    assert await mcp_keys.lookup(_key_in(issued.replies[0])) is None
    assert revoke.replies[0] != again.replies[0]  # revoked vs. "you have no key"


@pytest.mark.asyncio
async def test_logout_revokes_the_mcp_key(botenv):
    _, events = botenv
    issued = FakeMessage(42, ["mcp"])
    await bot.mcp_handler(None, issued)
    await bot.logout_handler(None, FakeMessage(42, ["logout"]))
    assert await mcp_keys.lookup(_key_in(issued.replies[0])) is None
    assert ("mcp_key_revoke", "logout") in events

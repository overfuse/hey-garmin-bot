"""A token refreshed mid-upload must not undo what happened to the user meanwhile.

process_workout holds a user document loaded seconds earlier. It used to write
that whole document back, which resurrected a user who had just logged out.
"""

import copy

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import token_crypto
import user
import workout_service
from workout_service import Failure, FailureCode, Success

UID = 42


class FakeUsers:
    """The one-document slice of a Mongo collection that user.py needs here."""

    def __init__(self):
        self.doc = None

    @staticmethod
    def _get(doc, path):
        for part in path.split("."):
            doc = doc.get(part) if isinstance(doc, dict) else None
        return doc

    async def update_one(self, query, update):
        matched = self.doc is not None and all(self._get(self.doc, k) == v for k, v in query.items())
        if matched:
            self.doc |= copy.deepcopy(update["$set"])
            for field in update.get("$unset", {}):
                self.doc.pop(field, None)
        return type("Result", (), {"matched_count": int(matched)})()


@pytest.fixture(params=["encrypted", "plaintext"])
def users(request, monkeypatch):
    col = FakeUsers()
    monkeypatch.setattr(user, "users_col", col)
    monkeypatch.setattr(token_crypto, "_dek", AESGCM(b"k" * 32) if request.param == "encrypted" else None)
    col.doc = _doc("old")
    return col


def _doc(token):
    stored = (
        {"garmin_auth_enc": token_crypto.encrypt_token(UID, token)}
        if token_crypto.enabled()
        else {"garmin_auth": token}
    )
    return {"telegram_id": UID, "state": "authorized", "prefs": {"add_warmup": True}} | stored


def _token(doc):
    if "garmin_auth_enc" in doc:
        return token_crypto.decrypt_token(UID, doc["garmin_auth_enc"])
    return doc["garmin_auth"]


@pytest.mark.asyncio
async def test_updates_twice_in_one_request(users):
    loaded = copy.deepcopy(users.doc)
    assert await user.update_garmin_token(loaded, "new-1")
    assert await user.update_garmin_token(loaded, "new-2")
    assert _token(users.doc) == _token(loaded) == "new-2"


@pytest.mark.asyncio
async def test_legacy_plaintext_token_is_encrypted_on_refresh(users):
    if not token_crypto.enabled():
        pytest.skip("needs encryption")
    users.doc = {"telegram_id": UID, "garmin_auth": "old"}
    assert await user.update_garmin_token(copy.deepcopy(users.doc), "new")
    assert "garmin_auth" not in users.doc
    assert _token(users.doc) == "new"


@pytest.fixture
def upload(users, monkeypatch):
    """process_workout with everything external faked. `during(fn)` runs fn mid-upload;
    `expired` makes the first upload 401 so the reactive refresh path is taken."""
    state = {"during": lambda: None, "expired": False, "uploads": []}

    async def nothing(*_, **__):
        return None

    async def fake_parse(text):
        return {"name": "x"}

    async def fake_upload(token, workout):
        state["uploads"].append(token)
        if state["expired"] and len(state["uploads"]) == 1:
            state["during"]()
            raise workout_service.GarminAuthExpired("401")
        if not state["expired"]:
            state["during"]()
            return "wk-1", "refreshed"
        return "wk-1", None

    async def fake_refresh(token):
        return "refreshed"

    monkeypatch.setattr(workout_service, "JEV_ENABLED", False)
    monkeypatch.setattr(workout_service, "consume", nothing)
    monkeypatch.setattr(workout_service, "log_workout_request", nothing)
    monkeypatch.setattr(workout_service, "log_auth_event", nothing)
    monkeypatch.setattr(user, "log_auth_event", nothing)
    monkeypatch.setattr(workout_service.prefs, "apply", lambda w, p: w)
    monkeypatch.setattr(workout_service, "parse_plan", fake_parse)
    monkeypatch.setattr(workout_service, "upload_parsed_workout", fake_upload)
    monkeypatch.setattr(workout_service, "refresh_token_async", fake_refresh)
    return state


async def _run(users):
    return await workout_service.process_workout(UID, copy.deepcopy(users.doc), "6x400")


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_refreshed_token_is_stored(users, upload, expired):
    upload["expired"] = expired
    assert isinstance(await _run(users), Success)
    assert _token(users.doc) == "refreshed"


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_logout_during_upload_stays_logged_out(users, upload, expired):
    upload["expired"] = expired
    upload["during"] = lambda: setattr(users, "doc", None)
    assert isinstance(await _run(users), Success)
    assert users.doc is None


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_settings_changed_during_upload_are_kept(users, upload, expired):
    upload["expired"] = expired
    upload["during"] = lambda: users.doc.update(prefs={"add_warmup": False})
    await _run(users)
    assert users.doc["prefs"] == {"add_warmup": False}
    assert _token(users.doc) == "refreshed"


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_new_login_during_upload_wins(users, upload, expired):
    upload["expired"] = expired
    upload["during"] = lambda: setattr(users, "doc", _doc("other-account"))
    await _run(users)
    assert _token(users.doc) == "other-account"


# --- preview_workout: same admission rules, never an upload ------------------


@pytest.mark.asyncio
async def test_preview_rejects_chatter_with_a_refund_and_no_llm_call(monkeypatch):
    refunds, logs = [], []

    async def fake_consume(uid):
        return "receipt"

    async def fake_refund(uid, receipt):
        refunds.append(receipt)

    async def fake_log(**kw):
        logs.append(kw)

    async def chatter(text):
        return 0.02

    async def no_parse(text):
        raise AssertionError("the LLM must not be called")

    monkeypatch.setattr(workout_service, "JEV_ENABLED", True)
    monkeypatch.setattr(workout_service, "consume", fake_consume)
    monkeypatch.setattr(workout_service, "refund", fake_refund)
    monkeypatch.setattr(workout_service, "log_workout_request", fake_log)
    monkeypatch.setattr(workout_service, "workout_probability", chatter)
    monkeypatch.setattr(workout_service, "parse_plan", no_parse)

    assert await workout_service.preview_workout(UID, {}, "thanks!") == Failure(FailureCode.NOT_A_WORKOUT)
    assert refunds == ["receipt"]
    assert logs[0]["preview"] is True and "not a workout" in logs[0]["error"]

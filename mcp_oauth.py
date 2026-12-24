"""OAuth sign-in for MCP clients: add the server URL, sign in with Telegram, tap Allow.

mcp_server.py is both the OAuth resource server and the authorization server.
The SDK owns the protocol endpoints (/register, /authorize, /token, PKCE,
metadata) and calls Provider for storage; this module adds the pages in between:

    client → /authorize (SDK) → /oauth/start → Telegram login
           → /oauth/callback → /oauth/consent → [Allow] → client's redirect_uri

Who the user is comes from Telegram's OpenID Connect login
(https://core.telegram.org/bots/telegram-login): its `id` claim is the
telegram_id everything here is keyed by. Garmin login stays in the bot.

What each step defends against:
- A sign-in belongs to the browser that opened it (cookie), so a link to
  somebody else's half-finished sign-in is useless.
- Anyone can register a client under any name, so consent is asked every time
  and the page shows where the access goes, not just what the app calls itself.
- Only a POST with the page's one-time token counts as Allow, and the page
  can't be framed.

Needs TELEGRAM_OIDC_CLIENT_ID and TELEGRAM_OIDC_CLIENT_SECRET (BotFather → bot →
Login Widget, with <MCP_PUBLIC_URL>/oauth/callback as an allowed URL). Without
them mcp_server.py runs on /mcp keys alone.
"""

import base64
import hashlib
import html
import json
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

import httpx2
import jwt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

import mcp_oauth_store as store
import user
from audit import log_auth_event
from i18n import t
from prefs import resolve as resolve_prefs

BOT_URL = "https://t.me/HeyGarminBot"
CALLBACK_PATH = "/oauth/callback"

_LOOPBACK = ("localhost", "127.0.0.1", "[::1]", "::1")
# Desktop apps register private schemes (cursor://...), so this is a deny-list:
# the ones a browser would run or open itself.
_BAD_SCHEMES = ("javascript", "data", "vbscript", "file", "blob", "about", "filesystem", "view-source")
_MAX_CLIENT_JSON = 8192


# --- Telegram OpenID Connect -----------------------------------------------------


class TelegramLoginError(Exception):
    """Telegram sign-in failed. The message is for the log, not the page."""


class TelegramLogin:
    ISSUER = "https://oauth.telegram.org"
    AUTH_URL = f"{ISSUER}/auth"
    TOKEN_URL = f"{ISSUER}/token"
    JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
    KEYS_TTL_S = 3600

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str, transport=None):
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._transport = transport  # tests
        self._keys: jwt.PyJWKSet | None = None
        self._keys_at = 0.0

    def auth_url(self, state: str, verifier: str) -> str:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return f"{self.AUTH_URL}?" + urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": self._redirect_uri,
                "response_type": "code",
                "scope": "openid profile",  # profile carries the `id` claim
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )

    async def identify(self, code: str, verifier: str) -> tuple[int, str]:
        """Exchange the callback's code; returns (telegram_id, display name)."""
        try:
            async with httpx2.AsyncClient(timeout=10, transport=self._transport) as http:
                r = await http.post(
                    self.TOKEN_URL,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self._redirect_uri,
                        "client_id": self._client_id,
                        "code_verifier": verifier,
                    },
                    auth=(self._client_id, self._client_secret),
                )
                if r.status_code != 200:
                    raise TelegramLoginError(f"token endpoint returned {r.status_code}")
                id_token = r.json()["id_token"]
                key = await self._key(http, jwt.get_unverified_header(id_token).get("kid"))
            claims = jwt.decode(
                id_token,
                key.key,
                algorithms=["RS256", "ES256"],  # never the token's own choice
                audience=self._client_id,
                issuer=self.ISSUER,
                leeway=30,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except TelegramLoginError:
            raise
        except Exception as e:
            # Class name only: exception bodies can echo the token.
            raise TelegramLoginError(type(e).__name__) from e
        try:
            # `id`, not `sub`: sub is a separate identifier, not the Telegram user id.
            uid = int(claims["id"])
        except (KeyError, TypeError, ValueError) as e:
            raise TelegramLoginError(f"no usable id claim in {sorted(claims)}") from e
        return uid, str(claims.get("name") or claims.get("preferred_username") or uid)

    async def _key(self, http: httpx2.AsyncClient, kid: str | None) -> jwt.PyJWK:
        for fresh in (False, True):  # an unknown kid means the keys rotated: refetch once
            if fresh or self._keys is None or time.monotonic() - self._keys_at > self.KEYS_TTL_S:
                r = await http.get(self.JWKS_URL)
                r.raise_for_status()
                self._keys, self._keys_at = jwt.PyJWKSet.from_dict(r.json()), time.monotonic()
            for key in self._keys.keys:
                if key.key_id == kid:
                    return key
        raise TelegramLoginError("id_token signed with an unknown key")


# --- OAuth provider the SDK's endpoints call ---------------------------------------


class Client(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        """Any port on a registered loopback URI (RFC 8252 §7.3): command-line
        clients listen on a random port and reuse their registration."""
        if redirect_uri is not None and _is_loopback(redirect_uri):
            wanted = _without_port(redirect_uri)
            if any(_is_loopback(u) and _without_port(u) == wanted for u in self.redirect_uris or []):
                return redirect_uri
        return super().validate_redirect_uri(redirect_uri)

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        # One kind of access, spelled out on the consent page; scopes narrow nothing.
        return requested_scope.split() if requested_scope else None


def _is_loopback(uri: AnyUrl) -> bool:
    return uri.scheme == "http" and uri.host in _LOOPBACK


def _without_port(uri: AnyUrl) -> tuple:
    return uri.host, uri.path, uri.query, uri.fragment


def _redirect_allowed(uri: AnyUrl) -> bool:
    if uri.fragment or uri.username or uri.password:
        return False
    if uri.scheme == "http":
        return _is_loopback(uri)
    return uri.scheme not in _BAD_SCHEMES


def display_name(raw: str | None) -> str:
    """The app's self-chosen name, minus anything that could restyle the page or a chat message."""
    text = "".join(c for c in raw or "" if unicodedata.category(c)[0] != "C" and c not in "`*_~|[]<>")
    return re.sub(r"\s+", " ", text).strip()[:48] or "MCP client"


class Provider:
    """OAuthAuthorizationServerProvider over mcp_oauth_store."""

    def __init__(self, public_url: str, resource_url: str, verify_token):
        self._public_url = public_url
        self._resource_url = resource_url
        self._verify_token = verify_token

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not all(_redirect_allowed(u) for u in client_info.redirect_uris or []):
            raise RegistrationError("invalid_redirect_uri", "redirect_uris must be https, loopback http or an app scheme")
        info = client_info.model_dump(mode="json", exclude_none=True)
        if len(json.dumps(info)) > _MAX_CLIENT_JSON:
            raise RegistrationError("invalid_client_metadata", "client metadata is too large")
        await store.save_client(client_info.client_id, info)

    async def get_client(self, client_id: str) -> Client | None:
        info = await store.get_client(client_id)
        return Client.model_validate(info) if info else None

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self._resource_url:
            raise AuthorizeError("invalid_target", f"this server only issues tokens for {self._resource_url}")
        pid = await store.create_pending(
            {
                "client_id": client.client_id,
                "client_name": display_name(client.client_name),
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "code_challenge": params.code_challenge,
                "state": params.state,
                "scopes": params.scopes or [],
                "telegram_verifier": secrets.token_urlsafe(48),
                "browser": None,
                "telegram_id": None,
            }
        )
        return f"{self._public_url}/oauth/start?" + urlencode({"s": pid})

    async def load_authorization_code(self, client, authorization_code: str) -> AuthorizationCode | None:
        doc = await store.get_code(authorization_code)
        if doc is None or doc["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=doc["scopes"],
            expires_at=time.time() + 60,  # the store already refused an expired one
            client_id=doc["client_id"],
            code_challenge=doc["code_challenge"],
            redirect_uri=doc["redirect_uri"],
            redirect_uri_provided_explicitly=doc["redirect_uri_provided_explicitly"],
            resource=self._resource_url,
            subject=str(doc["telegram_id"]),
        )

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        doc = await store.take_code(authorization_code.code)  # atomic: a code works once
        if doc is None:
            raise TokenError("invalid_grant", "authorization code does not exist")
        access, refresh = await store.create_grant(
            doc["telegram_id"], doc["client_id"], doc["client_name"], doc["scopes"]
        )
        await log_auth_event(doc["telegram_id"], "mcp_app_connect", detail=doc["client_name"])
        return _token(access, refresh, doc["scopes"])

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        grant = await store.find_by_refresh(refresh_token)
        if grant is None or grant["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=grant["client_id"],
            scopes=grant["scopes"],
            subject=str(grant["telegram_id"]),
        )

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        tokens = await store.rotate(refresh_token.token)
        if tokens is None:
            raise TokenError("invalid_grant", "refresh token does not exist")
        return _token(*tokens, refresh_token.scopes)

    async def load_access_token(self, token: str) -> AccessToken | None:
        # Every bearer credential, /mcp keys included: the SDK takes a provider
        # or a verifier, not both.
        return await self._verify_token(token)

    async def revoke_token(self, token) -> None:
        # /revoke is off: the SDK's handler rejects public clients, which is what
        # MCP clients are. Users disconnect apps in the bot (/mcp).
        raise NotImplementedError


def _token(access: str, refresh: str, scopes: list[str]) -> OAuthToken:
    return OAuthToken(
        access_token=access,
        token_type="Bearer",
        expires_in=int(store.ACCESS_TTL.total_seconds()),
        refresh_token=refresh,
        scope=" ".join(scopes) or None,
    )


# --- pages -------------------------------------------------------------------------

_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # No form-action: browsers apply it to the redirect after the POST too, which
    # would block the way back to the client. Everything on the page is escaped.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
}

_PAGE = """<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Hey Garmin</title>
<style>
:root{{color-scheme:light dark;--bg:#f3f5f7;--card:#fff;--text:#15202b;--muted:#5b6975;--line:#dce2e7;--accent:#0b6bcb}}
@media(prefers-color-scheme:dark){{:root{{--bg:#0f1418;--card:#1a2127;--text:#eef2f5;--muted:#9aa8b3;--line:#303a42;--accent:#2f86dd}}}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:16px;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,sans-serif}}
main{{width:100%;max-width:420px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:28px}}
.brand{{color:var(--muted);font-size:14px;margin:0 0 12px}}
h1{{font-size:21px;line-height:1.3;margin:0 0 16px;overflow-wrap:anywhere}}
p,ul{{margin:0 0 14px}} ul{{padding-left:20px}}
dl{{margin:0 0 20px;padding:12px 0 0;border-top:1px solid var(--line);font-size:14px}}
dt{{color:var(--muted)}} dd{{margin:0 0 8px;overflow-wrap:anywhere}}
form{{display:flex;gap:10px}}
button,.button{{flex:1;min-height:44px;padding:10px 14px;border-radius:8px;border:1px solid var(--line);background:transparent;color:inherit;font:inherit;font-weight:600;cursor:pointer;text-align:center;text-decoration:none;display:block}}
.primary{{background:var(--accent);border-color:var(--accent);color:#fff}}
:focus-visible{{outline:3px solid var(--accent);outline-offset:2px}}
.note{{color:var(--muted);font-size:14px;margin:16px 0 0}}
</style></head><body><main><p class="brand">Hey Garmin</p>{body}</main></body></html>"""


def _page(lang: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(lang=lang, body=body), status_code=status, headers=_HEADERS)


def _browser_lang(request: Request) -> str:
    """Before we know the user: Russian if the browser prefers it, else English."""
    return "ru" if request.headers.get("accept-language", "").lower().startswith("ru") else "en"


def _message(lang: str, msg_id: str, status: int) -> HTMLResponse:
    return _page(
        lang,
        f"<h1>{html.escape(t(lang, msg_id + '-title'))}</h1><p>{html.escape(t(lang, msg_id + '-text'))}</p>",
        status,
    )


@dataclass
class SignIn:
    """The browser half of the flow. `routes` is mounted by mcp_server.py."""

    public_url: str
    telegram: TelegramLogin
    routes: list[tuple[str, list[str], object]] = field(init=False)

    def __post_init__(self):
        self._secure = self.public_url.startswith("https://")
        # __Host-: only this exact host can set it, so no sibling domain can plant one.
        self._cookie = "__Host-hg_signin" if self._secure else "hg_signin"
        self.routes = [
            ("/oauth/start", ["GET"], self.start),
            (CALLBACK_PATH, ["GET"], self.callback),
            ("/oauth/consent", ["GET", "POST"], self.consent),
        ]

    async def start(self, request: Request) -> Response:
        """Tie the sign-in to this browser and send it to Telegram."""
        pid = request.query_params.get("s", "")
        browser = request.cookies.get(self._cookie) or secrets.token_urlsafe(32)
        pending = await store.bind_pending(pid, browser)
        if pending is None:
            return _message(_browser_lang(request), "oauth-expired", 400)
        response = RedirectResponse(
            self.telegram.auth_url(pid, pending["telegram_verifier"]), status_code=302, headers=_HEADERS
        )
        # Lax, not Strict: Telegram's redirect back is a cross-site navigation.
        response.set_cookie(
            self._cookie,
            browser,
            max_age=int(store.PENDING_TTL.total_seconds()),
            path="/",
            secure=self._secure,
            httponly=True,
            samesite="lax",
        )
        return response

    async def callback(self, request: Request) -> Response:
        """Back from Telegram: find out who this is, then ask for consent."""
        lang = _browser_lang(request)
        pid = request.query_params.get("state", "")
        browser = request.cookies.get(self._cookie, "")
        pending = await store.get_pending(pid, browser)
        if pending is None:
            return _message(lang, "oauth-expired", 400)
        if pending["telegram_id"] is None:
            code = request.query_params.get("code")
            if not code:
                return _message(lang, "oauth-telegram-failed", 400)
            try:
                uid, name = await self.telegram.identify(code, pending["telegram_verifier"])
            except TelegramLoginError as e:
                print(f"[mcp oauth] telegram sign-in failed: {e}", flush=True)
                return _message(lang, "oauth-telegram-failed", 502)
            await store.sign_in_pending(pid, browser, uid, display_name(name), secrets.token_urlsafe(32))
        return RedirectResponse(
            f"{self.public_url}/oauth/consent?" + urlencode({"s": pid}), status_code=303, headers=_HEADERS
        )

    async def consent(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else {}
        pid = str(form.get("s") or request.query_params.get("s", ""))
        browser = request.cookies.get(self._cookie, "")
        pending = await store.get_pending(pid, browser)
        if pending is None or pending["telegram_id"] is None:
            return _message(_browser_lang(request), "oauth-expired", 400)

        account = await user.get_user(pending["telegram_id"])
        lang = resolve_prefs(account["prefs"])["lang"] if account and account.get("prefs") else _browser_lang(request)
        decision = form.get("decision")
        if decision not in ("allow", "deny"):
            if not account or not user.has_garmin_auth(account):
                return self._needs_garmin(lang)
            return self._ask(lang, pid, pending)
        if decision == "allow" and (not account or not user.has_garmin_auth(account)):
            return self._needs_garmin(lang)

        pending = await store.take_pending(pid, browser, str(form.get("csrf", "")))
        if pending is None:
            return _message(lang, "oauth-expired", 400)
        if decision == "deny":
            result = {"error": "access_denied"}
        else:
            kept = ("client_id", "client_name", "redirect_uri", "redirect_uri_provided_explicitly",
                    "code_challenge", "scopes", "telegram_id")
            result = {"code": await store.create_code({k: pending[k] for k in kept})}
        return RedirectResponse(
            construct_redirect_uri(pending["redirect_uri"], **result, state=pending["state"]),
            status_code=303,
            headers=_HEADERS,
        )

    def _needs_garmin(self, lang: str) -> HTMLResponse:
        return _page(
            lang,
            f"<h1>{html.escape(t(lang, 'oauth-no-garmin-title'))}</h1>"
            f"<p>{html.escape(t(lang, 'oauth-no-garmin-text'))}</p>"
            f'<a class="button primary" href="{BOT_URL}" target="_blank" rel="noopener">'
            f"{html.escape(t(lang, 'oauth-open-bot'))}</a>",
            403,
        )

    def _ask(self, lang: str, pid: str, pending: dict) -> HTMLResponse:
        target = urlsplit(pending["redirect_uri"])
        if target.scheme == "http":
            destination = t(lang, "oauth-this-computer")
        elif target.scheme == "https":
            destination = target.netloc
        else:
            destination = f"{target.scheme}://"

        def e(msg_id: str, **args) -> str:
            return html.escape(t(lang, msg_id, **args))

        return _page(
            lang,
            f"<h1>{e('oauth-ask-title', app=pending['client_name'])}</h1>"
            f"<p>{e('oauth-ask-can')}</p>"
            f"<ul><li>{e('oauth-ask-create')}</li><li>{e('oauth-ask-read')}</li></ul>"
            f"<p>{e('oauth-ask-cannot')}</p>"
            f"<dl><dt>{e('oauth-ask-account')}</dt><dd>{html.escape(pending['name'])}</dd>"
            f"<dt>{e('oauth-ask-destination')}</dt><dd>{html.escape(destination)}</dd></dl>"
            '<form method="post" action="/oauth/consent">'
            f'<input type="hidden" name="s" value="{html.escape(pid)}">'
            f'<input type="hidden" name="csrf" value="{html.escape(pending["csrf"])}">'
            f'<button name="decision" value="deny">{e("oauth-deny")}</button>'
            f'<button class="primary" name="decision" value="allow">{e("oauth-allow")}</button></form>'
            f'<p class="note">{e("oauth-ask-note")}</p>',
        )

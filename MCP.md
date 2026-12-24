# MCP server for Grok Bot

Researched 2026-12-11. Status (2026-12-24): **live on Railway** with per-user
keys from the bot's `/mcp` command, verified with Claude Code as the client.
Left in phase 1: the shared Redis lock, `get_history`, `get_prefs`/`set_prefs`.
OAuth (phase 3) is built; it turns on when the Telegram login variables are set
(see "Phase 3").

## Build plan

| Phase | What | Status |
|---|---|---|
| 0 — prototype | `mcp_server.py`: Streamable HTTP, bearer **dev keys from env** (`MCP_DEV_KEYS`), tools `whoami` / `get_usage` / `preview_workout` / `create_workout` (refused unless `MCP_ALLOW_UPLOAD=1`), in-process single-flight; in-memory + ASGI tests; Claude Code connected | ✅ 2026-12-11 |
| 1 — real users | ✅ per-user keys: `/mcp` (issue/replace), `/mcp revoke`, revoked on `/logout`; SHA-256 in their own `mcp_keys` collection (`mcp_keys.py`); `KeyVerifier` checks dev keys then Mongo; `scripts/mcp_issue_key.py`. **Still to do:** Redis single-flight lock shared with `bot.py`; `get_history`, `get_prefs`/`set_prefs`; `source: "mcp"` in workout logs | keys ✅ 2026-12-24 |
| 2 — deploy | Railway service (code ready: `PORT`, `/healthz`, Host allow-list), public HTTPS route, `MCP_PUBLIC_URL`, smoke test against prod, Grok Bot custom connector | live, tested with Claude Code ✅ 2026-12-24; Grok Bot connector not tried |
| 3 — OAuth | authorization server + Telegram OpenID Connect login: `mcp_oauth.py` (pages, SDK provider), `mcp_oauth_store.py` (Mongo) | code ✅ 2026-12-24, tested locally with Claude Code; needs the BotFather setup below |

## Running the prototype locally

```bash
# Mongo is required: startup creates the mcp_keys indexes (docker compose up -d mongo).
# Redis isn't, with RATE_LIMIT_DISABLED=1.
RATE_LIMIT_DISABLED=1 MCP_DEV_KEYS="$KEY:<telegram_id>" uv run python mcp_server.py
claude mcp add --transport http --scope local hey-garmin-local http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer $KEY"
claude mcp list            # → hey-garmin-local ... ✔ Connected
```

Then, in a new Claude Code session: "preview this workout: 10' WU, 6x400 @ 3:50 r90s, CD".

### Prototype findings

- **The SDK is `mcp` 2.x** (pinned `>=2.3,<3`). FastMCP was renamed to
  `mcp.server.mcpserver.MCPServer`; v1 examples (`mcp.server.fastmcp`) don't
  import. Tests use `from mcp import Client` (in-memory) and
  `streamable_http_client(url, http_client=httpx2.AsyncClient(...))`. The
  SDK ships its own `httpx2`.
- **Auth goes through the SDK's `TokenVerifier` seam**: `AccessToken.subject`
  carries the telegram_id and tools read it with `get_access_token()`. Phase 1
  and phase 3 swap the verifier, not the tools. `AuthSettings.issuer_url` is
  required even without an authorization server.
- **Return TypedDicts, not `dict`.** A bare `dict` return gives no
  `structuredContent`/`outputSchema`; TypedDicts give both.
- **Tool errors** come back as `is_error` with the SDK's prefix
  `"Error executing tool <name>: "` before our `<failure_code>: hint`.
- **ASGI tests:** run the app lifespan inside the test task (an async context
  manager, not an async fixture), or anyio raises "exit cancel scope in a
  different task".
- One unexplained `parse_timeout` on the very first live `preview_workout`
  (the next three succeeded in ~3s). Failed previews are
  now in `workout_logs` (`preview: true`), like failed uploads.


Goal: let Grok Bot (xAI's agent app) and grok.com connectors turn free-text
workouts into Garmin workouts using this bot's existing pipeline, through a
remote MCP server.

---

## Why it's a thin layer

`workout_service.process_workout()` already holds the whole use case (quota →
Jev gate → parse → prefs.apply → decrypt token → upload with one refresh
retry → log). It never sees a Telegram `Message` and returns a typed
`Outcome`. `workout_service.preview_workout()` is the same path up to the
upload, so previews are gated, charged, refunded and logged by the same rules. An MCP server is a second front-end beside `bot.py` and reuses it
unchanged.

**Garmin login stays in Telegram.** No Garmin password ever passes through MCP.
The MCP server acts only for users who already logged in through the bot.

---

## What Grok accepts (docs.grok.com, checked 2026-12-11)

- **Transport:** Streamable HTTP is the default. HTTP+SSE is a fallback.
  Must be a public HTTPS URL; Grok rejects localhost and private addresses.
- **Auth (Grok Bot):** OAuth 2.1 + PKCE + refresh, with either a
  pre-registered client ID/secret or Dynamic Client Registration (DCR); also
  Client ID Metadata Documents (CIMD), and static bearer tokens or custom
  headers. Tokens stay on xAI's connector backend.
  The grok.com connectors page doesn't list auth types, so header support
  there is **unverified**.
- **Tool features:** `structuredContent`, `outputSchema`, annotations
  (`readOnlyHint` etc.), and confirm/form elicitations shown as approval
  cards in the chat.
- **Separate setup:** Grok Bot and grok.com connectors are configured
  separately. On team plans the team's connector policy applies, and an
  admin may have to provision or allow the server.
- **xAI API:** remote MCP also works through the xAI SDK and the Responses
  API (`allowed_tools` restricts the tool list; `require_approval` isn't
  supported). Useful for scripted end-to-end tests (see Testing).

Sources: [Grok Bot MCP](https://docs.grok.com/grok-bot/mcp),
[Connectors](https://docs.grok.com/grok/connectors),
[Tunneling](https://docs.grok.com/grok/connectors/custom-mcp-tunneling),
[Remote MCP API](https://docs.grok.com/developers/tools/remote-mcp),
[Teams](https://docs.grok.com/grok-bot/teams-and-enterprises).

---

## Tools

Agents learn the JSON format from the tool list itself: MCP sends each tool's
description and JSON Schema (with examples) to every client, so there is no
separate API doc or skill to keep in sync.

| Tool | Backed by | Annotations | Notes |
|---|---|---|---|
| `create_workout(plan_text)` | `workout_service.process_workout` | `readOnlyHint: false` | Maps `Success` to `{workout_id, url: garmin.workout_url(id)}` and `Failure` to an `isError` result with the `FailureCode` value plus a short explanation Grok can act on (e.g. `auth_expired` → "re-login in @HeyGarminBot"; `rate_limited` → window + retry-after). |
| `preview_workout(plan_text)` | `workout_service.preview_workout` | read-only | Returns the workout JSON that would be uploaded. Consumes quota (the LLM call is billed); text that isn't a workout is rejected and refunded. |
| `get_usage()` | `rate_limiter.get_user_stats` | read-only | Same data as `/stats`. |
| `get_history(limit=10)` | `workout_log.get_user_workout_history` | read-only | Prompt, workout ID, error, timestamp. |
| `get_prefs()` | `prefs.resolve(user["prefs"])` | read-only | |
| `set_prefs(**partial)` | `prefs.is_valid` + `user.set_prefs` | `readOnlyHint: false` | **Merge** over stored prefs, exactly like `PUT /api/prefs`. Never require, rename or repurpose a key (see CLAUDE.md, Mini App compatibility). |
| `create_workout_from_json(workout)` | `workout_service.upload_structured` | `readOnlyHint: false` | The client model writes the JSON itself, so there's no LLM call on our side. Schema and field docs: `workout_input.py` (strict: unknown keys are errors). Prefs, conversion and logging as for text. Consumes quota, to bound uploads by a looping agent; invalid JSON is rejected before quota. |
| `preview_workout_from_json(workout)` | `workout_service.preview_structured` | read-only | The same JSON with the user's prefs applied. No LLM, no upload, **no quota**. |

`process_workout` hooks:
- `on_accepted` and `notify(Progress.SESSION_REFRESHED)` → MCP progress
  notifications (or no-ops at first).
- The `lang` pref is irrelevant for MCP: return machine-readable codes and
  English text, and let Grok word the reply.

### What carries over unchanged

- **Quota** is keyed by `telegram_id`, so Telegram + MCP share one budget.
  The refund rules (refund only if nothing was billed and the failure was
  ours) apply as-is.
- **Logging:** `log_workout_request` records MCP requests too, previews with
  `preview: true`. Consider a `source: "mcp"` field (additive, optional) to
  split stats.

### What has to change

- **Single-flight.** `bot.py` keeps one in-flight workout per user in the
  in-process `_active_notice` dict, and the MCP server has its own `_inflight`
  set. Neither sees the other, so a user can run one workout in Telegram and
  one through MCP at the same time. Planned: a Redis lock
  (`SET inflight:{uid} NX EX 120`) in a shared helper, used by both front-ends,
  with an immediate "already processing" error for a busy user.

  Not a blocker for uploads. Quota is consumed atomically in Redis, and
  `user.update_garmin_token` writes only the token, and only if the one it
  replaces is still stored. So the first of two concurrent refreshes wins, and
  a `/logout`, new login or settings change mid-upload is kept. The lock alone
  would not give that, since those don't take it.

---

## Identity & auth

Everything must resolve to a `telegram_id`: the Garmin token is
AES-GCM-encrypted with AAD bound to it (`token_crypto._aad`).

### Phase 1 — per-user API key (done)

- `/mcp` generates `hgb_<48 hex chars>` (192 random bits), shows it once, and
  stores its SHA-256 as `key_hash` with `created_at` in the **`mcp_keys`**
  collection (`mcp_keys.py`), one document per `telegram_id`; `key_hash` and
  `telegram_id` are uniquely indexed. Re-running replaces the key; `/mcp revoke`
  and `/logout` delete it. Its own collection, not the user doc, because
  `save_user` replaces that whole document.
- The user adds a custom connector in Grok Bot: the URL plus the header
  `Authorization: Bearer hgb_…`.
- `KeyVerifier` checks `MCP_DEV_KEYS` first (constant-time compare), then looks
  the hash up in Mongo. Unknown key → 401. User without `garmin_auth*` → a tool
  error telling them to log in through the bot.

### Phase 3 — OAuth 2.1 (browser sign-in)

The user gives the agent only the server URL. The agent registers itself (DCR),
a browser opens, the user signs in with Telegram and taps Allow.

- The MCP server is both resource server and authorization server. The SDK
  serves `/register`, `/authorize`, `/token` and both `/.well-known/` documents;
  `mcp_oauth.Provider` backs them and `mcp_oauth.SignIn` adds `/oauth/start`,
  `/oauth/callback` and `/oauth/consent`. Threats and defences are listed in the
  `mcp_oauth.py` docstring.
- Identity is [Telegram's OpenID Connect login](https://core.telegram.org/bots/telegram-login),
  not the archived Login Widget: it needs its own client secret rather than the
  bot token. The Telegram user id is the `id` claim (scope `profile`), not `sub`.
- Access tokens (`hgo_…`) last 1 hour. Refresh tokens (`hgr_…`) are single-use,
  with 60 s of grace for retries; a later reuse deletes the grant. An app unused
  for 90 days is signed out. Only hashes are stored.
- One grant per connected app. `/mcp` in the bot lists them with a Disconnect
  button each; `/logout` deletes them all.
- `/mcp` keys keep working beside it, for clients without a browser sign-in.
- Not supported: Client ID Metadata Documents (clients fall back to DCR) and
  `/revoke` (the SDK's handler rejects clients without a secret, which most are).

**Setup**
1. @BotFather mini app → the bot → *Login Widget* → Allowed URLs: add
   `<MCP_PUBLIC_URL>/oauth/callback`. BotFather shows a Client ID and Secret.
2. `mcp` service: `TELEGRAM_OIDC_CLIENT_ID`, `TELEGRAM_OIDC_CLIENT_SECRET`. Both or
   neither: with one of them the server refuses to start. Unset turns OAuth off
   and refuses its tokens.
3. Bot service: `MCP_OAUTH_ENABLED=1` and `MCP_PUBLIC_URL`. `/mcp` then explains the
   browser sign-in and lists apps, and `/mcp key` issues a key. Unset, `/mcp`
   issues a key as before.

**Test:** `tests/test_mcp_oauth.py` runs the whole flow against a real `mongod`
(skipped if it isn't installed) and a mocked Telegram. With a real client:
`claude mcp add --transport http <name> <url>/mcp`, then `claude mcp login <name>`.

---

## Hosting

- Official `mcp` Python SDK **2.x** (`MCPServer`), Streamable HTTP, run
  stateless (`stateless_http=True`, `json_response=True`) so restarts and
  replicas don't break sessions.
- `MCPServer` is ASGI and `webapp_server.py` is aiohttp, so MCP runs as a
  **separate process**: `python mcp_server.py` (uvicorn), sharing Mongo, Redis
  and env with the bot. Startup mirrors the bot's (`rate_limiter.init()`,
  `token_crypto.init()`). It doesn't import Pyrogram.

### Deploying on Railway (researched 2026-12-11)

The bot already runs on Railway from this repo's `Dockerfile` (`CMD python bot.py`).
Add the MCP server as a **second service in the same project**, built from the
same repo and image, with a different start command.

**Service setup (dashboard)**
1. Project → *New* → *GitHub repo* → this repo. Name it `mcp`.
2. *Settings → Source → Branch*: `mcp`. Since 2026-12-24 the **bot** service
   deploys from `mcp` too, so every push there updates the live bot. Switch
   both to `main` after merging.
3. *Settings → Deploy → Custom Start Command*: `python mcp_server.py`. The
   Dockerfile is reused as-is; `mcp` is already in `uv.lock`.
4. *Healthcheck path*: `/healthz` (needs the code change below).
5. *Networking → Generate Domain* → `https://<name>.up.railway.app`, with
   Railway-managed TLS. That URL plus `/mcp` is what Grok and Claude connect
   to. A custom domain (CNAME) can replace it later.
6. Replicas: 1 is enough. Stateless mode allows more, but the phase-0
   single-flight is in-process (phase 1 moves it to Redis).

**Don't add a `railway.json`/`railway.toml` at the repo root.** Railway reads it
by default, so it would also apply to the **bot** service. Config as Code is
also deprecated (still works for existing services until 2027-01-01). Keep
the per-service settings in the dashboard, which is how the bot is set up
today.

**Variables (mcp service)**

| Variable | Value |
|---|---|
| `MONGODB_URI`, `REDIS_URL` | the **same** values as the bot: `${{bot.MONGODB_URI}}` / `${{bot.REDIS_URL}}` reference variables (`bot` = the bot service's name), or move them to shared variables (`${{shared.X}}`). Must be the same Redis, so quota is shared. |
| `TOKEN_ENC_KEY` | `${{bot.TOKEN_ENC_KEY}}`. **Must be identical**, or stored Garmin tokens won't decrypt (`token_unreadable`). |
| `ANTHROPIC_API_KEY`, `WORKOUT_AI_PROVIDER`, `WORKOUT_AI_MODEL`, `OPENROUTER_API_KEY`, `GARMIN_OAUTH_PROXY`, `GARMIN_OAUTH_PROXY_SECRET`, `LLM_*`, `RATE_LIMIT_*` | reference the bot's values, so parsing and limits behave identically. |
| `MCP_HOST` | `0.0.0.0`. The code defaults to `127.0.0.1`, which isn't reachable from Railway's edge. |
| `PORT` | Railway injects it; the code must read it (see below). |
| `MCP_PUBLIC_URL` | `https://${{RAILWAY_PUBLIC_DOMAIN}}` |
| `MCP_DEV_KEYS` | leave unset in prod: users get keys from `/mcp`. Only for local runs. |
| `MCP_ALLOW_UPLOAD` | unset at first (preview only); `1` once previews look right. |

`TELEGRAM_OIDC_CLIENT_ID` and `TELEGRAM_OIDC_CLIENT_SECRET` turn on the browser sign-in
(Phase 3). The bot's own `TELEGRAM_*` variables and `WEBAPP_URL` aren't needed.

**Bot service:** optionally set `MCP_PUBLIC_URL=https://${{mcp.RAILWAY_PUBLIC_DOMAIN}}`
(`mcp` = the MCP service's name) so `/mcp` also shows the connector URL. Both
services create the `mcp_keys` indexes at startup.

**Code changes for Railway** — ✅ done 2026-12-12 in `mcp_server.py`, tested in `tests/test_mcp_server.py`
- Port: `MCP_PORT` → `PORT` → 8000. Railway routes the generated domain to
  the port the service listens on, and `PORT` is the variable it provides.
- Health: unauthenticated `GET /healthz` → `ok`. Custom routes skip both the
  bearer check and the Host allow-list, so Railway's checker (Host
  `healthcheck.railway.app`) gets through. It touches no Mongo or Redis.
- Host validation: the SDK turns on DNS-rebinding protection only when bound
  to localhost. `transport_security()` builds the Host/Origin allow-list
  from `MCP_PUBLIC_URL` for any other bind address, so `/mcp` on another Host
  gets **421**. Without `MCP_PUBLIC_URL` off localhost the server **refuses to
  start**, the same fail-closed policy as `REDIS_URL`/`TOKEN_ENC_KEY`.
- Bind `::` instead of `0.0.0.0` only if something must reach it over
  Railway's private network (legacy environments are IPv6-only). Nothing
  does today: Grok and Claude come in through the public domain.

**Railway limits that matter**
- Edge HTTP: a request closes after **5 min with no data** (max 15 min while
  data flows). Our calls are bounded by `LLM_TIMEOUT_S` (45s) plus the
  Garmin upload, and `json_response=True` means no long-lived SSE stream, so
  we're far inside it.
- Idle HTTP/1.1 keep-alive connections close after 60s. Clients reconnect,
  and stateless mode has no session to lose.
- Header limit 32 KB, so no concern for a bearer header.

**Verify after deploy** (no bot, no Grok)
```bash
curl -s https://<domain>/healthz                                  # 200
curl -s -o /dev/null -w "%{http_code}" -X POST https://<domain>/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'           # 401 without a key
claude mcp add --transport http hey-garmin-prod https://<domain>/mcp \
  --header "Authorization: Bearer $KEY"                           # then ask Claude: "whoami"
```
Then add the same URL plus header as a custom connector in Grok Bot.

Sources: [Config as code reference](https://docs.railway.com/config-as-code/reference),
[Public networking](https://docs.railway.com/public-networking),
[Specs & limits](https://docs.railway.com/networking/public-networking/specs-and-limits),
[Private networking](https://docs.railway.com/networking/private-networking/how-it-works),
[Variables](https://docs.railway.com/variables).

---

## Testing without the Telegram bot or Grok

Nothing below needs Pyrogram, a Telegram account, or Grok. Go from fastest
to most realistic, and stop at the first layer that answers the question.

### 0. Seed a user and a key without the bot

`uv run python scripts/mcp_issue_key.py <telegram_id>` (`--revoke` to delete)
issues a key through the same `mcp_keys.issue()` the `/mcp` command calls, and
prints it once. For a fully local setup, either log in once through
`garmin_cli.py` / `garmin_curl_login.py` and save the token to a test user,
or skip Garmin entirely with the fakes below.

### 1. In-process pytest (seconds, no network, no cost) — the main layer

`tests/test_mcp_server.py`, same style as `tests/test_webapp_server.py`:

- **Protocol + tools:** the SDK's in-memory client connects straight to the
  server object, with no port or subprocess. Newer SDKs: `from mcp import Client`
  then `async with Client(mcp, raise_exceptions=True) as c: await c.call_tool(...)`.
  Older SDKs: `mcp.shared.memory.create_connected_server_and_client_session`.
  Check which one the pinned version has
  ([SDK testing docs](https://py.sdk.modelcontextprotocol.io/testing/)).
- **Fakes:** monkeypatch `workout_service.process_workout` (or, one level
  deeper, `parse_plan` + `upload_parsed_workout`) and `user.get_user`. A
  `fakeredis` limiter (already a dev dependency) exercises real quota
  behaviour.
- **Auth middleware:** build the ASGI app (`mcp.streamable_http_app()` plus
  the bearer middleware) and hit it with `httpx.AsyncClient(transport=ASGITransport(app))`:
  no header / bad key → 401, good key → `tools/list` works.
- **Cases worth pinning:** every `FailureCode` maps to an `isError` result
  with that code; `set_prefs` merges and rejects unknown or non-bool values;
  an older-client test (a key the server doesn't know about is ignored, an
  omitted key keeps its value); the user-without-Garmin-login error; the
  single-flight lock rejects a second concurrent call.

### 2. Local server + MCP Inspector (minutes, manual or scripted)

```bash
uv run python mcp_server.py            # http://127.0.0.1:8000/mcp
npx @modelcontextprotocol/inspector    # web UI: Streamable HTTP, URL, Authorization header
```

CLI mode makes good smoke tests (a failed tool call exits non-zero):

```bash
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp \
  --transport http --header "Authorization: Bearer $KEY" --method tools/list
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp \
  --transport http --header "Authorization: Bearer $KEY" \
  --method tools/call --tool-name get_usage
```

(Check the `--header` flag name against the installed Inspector version;
see the [Inspector CLI docs](https://modelcontextprotocol.io/docs/tools/inspector/cli).)
`preview_workout` parses without touching Garmin; the parse still bills the
LLM. `create_workout` always uploads for real and needs `MCP_ALLOW_UPLOAD=1`.

### 3. A real LLM client locally: Claude Code (no public URL needed)

```bash
claude mcp add --transport http hey-garmin http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer $KEY"
```

Then ask in plain language ("upload 10' WU, 6x400 @ 3:50 r90s, CD"). This tests
what Inspector can't: whether the tool names, descriptions and error texts
lead a model to the right calls and retries.

### 4. Grok without the Grok Bot UI: xAI API remote MCP

Expose the local server (`cloudflared tunnel --url http://127.0.0.1:8000`) and
call the xAI Responses API with an `mcp` tool pointing at the tunnel URL and
the bearer header. This is the closest thing to Grok Bot that can be
scripted, and the cheapest check that Grok's MCP client and our server agree
(transport, auth header, schemas). Last step: add the same URL as a custom
connector in Grok Bot.

---

## Work items

1. Shared Redis single-flight lock; switch `bot.py` to it. (Token writes are
   already safe without it, see "What has to change".)
2. ✅ (partly) `mcp_server.py`: MCPServer app, bearer auth, four of the tools, FailureCode
   → tool-error mapping, uploads gated by `MCP_ALLOW_UPLOAD`.
3. ✅ Key storage in `mcp_keys.py` (own collection); `scripts/mcp_issue_key.py`;
   delete on `/logout`.
4. ✅ `tests/test_mcp_server.py`, `tests/test_mcp_keys.py` (layer 1 above).
5. ✅ `/mcp` bot command (+ locale strings in `locales/*.ftl`); optional Mini App
   button.
6. docker-compose service, public route, deploy; Inspector smoke test against
   prod; add the connector in Grok Bot.
7. ✅ OAuth 2.1 + Telegram login (phase 3). *(Later)* optional `source` field in
   workout logs.

## Open questions

- Does grok.com (not Grok Bot) accept static headers, or only OAuth? This
  decides whether phase 3 is needed for grok.com users.
- Should MCP calls share the Telegram quota or get their own window? The
  default here is to share.

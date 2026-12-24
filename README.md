# Hey Garmin Bot

A Telegram bot that turns free-text running workouts into structured workouts in Garmin Connect. Built with Python and Pyrogram, with an LLM for parsing, MongoDB for storage and Redis for rate limiting.

## Demo

Try it live: [HeyGarminBot on Telegram](https://t.me/HeyGarminBot)

## Features

- **Garmin Login**: Users log in with their Garmin Connect credentials via `/start`. The password is exchanged for a Garmin session token and never stored; the message containing it is deleted from the chat after login.
- **Workout Import**: Once logged in, any workout plan sent as text is parsed by an LLM and uploaded to the user's Garmin Connect account. Messages that aren't a workout can be filtered out before parsing.
- **Workout Settings**: `/settings` opens a Mini App for warm-up and cool-down handling, language and other preferences.
- **AI Agents (MCP)**: Claude, Grok Bot and other agents can create workouts too. See [Connect an AI Agent](#connect-an-ai-agent-mcp).
- **Usage Statistics**: Users can check how much of their quota is used with the `/stats` command.
- **Logout**: Users can remove their Garmin login and disconnect agents with the `/logout` command.
- **Language**: Replies are in Russian by default; `/language` (or `/settings`) switches to English. Copy lives in `locales/*.ftl` ([Fluent](https://projectfluent.org)).
- **Rate Limiting**: Hourly, daily and monthly quotas per user, backed by Redis.
- **Workout Logging**: Prompts and results are logged to MongoDB with processing times and errors, and expire after 90 days by default.

## Connect an AI Agent (MCP)

Claude, Grok Bot and other [MCP](https://modelcontextprotocol.io) clients can create workouts in your Garmin account through the same pipeline as the bot.

1. Log in to Garmin in [the bot](https://t.me/HeyGarminBot) with `/start`. Garmin credentials never pass through MCP.
2. Send `/mcp` to the bot. It replies with the server URL. Add it to your agent as a custom MCP server, for example in Claude Code:
   ```bash
   claude mcp add --transport http hey-garmin <server URL>
   claude mcp login hey-garmin
   ```
3. Your browser opens: sign in with Telegram and tap **Allow**.

Then ask the agent, for example: "Create this workout in Garmin: 10' WU, 6x400 @ 3:50 r90s, CD".

| Tool | What it does | Uses quota |
|---|---|---|
| `create_workout_from_json` | Creates a workout the agent has structured itself | No |
| `preview_workout_from_json` | Checks that JSON and shows what would be uploaded | No |
| `create_workout` | Parses free text with the bot's AI and creates the workout | Yes |
| `preview_workout` | Parses free text and shows the result without uploading | Yes |
| `get_usage` | Shows your quota, shared with the bot | No |
| `whoami` | Shows the linked account and your workout settings | No |

Agents get the JSON schema and examples with the tool list, so they need no extra instructions. Your `/settings` apply to every workout.

In the bot, `/mcp` shows the URL and your connected apps, with a button to disconnect each one. If a client can't sign in through the browser, `/mcp key` issues a key to send as `Authorization: Bearer <key>`, and `/mcp revoke` turns it off.

To run the server yourself, see [MCP.md](MCP.md).

## Tech Stack

- **Language:** Python 3.13, managed with [uv](https://docs.astral.sh/uv/)
- **Telegram:** [Pyrogram](https://docs.pyrogram.org/), with an [aiohttp](https://docs.aiohttp.org/) server for the Mini App
- **LLM:** Anthropic Claude Haiku 5.5 by default, or OpenAI (`WORKOUT_AI_PROVIDER`)
- **MCP:** the official [Python SDK](https://py.sdk.modelcontextprotocol.io/)
- **Database:** MongoDB via [Motor](https://motor.readthedocs.io/)
- **Rate limits and login state:** Redis
- **Containers:** Docker & Docker Compose

## Repository Structure

```text
├── bot.py              # Telegram layer: handlers, single-flighting, user-facing copy
├── workout_service.py  # Core use case: quota → parse → upload → refresh, typed outcomes
├── workout_ai/         # Workout parser: providers, config, and the LLM concurrency gate
├── workout_input.py    # Workout JSON that MCP agents write themselves (strict schema)
├── mcp_server.py       # MCP server for Claude, Grok Bot and other agents (see MCP.md)
├── mcp_oauth.py        # Its browser sign-in: Telegram login and consent page
├── mcp_oauth_store.py  # Connected apps, codes and tokens in MongoDB
├── mcp_keys.py         # Per-user MCP keys, for clients without browser sign-in
├── webapp_server.py    # Serves the settings Mini App and its API
├── webapp/             # The Mini App page
├── prefs.py            # User preferences: catalog, defaults, enforcement
├── locales/            # Bot copy in Russian and English (Fluent)
├── garmin.py           # Garmin Connect login and workout upload
├── token_crypto.py     # Encryption of stored Garmin tokens
├── garmin_convert.py   # Workout JSON to Garmin format converter
├── rate_limiter.py     # Redis-based per-user quotas
├── db.py               # Shared MongoDB client (users, workout logs, audit events)
├── redis_conn.py       # Shared Redis handle (limiter + login session storage)
├── workout_log.py      # MongoDB workout logging
├── user.py             # User CRUD helpers for MongoDB
├── session.py          # Login state between the two prompts (Redis, 5 minutes)
├── workout_schema.json # JSON Schema of the parsed workout
├── SYSTEM_PROMPT.md    # AI prompt for workout parsing
├── evals/              # Multi-provider eval suite for the parser (see evals/README.md)
├── Dockerfile          # Docker image definition
├── docker-compose.yml  # Compose file for bot + MongoDB + Redis
├── pyproject.toml      # Project metadata & dependencies (uv)
├── uv.lock             # Locked, resolved dependency versions (uv)
├── .env                # Environment variables (not checked in)
└── mongo_data/         # Local MongoDB data volume
```

## Getting Started

### Prerequisites

- Docker & Docker Compose installed
- [uv](https://docs.astral.sh/uv/) installed (for local development)
- Telegram Bot credentials: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_BOT_TOKEN`
- An Anthropic API key (or an OpenAI one)

### Environment Variables

Create a `.env` file in the project root:

```dotenv
# Telegram Bot
TELEGRAM_API_ID=123456
TELEGRAM_API_HASH=abcdef1234567890
TELEGRAM_BOT_TOKEN=123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11

# Workout parser. Only the selected provider's key is needed.
ANTHROPIC_API_KEY=sk-ant-...
# WORKOUT_AI_PROVIDER=claude   # or "openai", with OPENAI_API_KEY
# WORKOUT_AI_MODEL=            # overrides the provider's default model

# Not-a-workout pre-gate (optional; TypeSafe Jev via OpenRouter). Unset → gate
# is OFF; set but failing → skipped per message (circuit breaker). Defaults shown.
OPENROUTER_API_KEY=sk-or-...
# JEV_MODEL=typesafe/jev-1.14
# JEV_REJECT_BELOW=0.3
# JEV_TIMEOUT_S=2
# JEV_BREAKER_FAILURES=3
# JEV_BREAKER_COOLDOWN_S=300

# MongoDB
MONGODB_URI=mongodb://mongo:27017

# Redis (required — or set RATE_LIMIT_DISABLED=1 explicitly for local dev)
REDIS_URL=redis://redis:6379/0

# Public HTTPS URL of the settings Mini App (optional; /settings needs it)
# WEBAPP_URL=https://...

# Rate Limiting (optional, defaults shown)
RATE_LIMIT_HOURLY=10
RATE_LIMIT_DAILY=50
RATE_LIMIT_MONTHLY=200

# Token encryption at rest (required — or set TOKEN_ENC_DISABLED=1 explicitly for local dev)
# Generate: python -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"
TOKEN_ENC_KEY=<base64 32-byte key>

# Log retention (optional, defaults shown)
WORKOUT_LOG_RETENTION_DAYS=90
AUTH_EVENTS_RETENTION_DAYS=365
```

The MCP server's variables are listed in [MCP.md](MCP.md).

### Run with Docker Compose

1. Create a host folder for MongoDB data:
   ```bash
   mkdir -p mongo_data
   ```
2. Start the services:
   ```bash
   docker-compose up -d --build
   ```
3. Monitor logs:
   ```bash
   docker-compose logs -f bot
   ```
4. To stop:
   ```bash
   docker-compose down
   ```

### Local Development (without Docker)

1. Install dependencies (creates `.venv` from `uv.lock`):
   ```bash
   uv sync
   ```
2. Start MongoDB on `mongodb://localhost:27017` (`docker compose up -d mongo`). To run without Redis and token encryption, set `RATE_LIMIT_DISABLED=1` and `TOKEN_ENC_DISABLED=1`.
3. Run the bot:
   ```bash
   uv run bot.py
   ```

## Evals

The `evals/` package benchmarks how well different LLM providers parse free-text workouts into the structured workout schema. Each case scores against the known failure modes (dropped paces, mis-budgeted distances, flaky rep counts, rest misplaced outside the repeat).

```bash
uv run python -m evals.run                 # all models with a provider key set
uv run python -m evals.run haiku gpt-5     # filter models by label substring
EVAL_RUNS=3 uv run python -m evals.run     # repeat each case N times (recommended)
```

The reasoning/thinking models are nondeterministic, so use `EVAL_RUNS=3+` before trusting a ranking. See [`evals/README.md`](evals/README.md) for the cases, scoring, models, and how to add a provider.

## Rate Limiting

Per-user quotas protect the LLM provider bill. The defaults are 10 workouts per hour, 50 per day and 200 per month, set with `RATE_LIMIT_*`.

- **Sliding window**: one Redis sorted set per user, checked and incremented atomically.
- **Fails closed**: if Redis is unreachable, requests are refused. Set `RATE_LIMIT_FAIL_OPEN=1` to let them through instead.
- **No silent bypass**: without `REDIS_URL` the bot doesn't start, unless `RATE_LIMIT_DISABLED=1` is set.
- **Refunds**: a request that fails on our side before the LLM is billed doesn't count.
- **What counts**: workouts sent as text, in Telegram or through MCP. JSON workouts from agents don't, because they make no LLM call.

Users check their quota with `/stats`, and a refused request says how long to wait.

## Workout Logging

Workout requests are logged to MongoDB and deleted after `WORKOUT_LOG_RETENTION_DAYS`:

- **Prompt Storage**: Original user input text
- **Result Tracking**: Generated workout JSON and Garmin workout ID
- **Performance Metrics**: Processing time in milliseconds
- **Error Logging**: Full error details for failed requests

## Security Considerations

- **Passwords are never stored** – a Garmin password is only used to get a session token.
- **Tokens are encrypted at rest** – Garmin tokens use AES-GCM with `TOKEN_ENC_KEY`. MCP keys and tokens are stored only as hashes.
- **API Key Protection** – rate limiting bounds LLM spend per user.
- **Environment variables** – do not commit your `.env` or service-account keys to version control. Use volume mounts or secret management in production.
- **Non-root container user** – consider adding a non-root user in your Dockerfile for additional security.

## License

This project is licensed under the MIT License. Feel free to use and modify it for your own purposes!

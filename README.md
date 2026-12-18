# Discord Bot

A self-hosted Discord bot built with `discord.py` that lets server administrators create **custom prefix commands** and **automatic message triggers** at runtime. Everything is stored in PostgreSQL, so commands, triggers, and admins survive restarts.

## Features

- **Dynamic commands** — create commands like `!hello`, `!rules`, or `!vip` without restarting the bot.
- **Message triggers** — auto-respond to message content (no prefix), matched by substring, whole word, exact text, prefix, or regex.
- **Six action types** — `reply`, `embed`, `dm`, `react`, `random`, `role` toggle.
- **Scoped access** — restrict a command or trigger to specific roles, channels, or an entire server.
- **Role-based bot administration** — the bot owner plus a DB-backed admin list manage content.
- **Logging** — command usage and errors are recorded in the `bot_logs` table.
- **Docker deployment** — small Alpine image, non-root user, connects to an existing Postgres container.

## How it works

```
bot.py          Entry point: bot class, DB pool, schema setup, extension loading, logging, error handling
actions.py      Action types: parse arguments at creation time, execute against a message later
scope.py        --role / --channel / --server flag parsing and list-filter helpers
checks.py       admin_only() authorization / permission check
errors.py       NotAuthorized and OutOfScope exceptions
schema.sql      Idempotent database schema (tables, indexes, migrations via ALTER IF NOT EXISTS)
cogs/
  admin.py      !admin add/remove/list — manages bot admins
  dynamic.py    !command add/remove/list/actions — runtime custom commands
  triggers.py   !trigger add/remove/list — message listeners with match cache and cooldown
  utils.py      !ping, !botinfo, !clear
tests/
  test_offline.py  Offline test suite with fake Discord objects and in-memory pool
```

At startup, `Bot.setup_hook()` opens an `asyncpg` pool (retrying 10 times, 3 seconds apart), applies `schema.sql`, and loads the four cogs. Each cog restores its state from PostgreSQL:

- **Admin** caches the `bot_admins` table in memory.
- **Dynamic** reads all `dynamic_commands` and registers each one as a real `discord.py` command.
- **Triggers** reads all `dynamic_triggers`, compiles regex/word matchers, and caches them per guild.

### Authorization model

There are three levels:

1. **Bot owner** — user IDs listed in `OWNER_IDS`. Can do everything, including `!admin add/remove`.
2. **Bot admins** — users stored in `bot_admins` (managed with `!admin add`). Can manage commands, triggers, and run `!clear`.
3. **Everyone** — can run custom commands within their scope, use `!ping`, `!botinfo`, `!command list`, `!command actions`, `!trigger` (usage), and `!trigger list`.

Authorization is checked in one predicate (`checks.admin_only`) so unauthorized users are always rejected silently — the bot behaves as if the command does not exist. Commands scoped to a server or channel are likewise silently ignored outside that scope; a missing required role produces a short message.

### Actions

Actions are shared by dynamic commands and triggers. Each validates its arguments once at creation (`parse`) and executes later against the message (`run`).

| Action | Usage | Notes |
|---|---|---|
| `reply` | `reply <text>` | Sends a plain message via the channel. |
| `embed` | `embed <title> \| <description>` | Title is optional; description required; title max 256 chars. |
| `dm` | `dm <text>` | DMs the invoking user. Replies with a hint if DMs are closed. |
| `react` | `react <emoji> [emoji ...]` | 1–5 emojis; validated at creation time. |
| `random` | `random <option 1> \| <option 2> \| ...` | At least 2 options. |
| `role` | `role <@role \| name \| id>` | Toggles a role on the invoking user. Server-only. |

Text payloads are limited to 2000 characters. All bot messages are sent with `allowed_mentions=none` so user input cannot ping anyone.

Supported placeholders in text payloads: `{user}` (mention), `{username}` (display name), `{server}`, `{channel}`.

`role` refuses to assign:

- `@everyone` and integration-managed roles,
- roles with any of: Administrator, Manage Server, Manage Roles, Manage Channels, Manage Messages, Manage Webhooks, Kick Members, Ban Members, Moderate Members, Mention Everyone,
- roles at or above the bot's own top role.

### Scope restrictions

Restriction flags go immediately after the action name and can be combined:

- `--role <@role | id | "role name">` — any one of the listed roles is enough (max 5 roles).
- `--channel <#channel | id | "channel name">` — allowed channels (max 10 channels). Threads and category children match their parent channel.
- `--server` — pin to the server where the command was added. Any restriction flag implies this.

Any restriction locks the command to the server it was added in. Re-adding a command overwrites it, including clearing restrictions if no flags are passed.

## Commands

Prefix is `!` by default (`BOT_PREFIX`).

### Built-in

| Command | Access | Description |
|---|---|---|
| `!ping` | everyone | Show websocket latency. |
| `!botinfo` | everyone | Uptime, memory, latency, server count, Python and discord.py versions. |
| `!clear <amount>` | admin, server-only | Delete the last 1–100 messages. Bot needs Manage Messages and Read Message History. |
| `!admin add <user>` | owner only | Grant a user bot admin access (mention or ID; bots rejected). |
| `!admin remove <user>` | owner only | Revoke admin access. |
| `!admin list` | admin | List bot admins. |

### Custom commands

| Command | Access | Description |
|---|---|---|
| `!command add <name> <action> [flags] <args>` | admin, server-only | Create or update a custom command. |
| `!command remove <name>` | admin, server-only | Delete a custom command. |
| `!command list [server/role/channel id]` | everyone | List custom commands. Non-admins see only global commands and those of the current server. |
| `!command actions` | everyone | Show available actions, placeholders, and restriction flags. |

Command names must match `[a-z0-9_-]{1,32}`, are lowercased, and cannot shadow a built-in command. Names are unique across the whole bot: adding a command with an existing name replaces it, including its scope.

Examples:

```
!command add hello reply Hi {user} from {server}!
!command add rules embed Rules | No spam {username}
!command add coin random Heads | Tails
!command add vip reply --role VIP --channel #general Welcome!
!command add dmme dm secret for {username}
```

### Triggers

Triggers respond to messages without a prefix. They always belong to the server where they were added and never fire in DMs or on other bots' messages.

| Command | Access | Description |
|---|---|---|
| `!trigger add <match> <pattern> <action> [flags] <args>` | admin, server-only | Add a trigger. Supports `--role` / `--channel` restrictions. |
| `!trigger remove <id>` | admin | Delete a trigger by ID (admins may remove triggers from any server). |
| `!trigger list [server/role/channel id]` | everyone | List triggers. Non-admins see only the current server's triggers. |

Match types (all case-insensitive, checked against the first 500 characters of a message):

- `contains` — substring match.
- `word` — whole-word match.
- `exact` — full message equals the pattern (trimmed).
- `starts` — message starts with the pattern.
- `regex` — Python regex (`re.search`, case-insensitive; invalid regexes are rejected on add and skipped on load).

Patterns are limited to 100 characters. Limits and behavior:

- 5-second cooldown per trigger per channel.
- Maximum 50 triggers per server.
- Only the first matching trigger fires per message.
- Messages that are real commands (e.g. `!ping`) do not fire triggers.

Example:

```
!trigger add word "good morning" reply Morning {user}!
!trigger add regex "^(hi|hey)$" random Hello | Howdy
```

## Setup

### Prerequisites

- Python 3.13 (Docker image uses `python:3.13-alpine`)
- PostgreSQL
- A Discord bot token with the **Message Content** intent enabled in the Discord Developer Portal

### Environment variables

Copy `.env.example` to `.env` and fill in the values:

| Variable | Default | Purpose |
|---|---|---|
| `DISCORD_TOKEN` | — (required) | Bot token. |
| `BOT_PREFIX` | `!` | Command prefix. |
| `OWNER_IDS` | empty | Space- or comma-separated Discord user IDs granted owner access. |
| `DB_HOST` | `db` | PostgreSQL host. |
| `DB_PORT` | `5432` | PostgreSQL port. |
| `POSTGRES_USER` | `botuser` | PostgreSQL user. |
| `POSTGRES_PASSWORD` | — | PostgreSQL password. |
| `POSTGRES_DB` | `botdb` | Database name. |
| `DB_POOL_MAX` | `2` | Maximum asyncpg pool connections. |
| `DISCORD_PROXY` | empty | Optional HTTP(S) proxy for Discord traffic. |
| `DB_NETWORK` | — (compose only) | Name of the external Docker network containing the existing Postgres container. |

### Docker (recommended)

Postgres is expected to be running as an existing container on an external Docker network:

```
# .env
DB_NETWORK=your_postgres_network
DB_HOST=your_postgres_container
...
```

Then:

```bash
docker compose up -d --build
```

The container joins both the default network (for Discord access) and `dbnet` (the external `DB_NETWORK`). The image runs as the non-root `botuser`.

### Local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then edit
python bot.py
```

## Database

`schema.sql` is applied automatically at every startup and is idempotent (`CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`).

- `dynamic_commands` — custom commands: name, action type, payload, required roles, guild, channels.
- `dynamic_triggers` — triggers: guild, match type, pattern, action, payload, author, allowed roles/channels, creation time.
- `bot_logs` — command and trigger activity: level, command/trigger name, user ID, timestamp.
- `bot_admins` — users with admin access.

## Logging & errors

- Every command invocation is logged to `bot_logs` as `INFO`.
- Denied admin attempts are logged as `WARNING` and ignored silently.
- User input errors (bad arguments, cooldowns, missing permissions) are logged as `WARNING` and answered with a short usage/error message.
- Unexpected failures are logged as `ERROR` with a traceback and answered with a generic error message.
- Unknown commands, out-of-scope commands, and unauthorized users get no response at all.

## Tests

The offline test suite runs the real `discord.py` cogs against fake Discord objects and an in-memory fake pool. It does not contact Discord or PostgreSQL.

```bash
python tests/test_offline.py
```

It prints `PASS`/`FAIL` per check and a summary. Note that SQL syntax and `schema.sql` are not exercised by these tests.

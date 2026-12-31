# Kahya

A self-hosted Discord bot built with `discord.py` that lets the bot owner and bot admins create **custom prefix commands** and **automatic message triggers** at runtime. It stores everything in PostgreSQL, MySQL/MariaDB, or a local SQLite file (selected with `DB_TYPE`), so commands, triggers, and admins survive restarts.

## Features

- **Dynamic commands** — create commands like `!hello`, `!rules`, or `!vip` without restarting the bot. Run supported actions with `/run`.
- **Slash commands** — use Discord's command picker for bot administration, command and trigger management, and utilities.
- **Message triggers** — auto-respond to message content (no prefix), matched by substring, whole word, exact text, prefix, or regex.
- **Scheduled messages** — post daily announcements or recurring reminders in a server text channel.
- **Ten action types** — `reply`, `embed`, `dm`, `dmusers`, `dmrole`, `react`, `random`, `role` toggle, `giverole`, `embedbutton`.
- **Scoped access** — restrict a command or trigger to specific roles, channels, or an entire server.
- **User-based bot administration** — the bot owner(s) and users in the bot-wide `bot_admins` table manage content. No server permission is required, and Discord's Administrator permission alone grants no bot admin access.
- **Logging** — command usage and errors are recorded in the `bot_logs` table.
- **PostgreSQL, MySQL, or SQLite** — choose the backend with `DB_TYPE`; SQLite needs no database server and keeps everything in one database file (SQLite's `-wal`/`-shm` side files appear next to it while the bot runs).
- **Docker deployment** — small Alpine image, non-root user, connects to an existing Postgres/MySQL container or a mounted SQLite volume.

## How it works

```
bot.py            Entry point: bot class, extension loading, logging, error handling
db.py             Database layer: PostgreSQL, MySQL, and SQLite backends behind one async interface
actions.py        Action types: parse arguments at creation time, execute against a message later
buttons.py        Persistent embed-button item and interaction adapter for running actions on click
help.py           Embed-based !help command and category dropdown
scope.py          --role / --channel / --server flag parsing and list-filter helpers
checks.py         admin_only() authorization / permission check
errors.py         NotAuthorized and OutOfScope exceptions
schema.sql        PostgreSQL schema (idempotent; tables, indexes, migrations)
schema_sqlite.sql SQLite schema (JSON list columns, INTEGER PRIMARY KEY)
schema_mysql.sql  MySQL/MariaDB schema (JSON list columns, InnoDB, utf8mb4)
cogs/
  admin.py        !admin add/remove/list — manages bot admins
  dynamic.py      command add/remove/list/actions, /run, and persistent button clicks
  schedules.py    schedule add/list/remove and recurring channel delivery
  triggers.py     !trigger add/remove/list — message listeners with match cache and cooldown
  utils.py        !ping, !botinfo, !clear
tests/
  test_offline.py    Cog tests with fake Discord objects and an in-memory fake DB
  test_db.py         Backend and ownership tests: real SQLite file + fake PostgreSQL/MySQL drivers
  test_mysql.py      MySQL backend tests with a fake aiomysql driver
  test_sqlite_e2e.py End-to-end cog tests against a real SQLite file
  test_buttons.py    giverole/embedbutton and persistent button click tests (real SQLite file)
  test_help.py       embed-based help command and category dropdown tests
  test_slash.py      slash invocation, autocomplete, and sync tests with mocked Discord and DB
  test_schedules.py  schedule commands, timing, and delivery recovery with a controlled clock
```

At startup, `Bot.setup_hook()` creates the backend selected by `DB_TYPE` (`postgres`, `sqlite`, or `mysql`), applies its schema, and loads the five cogs. The bot uses `postgres` by default when run directly (the base Compose file defaults to `sqlite`). The PostgreSQL and MySQL backends make up to 10 connection attempts, 3 seconds apart (about 30 seconds), and then stop with an error. PostgreSQL fails immediately without any connection attempts if `DB_HOST` is missing or blank. Each cog restores its state from the database:

- **Admin** caches the `bot_admins` table in memory.
- **Schedules** waits for Discord readiness and checks for due posts every 30 seconds.
- **Dynamic** reads all `dynamic_commands` and registers each one as a real `discord.py` command.
- **Triggers** reads all `dynamic_triggers`, compiles regex/word matchers, and caches them per guild.

### Authorization model

There are three levels:

1. **Bot owner** — user IDs listed in `OWNER_IDS`. When empty, ownership defaults to the Discord application owner or, for team-owned applications, only team admins and developers. Can do everything, including `!admin add/remove`.
2. **Bot admins** — users stored in `bot_admins` (managed with `!admin add`). Can manage commands, triggers and schedules, and run `!clear`.
3. **Everyone** — can run custom commands within their scope, use `!ping`, `!botinfo`, `!command list`, `!command actions`, `!trigger` (usage), and `!trigger list`.

For commands protected by `checks.admin_only`, users without bot admin access get no prefix reply. Listed admins trying owner-only commands get `Only the bot owner can use this command.` The separate `!sync` owner check gives that reply to any non-owner. Slash invocations tell the user privately when they lack access. Outside the allowed server or channel, prefix commands are silent and button clicks get a private explanation. A missing required role produces a short message.

### Actions

Actions are shared by dynamic commands and triggers. Each validates its arguments once at creation (`parse`) and executes later against the message (`run`).

| Action | Usage | Notes |
|---|---|---|
| `reply` | `reply <text>` | Sends a plain message via the channel. |
| `embed` | `embed <title> \| <description>` | Title is optional; description required; title max 256 chars. |
| `dm` | `dm <text>` | DMs the invoking user. Replies with a hint if DMs are closed. |
| `dmusers` | `dmusers <@user \| id ...> \| <text>` | DMs up to 25 users. At creation, accepts mentions or numeric IDs, including unknown IDs, and rejects bots known to the server member or global user cache. Runs only in a server, using cached members. Bots and the invoker are skipped; missing members and closed DMs count as failed. Commands only. |
| `dmrole` | `dmrole <@role \| name \| id> \| <text>` | DMs eligible members with the role. Server-only, max 50 recipients (bots and the invoker are not counted); closed DMs count as failed. With zero recipients, replies `No one to message in that role.` Commands only. |
| `react` | `react <emoji> [emoji ...]` | 1–5 emojis; validated at creation time. |
| `random` | `random <option 1> \| <option 2> \| ...` | At least 2 options. |
| `role` | `role <@role \| name \| id>` | Toggles a role on the invoking user. Server-only. |
| `giverole` | `giverole <@role \| name \| id>` | Gives a role to the invoking user and never removes it. Same permission checks as `role`. Server-only. |
| `embedbutton` | `embedbutton <command> \| <button label> \| <title> \| <description>` | Posts an embed with one persistent button that runs an allowed command as the person who presses it. Commands only. Label 1–80 chars; title optional (max 256); description required (max 2000) and may contain `\|`. |

Text payloads are limited to 2000 characters. The bot-wide default is `allowed_mentions=none` so user input cannot ping anyone.

Actions with side effects have a per-user cooldown: `dm` is limited to once per 30 seconds, `role`, `giverole`, and `embedbutton` to once per 10 seconds, and `dmusers`/`dmrole` to once per 120 seconds. `dmrole` starts its action cooldown only when it attempts to send DMs. Repeating the same custom prefix command or button within 3 seconds hits the per-user throttle first (`Slow down. Try again in …s.` or `Slow down a little.`). If the action cooldown is still active after that, the reply is `Try again in Ns.` Button clicks and `/run` share cooldowns per target command.

Cooldowns are best-effort, in memory, and reset on restart. At capacity, the action and button maps prune stale entries and clear if still full, which can end some cooldowns early. The trigger map clears when it exceeds 2,000 entries.

Supported placeholders in text payloads: `{user}` (mention), `{username}` (display name), `{server}`, `{channel}`. In `dmusers` and `dmrole`, placeholders are filled from the invoking user, not each recipient.

`dmusers` and `dmrole` send one DM per recipient with a 1-second pause between sends, then reply with `Delivered: X, failed: Y`. Recipients who cannot be resolved (for example, users who left the server) and closed DMs count as failed without stopping the rest; bots and the invoking user are skipped. Both actions are rejected by `!trigger add`, as is `embedbutton`. The bot always requests the **Server Members Intent** (`dmrole` relies on it), so it must be enabled in the Discord Developer Portal; otherwise Discord refuses the gateway connection (`PrivilegedIntentsRequired`, "Disallowed intent(s)") and the bot does not start. Discord may rate-limit or restrict bots that send bulk DMs, so use these actions sparingly.

`role` and `giverole` refuse to assign:

- `@everyone` and integration-managed roles,
- roles with any of: Administrator, Manage Server, Manage Roles, Manage Channels, Manage Messages, Manage Webhooks, Manage Threads, Manage Nicknames, Manage Expressions, Manage Events, View Audit Log, Kick Members, Ban Members, Moderate Members, Mute Members, Deafen Members, Move Members, Mention Everyone,
- roles at or above the bot's own top role.

### Button panels

`embedbutton` posts an embed with one persistent button. When someone presses it, the bot runs the named custom command as the person who pressed it. The target and panel command names are stored in the button's `custom_id`, so panels keep working after restarts and need no extra database state.

```
!command add dogrula giverole Verified
!command add panel embedbutton dogrula | Verify | Verification | Press the button to get access.
!panel
```

- Allowed target actions: `reply`, `embed`, `dm`, `random`, `role`, `giverole`.
- `react`, `dmusers`, `dmrole`, and `embedbutton` are rejected as targets (`react` needs a message; bulk DMs must not be one click away for everyone; no recursive panels). `embedbutton` cannot be used in triggers.
- The command runs as the presser. The identity comes from the Discord interaction itself; no user ID is passed or parsed, and the panel creator's identity or permissions are never used.
- Interaction replies are ephemeral (visible only to the presser). A successful `dm` sends a normal DM to the presser, then an ephemeral `Done.`
- The target command's scope (`--role`, `--channel`, `--server`) is re-checked for the presser on every click. Both `role` and `giverole` also re-check on every click that the role still exists, has no dangerous permissions, and is still assignable (`Role.is_assignable()`: not `@everyone`, not integration-managed, and below the bot's top role unless the bot owns the server). If the role is missing, the presser sees `That role no longer exists.` If it has dangerous permissions or is no longer assignable, the presser sees `I can't assign that role.` Both checks happen before any attempt to change the role. `role` toggles the role, while `giverole` only adds it if the presser does not already have it. If Discord returns `discord.Forbidden` when the bot tries to change the role, the presser sees `I don't have permission to change that role.` When the command is created, the check is stricter: `@everyone`, managed roles, roles with moderation/admin permissions, and roles at or above the bot's top role are refused (the last with `That role is above my highest role, so I can't assign it.`).
- Label: 1–80 characters. Title: optional, max 256 characters. Description: required, max 2000 characters; it may contain `|`.
- While either command is missing or the panel is no longer an `embedbutton`, clicks return `This button is no longer available.` The panel message stays unchanged. Reusing the target name for an allowed action lets old buttons run the new command if the presser passes both scope checks.
- On every click, the presser must pass both the panel command's scope and the target command's scope (`--role`, `--channel`, `--server`). The panel scope is checked first.
- No database schema, environment variable, or dependency changes are needed.

### Scope restrictions

Restriction flags go immediately after the action name and can be combined. Use a Discord mention, a numeric ID, or a quoted name (even for one word); bare names and literal `#name` are not accepted.

- `--role <mention | id | "role name">` — any one of the listed roles is enough (max 5 roles).
- `--channel <mention | id | "channel name">` — allowed channels (max 10 channels). Threads and category children match their parent channel.
- `--server` — pin to the server where the command was added. Any restriction flag implies this.

Any restriction locks the command to the server it was added in. Re-adding a command overwrites it, including clearing restrictions if no flags are passed. Only the bot owner can create a global (server-independent) command by passing no flags; commands added by other admins are always pinned to their own server.

## Commands

Prefix is `!` by default (`BOT_PREFIX`).

### Built-in

| Command | Access | Description |
|---|---|---|
| `!ping` | everyone | Show websocket latency. |
| `!help` | everyone | Show an embed-based command overview with a category menu; falls back to plain text when Embed Links is unavailable (respects permissions and scope). |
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

Command names must match `[a-z0-9_-]{1,32}`, are lowercased, and cannot shadow a built-in command. Names are unique across the whole bot. A bot admin can replace or remove a command owned by the current server; global commands and commands owned by another server can only be changed or removed by the bot owner. Replacing a command also replaces its scope. Each custom prefix command has a 3-second per-user cooldown.

Examples:

```
!command add hello reply Hi {user} from {server}!
!command add rules embed Rules | No spam {username}
!command add coin random Heads | Tails
!command add vip reply --role "VIP" --channel "general" Welcome!
!command add dmme dm secret for {username}
```

### Triggers

Triggers respond to messages without a prefix. They always belong to the server where they were added and never fire in DMs or on other bots' messages.

| Command | Access | Description |
|---|---|---|
| `!trigger add <match> <pattern> <action> [flags] <args>` | admin, server-only | Add a trigger. Supports `--role` / `--channel` restrictions. |
| `!trigger remove <id>` | admin | Delete a trigger by ID (admins may remove their own server's triggers; the bot owner may remove any). |
| `!trigger list [server/role/channel id]` | everyone | List triggers. Non-admins see only the current server's triggers. |

Match types (all case-insensitive, checked against the first 500 characters of a message):

- `contains` — substring match.
- `word` — whole-word match.
- `exact` — full message equals the pattern (trimmed).
- `starts` — message starts with the pattern.
- `regex` — case-insensitive regex with a 50 ms match timeout (`regex` package); invalid or pathologically slow regexes are rejected on add and skipped on load.

Patterns are limited to 100 characters. Limits and behavior:

- 5-second cooldown per trigger per channel.
- Adds are serialized per server and stop at 50 loaded triggers. Loading warns once per server with more than 50 stored triggers and never truncates the list to the limit.
- Only the first matching trigger fires per message.
- Messages that are real commands (e.g. `!ping`) do not fire triggers.
- The `dmusers`, `dmrole`, and `embedbutton` actions cannot be attached to triggers.

Example:

```
!trigger add word "good morning" reply Morning {user}!
!trigger add regex "^(hi|hey)$" random Hello | Howdy
```

### Scheduled channel messages

Bot admins and owners can add, list and remove schedules **only in the current server**. Choose a text channel where the bot has **View Channel** and **Send Messages**. Embeds also require **Embed Links**. Slash management replies are private; the scheduled post goes to the selected channel.

```
!schedule add #announcements daily 09:00 embed Daily news | Check the notice board
!schedule add #announcements daily 09:00 --offset +02:00 reply Welcome to {server}!
!schedule add #tips every 6h random Tip A | Tip B
!schedule list
!schedule remove 12

/schedule add channel:#announcements cadence:daily when:09:00 action:embed args:Daily news | Check the notice board
/schedule add channel:#announcements cadence:daily when:09:00 action:reply args:Welcome to {server}! offset:+02:00
/schedule add channel:#tips cadence:every when:6h action:random args:Tip A | Tip B
/schedule list
/schedule remove id:12
```

- Select the channel mention in Discord. Only `reply`, `embed` and `random` are allowed. Use `{server}` and `{channel}`; schedules have no invoking member, so `{user}` and `{username}` are rejected. Mentions never ping.
- `daily` uses a 24-hour `HH:MM` time in UTC by default. An optional fixed offset from `-14:00` to `+14:00` **does not follow daylight saving time**. For example, `09:00` at `+02:00` always runs at `07:00` UTC. Confirmations and lists show the offset and the next run using Discord's local timestamp display.
- `every` takes a whole number of minutes (`m`), hours (`h`) or days (`d`), from `15m` to `30d` inclusive. The first post is due one interval after creation.
- Each server can have **20 schedules**, including disabled ones. Use `list` to find the ID, destination, action, cadence, next run, status, last outcome and missed count. To change a schedule, remove it and add a new one.

**Recovery:** After downtime the bot attempts **one catch-up** per schedule for the latest due occurrence. `missed` counts older occurrences skipped on that run. The next run stays on the original cadence. For example, if hourly posts were due at 10:00, 11:00 and 12:00 and the bot returns at 12:20, it posts once, reports two missed, and runs again at 13:00.

The bot saves the next due time before sending. If it crashes before saving the result, it cannot tell whether Discord accepted the message. After five minutes pending, the log and list show **delivery unknown**. The bot never retries that occurrence. Temporary network errors, rate limits and server errors leave future runs enabled. Confirmed channel deletion or lost permissions disable the schedule with a warning and a reason in `list`.

## Slash commands

Invite the bot with the `bot` and `applications.commands` scopes. If sync fails with **Missing Access**, re-invite it with `applications.commands` and retry.

| Slash command | What it does |
|---|---|
| `/ping`, `/botinfo` | Show latency and bot statistics. |
| `/clear amount:` | Delete 1–100 messages in the current server and confirm privately. |
| `/admin add user:`, `/admin remove user:`, `/admin list` | Manage or list bot admins. |
| `/command add name: action: args:`, `/command remove name:`, `/command list`, `/command actions` | Manage and list custom commands and available actions. `/command list` accepts an optional `target` filter. |
| `/trigger add match: pattern: action: args:`, `/trigger remove trigger_id:`, `/trigger list` | Manage and list message triggers. `/trigger list` accepts an optional `target` filter. |
| `/schedule add channel: cadence: when: action: args: [offset:]`, `/schedule list`, `/schedule remove id:` | Manage this server's recurring messages. |
| `/run name:` | Run a custom command in the current server. |
| `/sync [mode:]` | Publish slash commands globally or publish/clear them in the current server (bot owner only). |

Slash replies are private. Slash management uses the same bot-owner and bot-admin rules as prefix management.

For `/command add` and `/trigger add`, use the `role`, `channel`, and `server_only` options. A slash call can select one role and one channel. Prefix commands still accept repeated `--role` and `--channel` flags. Keep action arguments in `args`; for example, `/command add name:hello action:reply args:Hi {user}!`. Triggers always belong to the current server, so `server_only` does not change a trigger's server.

When creating a `react` action through slash commands, Kahya checks emoji syntax at setup. Discord checks whether the emoji can be used when the action reacts to a real message.

`/run` suggests up to 25 matching global or current-server commands, filtered by the caller's roles and channel. It checks scope and the action again when invoked and shares the per-user, per-command cooldowns with persistent buttons. The supported actions are `reply`, `embed`, `dm`, `random`, `role`, and `giverole`. Use the prefix for `react`, `dmusers`, `dmrole`, and `embedbutton`.

### Choosing a command mode

Set `COMMAND_MODE` in the environment or Portainer stack variables and restart the bot:

| `COMMAND_MODE` | Commands available |
|---|---|
| `both` (default) | Prefix and slash commands. |
| `slash` | Slash commands only. Use startup sync for the first publication; prefix-only commands such as `!help` and actions such as posting `embedbutton` panels are unavailable. |
| `prefix` | Prefix commands only. Previously published slash commands may still appear in Discord until the bot owner clears those registrations as shown below. |

Scheduled delivery, automatic message triggers and existing panel buttons work in all three modes.

### Publishing or clearing slash commands

Use the command form allowed by your mode. Sync is restricted to the bot owner.

| Prefix | Slash | With slash commands enabled |
|---|---|---|
| `!sync` | `/sync` | Publish the current slash commands globally. |
| `!sync guild` | `/sync mode:guild` | Publish copies of the global definitions to the current server for testing. |
| `!sync clear` | `/sync mode:clear` | Remove the current server's copies. Globally published commands remain available. |

In `prefix` mode, startup never modifies Discord's slash registrations. When you want to remove them, run `!sync` for the global commands and `!sync clear` (or `!sync guild`) in each server with its own copies.

In `both` and `slash` modes, startup sync is opt-in. Set `DEV_GUILD_ID` to a test server's ID for guild-only startup sync. With `DEV_GUILD_ID` empty, set `SYNC_ON_START=true` for global startup sync. In `slash` mode, use this to publish `/sync` for the first time or to restore it if you cleared the only copy. Custom command changes are available through `/run` without another sync.

The built-in commands reserve the names `sync` and `schedule`. Existing custom commands with those names stay in the database and can be re-created under different names.

## Setup

### Prerequisites

- Python 3.13 (Docker image uses `python:3.13-alpine`)
- PostgreSQL (default backend), MySQL 8+/MariaDB, **or** SQLite (built into Python; `aiosqlite` is installed from `requirements.txt`)
- A Discord bot token with the **Message Content** and **Server Members** intents enabled in the Discord Developer Portal (the bot requests both at startup and will not connect without them)

### Environment variables

Copy `.env.example` to `.env` and fill in the values:

| Variable | Default | Purpose |
|---|---|---|
| `DISCORD_TOKEN` | — (required) | Bot token. |
| `BOT_PREFIX` | `!` | Command prefix. |
| `COMMAND_MODE` | `both` | Choose `both`, `slash`, or `prefix`. Takes effect after restart. |
| `DEV_GUILD_ID` | empty | Sync slash commands only to this server on startup. |
| `SYNC_ON_START` | `false` | Opt into global startup sync when `DEV_GUILD_ID` is empty. |
| `LOG_RETENTION_DAYS` | `30` | Days to keep rows in `bot_logs`; `0` disables automatic cleanup. |
| `OWNER_IDS` | empty | Space- or comma-separated Discord user IDs granted owner access. When empty, defaults to the application owner or, for team-owned applications, only team admins and developers. |
| `DB_TYPE` | `postgres` | Database backend: `postgres`, `sqlite`, or `mysql`. `postgres` is the default when the bot is run directly; the base Docker Compose file defaults to `sqlite`. |
| `SQLITE_PATH` | `bot.db` | SQLite database file path (used when `DB_TYPE=sqlite`). Defaults to `bot.db` outside Docker; the base Docker Compose file forces `/data/kahya.db` on the `kahya-data` volume. |
| `DB_HOST` | — (required when `DB_TYPE=postgres`) | Any reachable PostgreSQL hostname, network alias or IP address (for example, the container name on `DB_NETWORK` in Docker). Ignored for SQLite and MySQL. |
| `DB_PORT` | `5432` | PostgreSQL port (when `DB_TYPE=postgres`). |
| `POSTGRES_USER` | `botuser` | PostgreSQL user (when `DB_TYPE=postgres`). |
| `POSTGRES_PASSWORD` | — | PostgreSQL password (when `DB_TYPE=postgres`). |
| `POSTGRES_DB` | `botdb` | Database name (when `DB_TYPE=postgres`). |
| `DB_POOL_MAX` | `2` | Maximum asyncpg pool connections (PostgreSQL only). |
| `MYSQL_HOST` | `mysql` | MySQL/MariaDB host (when `DB_TYPE=mysql`). |
| `MYSQL_PORT` | `3306` | MySQL/MariaDB port (when `DB_TYPE=mysql`). |
| `MYSQL_USER` | `botuser` | MySQL/MariaDB user (when `DB_TYPE=mysql`). |
| `MYSQL_PASSWORD` | — | MySQL/MariaDB password (when `DB_TYPE=mysql`). |
| `MYSQL_DB` | `botdb` | MySQL/MariaDB database name (when `DB_TYPE=mysql`). |
| `MYSQL_POOL_MAX` | `2` | Maximum aiomysql pool connections (MySQL only). |
| `DISCORD_PROXY` | empty | Optional HTTP(S) proxy for Discord traffic. |
| `DB_NETWORK` | — (compose overlays) | Name of the external Docker network containing the existing Postgres or MySQL container. |

### SQLite (no database server)

Set `DB_TYPE=sqlite` in `.env` to use a local database file instead of PostgreSQL:

```env
DISCORD_TOKEN=...
BOT_PREFIX=!
OWNER_IDS=123456789012345678
DB_TYPE=sqlite
SQLITE_PATH=bot.db
```

Outside Docker, `SQLITE_PATH=bot.db` is fine. When running in Docker, the path must be `/data/kahya.db` so the database lives on the `kahya-data` volume; the base compose file forces this (see [Docker](#docker)).

No PostgreSQL container or Docker network is needed. The database file (and its parent directory) is created automatically on first start.

The database runs in WAL mode, so while the bot is running you will also see `kahya.db-wal` and `kahya.db-shm` next to the database file. Copying only `kahya.db` from a running bot can give an incomplete backup. Either stop the bot first (a clean shutdown merges the WAL back into the main file) and copy the file, or take an online backup with SQLite's backup API:

```bash
docker compose exec bot python -c "import sqlite3; s=sqlite3.connect('/data/kahya.db'); d=sqlite3.connect('/data/backup.db'); s.backup(d); d.close(); s.close()"
```

### MySQL / MariaDB

Set `DB_TYPE=mysql` and point the `MYSQL_*` variables at a MySQL 8+ or MariaDB server:

```env
DISCORD_TOKEN=...
BOT_PREFIX=!
OWNER_IDS=123456789012345678
DB_TYPE=mysql
MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=botuser
MYSQL_PASSWORD=change-me
MYSQL_DB=botdb
MYSQL_POOL_MAX=2
```

Create the database and user beforehand; the bot creates its own tables at startup. MySQL 8's default `caching_sha2_password` authentication works because `cryptography` is installed from `requirements.txt`. Role and channel lists are stored in `JSON` columns.

### Docker

The base `docker-compose.yml` selects the backend with `DB_TYPE` (default `sqlite`) and mounts a named volume for SQLite. The compose file forces `SQLITE_PATH=/data/kahya.db` via `environment:`, which overrides any `SQLITE_PATH` value in `.env`. To select SQLite explicitly, set this in `.env`:

```env
DB_TYPE=sqlite
```

Then:

```bash
docker compose up -d
```

The `kahya-data` volume is mounted at `/data`, where the SQLite database lives at `/data/kahya.db`, so it survives container rebuilds and recreation. The image runs as the non-root `botuser`. Note that `docker compose down -v` deletes the `kahya-data` volume and therefore the database.

The compose file uses `ghcr.io/theagent37/kahya-bot:latest` by default. To run another published tag, set `IMAGE_TAG` in the environment (for example in the Portainer stack variables):

```env
IMAGE_TAG=sha-<short-sha>
```

To publish an image for a specific commit, branch, or tag without creating a new branch, run the **Build and push image** workflow manually from `main` and fill in `ref` (commit SHA, branch, or tag) and optionally `image_tag`. If `image_tag` is left empty, a commit SHA is published as `sha-<short-sha>` and a branch as its name with `/` replaced by `-`. Pushes to `main` still publish `latest`, and `deploy/**` branches publish their branch name with `/` replaced by `-`.

For PostgreSQL or MySQL, keep the existing database container on an external Docker network and add the matching overlay so the bot joins it:

```env
# .env
DB_TYPE=postgres
DB_NETWORK=your_database_network
DB_HOST=your_postgres_container
# For MySQL instead:
# DB_TYPE=mysql
# MYSQL_HOST=your_mysql_container
```

```bash
# PostgreSQL
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d
# MySQL / MariaDB
docker compose -f docker-compose.yml -f docker-compose.mysql.yml up -d
```

The base file needs no external network, so SQLite works without `DB_NETWORK`. Both overlays join the default network (for Discord access) and `dbnet` (the external `DB_NETWORK`), and fail fast if `DB_NETWORK` is missing. The PostgreSQL overlay also requires `DB_HOST`.

### Local

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then edit
python bot.py
```

## Database

Three backends are available, selected by `DB_TYPE`:

- **PostgreSQL** (default) — uses `asyncpg` and `schema.sql`. Applied automatically at every startup; idempotent (`CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`).
- **SQLite** — uses `aiosqlite` and `schema_sqlite.sql`. Data lives in the database file at `SQLITE_PATH` (default `bot.db`), created automatically; SQLite's `-wal`/`-shm` side files sit next to it while the bot runs. List columns are stored as JSON text; the schema is applied at startup and is idempotent.
- **MySQL / MariaDB** — uses `aiomysql` and `schema_mysql.sql` with InnoDB/`utf8mb4` tables. Lists are stored in `JSON` columns, and the schema (`CREATE TABLE IF NOT EXISTS`) is applied at startup. The bot translates PostgreSQL-style `ON CONFLICT` clauses to `ON DUPLICATE KEY UPDATE`, uses `lastrowid` for inserted trigger IDs, and emulates `DELETE ... RETURNING` with a lookup before the delete (the cogs use plain guarded `DELETE` statements with row counts instead).

All three schemas define the same tables:

- `dynamic_commands` — custom commands: name, action type, payload, required roles, guild, channels.
- `dynamic_triggers` — triggers: guild, match type, pattern, action, payload, author, allowed roles/channels, creation time.
- `schedules` — recurring channel posts, UTC cadence and claim state, most recent outcome and missed count.
- `bot_logs` — command and trigger activity: level, command/trigger name, user ID, timestamp.
- `bot_admins` — users with admin access.

Cogs use the small async interface in `db.py` (`execute`, `fetch`, `fetchrow`, `fetchval`, `purge_logs`, `apply_schema`, `close`) and the `save_command` helper for ownership-guarded writes. `execute` returns the affected row count on all backends. Queries are written with `$1` placeholders; SQLite translates them to `?` and MySQL translates them to `%s`, reordering arguments as needed. Supporting another database means implementing this interface in `db.py` and registering it in `create_database()`.

## Logging & errors

- `on_command` logs prefix and hybrid invocations to `bot_logs` as `INFO` before checks. Successful buttons and `/run` log `INFO` as `button:<name>` and `run:<name>`.
- A daily task deletes `bot_logs` rows older than `LOG_RETENTION_DAYS` (default 30; set `0` to keep them forever). Purge failures are logged and never stop the bot.
- Denied bot-admin checks log `WARNING`. Non-admins get no prefix reply; slash denials are private. A failed owner check logs `WARNING` and replies `Only the bot owner can use this command.`
- Framework errors (bad arguments, command cooldowns, missing permissions) log `WARNING` and get a short reply. Validation handled inside cogs and `ActionError` caught by a custom prefix command (including action cooldowns) add no warning. Button and `/run` action errors log `WARNING` and reply privately.
- A trigger `ActionError` sends its message and then logs `INFO`. An unexpected trigger failure logs `ERROR` without a user reply.
- Unexpected command or button failures log `ERROR` and get a generic reply. Tracebacks go to the application log.
- Unknown and out-of-scope prefix commands are silent. Outside the allowed server or channel, slash invocations receive a private `Unknown command.` and button clicks receive a private `This isn't available here.`

## Tests

The tests do not contact Discord, PostgreSQL, or MySQL. Run them from the project folder with the dependencies installed:

```bash
python tests/test_offline.py     # cogs with fake Discord objects + in-memory fake DB
python tests/test_db.py          # backend layer and command ownership: SQLite + fake PostgreSQL/MySQL drivers
python tests/test_mysql.py       # MySQL backend against a fake aiomysql driver
python tests/test_sqlite_e2e.py  # full cog flow against a real SQLite file, incl. restart persistence
python tests/test_buttons.py     # giverole/embedbutton + persistent button clicks (real SQLite file)
python tests/test_help.py        # embed help command and category dropdown (fake Discord objects)
python tests/test_slash.py       # slash dispatch, autocomplete, and sync
python tests/test_schedules.py   # hybrid schedules, delivery and recovery
```

All eight print a summary and exit non-zero on failure. SQLite SQL and its schema are exercised against a real SQLite file; the PostgreSQL and MySQL wrappers are exercised against fake drivers, so queries against a live PostgreSQL/MySQL server are not covered by these tests.

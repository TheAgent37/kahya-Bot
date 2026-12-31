# Discord Bot - Technical Documentation

## Project Structure Overview

This is a Python-based Discord bot built with `discord.py` that supports dynamic command creation and automatic message response triggers. The project stores data in PostgreSQL, MySQL/MariaDB, or SQLite (selected with `DB_TYPE`).

### Core Files and Directories

```
.
├── bot.py                  # Bot setup, slash sync, and shared command errors
├── db.py                   # Async database backends and command saves
├── schema.sql              # PostgreSQL schema
├── schema_mysql.sql        # MySQL/MariaDB schema
├── schema_sqlite.sql       # SQLite schema
├── actions.py              # Action types for commands/triggers
├── buttons.py              # Persistent embed-button item and interaction adapter
├── help.py                 # Embed-based help command and category dropdown
├── checks.py               # Authorization and access control
├── errors.py               # Custom exceptions
├── scope.py                # Scope and restriction handling
├── cogs/                   # Discord command extensions
│   ├── __init__.py        # Package marker
│   ├── admin.py           # Hybrid admin management commands
│   ├── dynamic.py         # Custom commands, hybrid management, /run
│   ├── schedules.py       # Hybrid recurring messages and delivery loop
│   ├── triggers.py        # Message triggers and hybrid management
│   └── utils.py           # Hybrid utilities
├── tests/                  # Offline test scripts
│   ├── test_offline.py    # Fake Discord objects and in-memory database
│   ├── test_db.py         # SQLite and fake PostgreSQL/MySQL drivers
│   ├── test_mysql.py      # MySQL SQL translation and driver tests
│   ├── test_sqlite_e2e.py # SQLite cog and restart tests
│   ├── test_buttons.py    # Persistent buttons and role actions
│   ├── test_help.py       # Embed help and category dropdown
│   ├── test_schedules.py  # Offline schedule commands, clock, failures and recovery
│   └── test_slash.py      # Slash dispatch, autocomplete, and sync
├── .github/workflows/      # CI and image publishing
│   ├── tests.yml          # Offline tests
│   └── docker.yml         # Docker image build and push
├── .gitignore              # Git exclusions
├── .dockerignore           # Docker build exclusions
├── Dockerfile              # Container configuration
├── docker-compose.yml      # Defaults to SQLite; mounts /data and forces SQLITE_PATH=/data/kahya.db
├── docker-compose.postgres.yml  # Overlay joining the external dbnet network
├── docker-compose.mysql.yml     # Overlay joining the external dbnet network
├── .env.example            # Environment variable template
├── AGENTS.md               # Technical reference
├── README.md               # Setup and usage
├── LICENSE                 # Project license
└── requirements.txt       # Python dependencies
```

## Core Architecture

### Bot Class (bot.py)

The main `Bot` class extends `discord.ext.commands.Bot` and:
- Initializes with Discord intents (`message_content` and `members` enabled; both are privileged, so they must also be enabled in the Developer Portal; `members` is what `dmrole` relies on)
- Manages the database backend selected by `DB_TYPE` (PostgreSQL, MySQL, or SQLite)
- Sets up extensions/cogs on start
- Uses `KahyaHelp` (`help.py`) as the embed-based `!help` command with a category dropdown; runtime dynamic commands are grouped under "Custom Commands" and other cogless commands under "Other Commands". If the bot lacks Embed Links, help falls back to clipped plain text.
- Defers hybrid interactions ephemerally before command checks or logging, and handles both prefix and app-command errors. `NotAuthorized` and `OutOfScope` are silent for prefix commands; slash invocations get an ephemeral response and a warning log.
- Registers owner-only sync as `!sync [guild|clear]` and `/sync [mode:]` in the applicable command modes. In `prefix` mode, startup leaves Discord registrations alone; `!sync` clears global slash commands and `!sync clear` clears the current server's copies.
- Runs a daily `bot_logs` retention task controlled by `LOG_RETENTION_DAYS` (default 30, `0` disables)
- Implements graceful shutdown

### Cog System

1. **Admin Cog**: Manages bot administrators through the `bot_admins` table using hybrid `admin add`, `admin remove`, and `admin list` commands.
2. **Dynamic Commands Cog**: 
   - Stores commands in `dynamic_commands` table
   - Supports multiple action types via factory pattern
   - Provides hybrid `command add`, `command remove`, `command list`, and `command actions`.
   - Shares role/channel/server checks across prefix commands, button clicks, and `/run`.
   - Registers `buttons.CommandButton` as a persistent dynamic item in `cog_load` and removes it in `cog_unload`. The button ID is `kahya:eb:<target>:<panel>`.
   - Button clicks and `/run` defer ephemerally and run the target action as the invoker through `buttons.InteractionMessage`. Both check the target's scope and the `BUTTON_ACTIONS` whitelist. Button clicks also require the panel command to still be an `embedbutton` and check its scope before the target's. Successful runs log `button:<name>` or `run:<name>`.
   - `/run` autocomplete queries global and current-server commands by name prefix and returns at most 25 scope- and whitelist-filtered results.
3. **Triggers Cog**:
   - Manages auto-responses in `dynamic_triggers` table  
   - Implements message content matching with various patterns (contains, word, exact, etc.)
   - Includes cooldown system to prevent spam
   - Provides hybrid `trigger add`, `trigger remove`, and `trigger list`.
4. **Utils Cog**: Hybrid `ping`, `botinfo`, and `clear`. Slash `clear` deletes only the requested messages, since there is no prefix invocation message to delete.
5. **Schedules Cog**: Registers the hybrid `schedule` group before dynamic commands. One loop waits for readiness, polls every 30 seconds in every `COMMAND_MODE` and cancels on unload. Up to four workers per cog deliver through discord.py's rate-limited client.

## Database Schema (schema.sql)

### Tables

1. **dynamic_commands**
   - name: TEXT PRIMARY KEY
   - reply_text: TEXT NOT NULL
   - action_type: TEXT NOT NULL DEFAULT 'reply'
   - required_roles: BIGINT[] NOT NULL DEFAULT '{}'
   - guild_id: BIGINT (NULL = global)
   - channel_ids: BIGINT[] NOT NULL DEFAULT '{}'

2. **dynamic_triggers**
   - id: BIGSERIAL PRIMARY KEY
   - guild_id: BIGINT NOT NULL
   - match_type: TEXT NOT NULL
   - pattern: TEXT NOT NULL
   - action_type: TEXT NOT NULL
   - payload: TEXT NOT NULL
   - created_by: BIGINT
   - created_at: TIMESTAMPTZ NOT NULL DEFAULT now()
   - required_roles: BIGINT[] NOT NULL DEFAULT '{}'
   - channel_ids: BIGINT[] NOT NULL DEFAULT '{}'

3. **bot_logs**
   - id: BIGSERIAL PRIMARY KEY
   - level: TEXT NOT NULL
   - command: TEXT
   - user_id: BIGINT
   - timestamp: TIMESTAMPTZ NOT NULL DEFAULT now()
   - Older rows are purged daily via `Database.purge_logs(days)` based on `LOG_RETENTION_DAYS`

4. **bot_admins** 
   - user_id: BIGINT PRIMARY KEY
   - added_by: BIGINT
   - added_at: TIMESTAMPTZ NOT NULL DEFAULT now()

5. **schedules**
   - `id`, `guild_id`, `channel_id`, `created_by`, `action_type`, parsed `payload`
   - `cadence`, `daily_minute`, `offset_minutes`, `interval_seconds`, `next_due`, `enabled`
   - `last_claimed` (occurrence), `claimed_at` (worker claim time), `outcome`, `missed_count`, `last_unknown` (most recent uncertain occurrence). All timestamps are UTC epoch seconds.
   - Index `(enabled, next_due)` and unique `(guild_id, slot)` for slots 1–20. A per-guild lock serializes local additions; `db.add_schedule` reserves a free slot across processes. Disabled rows retain their slots.

## Action System (actions.py)

Actions define what happens when commands or triggers are executed:

- **ReplyAction**: Send a message to channel
- **EmbedAction**: Create and send an embed message  
- **DmAction**: Send a direct message to user
- **DmUsersAction**: DM up to 25 listed users (commands only; accepts unknown IDs and rejects bots known to the guild member or global user cache at parse time; runs only in a guild, skips the invoker and bots, and counts missing cached members as failed)
- **DmRoleAction**: DM members of a role (commands only; max 50 recipients (bots and the invoker are not counted); resolves role at parse, members at run via `guild.get_role(id).members`; replies `No one to message in that role.` when nobody is eligible)
- **ReactAction**: Add reactions to triggering message
- **RandomAction**: Choose random option from list
- **RoleAction**: Toggle a role for the user (with permission checks)
- **GiveRoleAction**: Give a non-privileged role to the user and never remove it; shares role validation with `RoleAction` and re-checks dangerous permissions and assignability at run time
- **EmbedButtonAction**: Post an embed with one persistent button that runs an allowed target command as the presser; allowed targets are `reply`, `embed`, `dm`, `random`, `role`, `giverole` (commands only)

Bulk DM actions set `allow_in_triggers = False`, pause `BULK_DM_DELAY` (1 s) between sends, send everything with `allowed_mentions=none`, skip closed DMs as failures, and finish with `Delivered: X, failed: Y`. Placeholders are rendered from the invoking message. `embedbutton` also sets `allow_in_triggers = False`.

## Authorization System (checks.py)

- `is_admin()`: Checks for the bot owner or a user ID in the bot-wide `bot_admins` table. No guild permission is required; Discord's Administrator permission grants no bot access by itself.
- `admin_only()`: Requires bot admin access. Listed admins who fail an owner-only check get `Only the bot owner can use this command.` The separate `sync` owner check gives this reply to any non-owner.
- Custom exceptions: `NotAuthorized`, `OutOfScope`

## Scope Management (scope.py)

Handles restrictions on where and who can use commands/triggers:

- Role permissions
- Channel restrictions  
- Server-specific limitations
- Role and channel flags accept Discord mentions, numeric IDs or quoted names (`"..."` or `“...”`), including single words. Bare names and literal `#name` are invalid:
  - `--role "VIP"`
  - `--channel "general"`
  - `--server`
- Slash add commands accept resolved `role`, `channel`, and `server_only` options and build the same `Scope`. Triggers are always bound to the current server.

## Key Technical Details

### Command Registration
- Dynamic commands are registered as prefix commands at runtime from database entries. `/run` dispatches them without registering each one in the slash command tree.
- Uses discord.py command framework with custom checks
- Implements scope validation during command execution  
- Non-owner bot admins may only overwrite/remove commands owned by their current server; global commands and other servers' rows require the bot owner
- Commands added by non-owner admins are always stored with their server's `guild_id`; only the bot owner can create a global (`guild_id` NULL) command
- The 3-second per-user, per-command throttle runs first for custom prefix commands (`Slow down. Try again in …s.`) and buttons or `/run` (`Slow down a little.`). The longer per-user cooldowns for `dm`, `dmusers`, `dmrole`, `role`, `giverole`, and `embedbutton` (`ACTION_COOLDOWNS` in `actions.py`: 30 s, 120 s, 120 s, 10 s, 10 s, 10 s) return `Try again in Ns.` Buttons and `/run` share cooldowns per target.
- Cooldowns are best-effort, in memory, and reset on restart. At capacity the action and button maps prune stale entries and clear if still full, so some windows can end early.

### Trigger Matching
- Supports multiple pattern matching types:
  - contains, word, exact, starts, regex
- Content scanning limited to first 500 characters
- Regex matching uses the third-party `regex` package with a 50 ms timeout per match; slow patterns are rejected on add
- Per-trigger per-channel cooldown (5 seconds); the map clears when it exceeds 2,000 entries
- `trigger add` serializes additions per guild and stops at 50 cached triggers. `cog_load` warns once per guild with more than 50 stored rows and never truncates to the limit.
- Actions with `allow_in_triggers = False` (`dmusers`, `dmrole`, `embedbutton`) are rejected by `!trigger add` and skipped by the message listener
- Admins may remove their current server's triggers; only the bot owner may remove another server's triggers

### Recurring channel messages

```
!schedule add #announcements daily 09:00 --offset +02:00 embed Daily news | Check the notice board
!schedule add #tips every 6h random Tip A | Tip B
!schedule list
!schedule remove 12
/schedule add channel:#announcements cadence:daily when:09:00 action:embed args:Daily news | Check the notice board offset:+02:00
/schedule add channel:#tips cadence:every when:6h action:random args:Tip A | Tip B
/schedule list
/schedule remove id:12
```

- `admin_only(guild_only=True)` protects every subcommand, including `list`. Even owners manage only the current guild. `KahyaContext` keeps slash replies private.
- Check the bot's **View Channel**, **Send Messages** and, for embeds, **Embed Links** in a same-guild text channel at creation and execution. Confirm cache misses or permission loss with `guild.fetch_channel` before disabling. Log the reason and display it in `list`. Temporary failures leave future deliveries enabled.
- Only `reply`, `embed` and `random` pass both allowlist checks. Parse through `ACTIONS` once; run with guild and channel only. `{server}` and `{channel}` work; reject `{user}` and `{username}`. Suppress mentions.
- Daily `HH:MM` defaults to UTC. Fixed offsets (±14:00 maximum) do not follow daylight saving time. Intervals use `m`, `h` or `d` from 15 minutes to 30 days inclusive and start one interval after creation.
- `db.claim_schedule` conditionally advances an enabled row by guild, ID and prior due time. Only the winner sends one catch-up for the latest due occurrence. Count older skipped occurrences in `missed_count` for that run and advance to the first future time on the original cadence.
- Store the result only against that pending occurrence. Discord and the database cannot commit together. After five minutes pending, log **delivery unknown**, retain it in the list even after a later run, and never replay the uncertain occurrence.

### Security
- Role permission validation for sensitive actions
- Mentions are suppressed by default bot-wide (`allowed_mentions=none`). `render()` substitutes `{user}`, `{username}`, `{server}` and `{channel}` and truncates to 2,000 characters without escaping Markdown.
- Prevention of dangerous role assignments
- Persistent buttons and `/run` run as the invoker with fresh scope and role checks and a strict target-action whitelist. Interaction replies, including wrong-channel button denials, are ephemeral and use `allowed_mentions=none`. A successful `dm` sends a normal DM followed by an ephemeral `Done.`
- Rate limiting on trigger execution

## Environment Setup

### Environment Variables (.env) and Developer Portal

Required:
- `DISCORD_TOKEN`: Discord bot token
- Discord Developer Portal intents: Message Content and Server Members (both required; the bot requests both at startup)

Backend-specific (depends on `DB_TYPE`):
- `DB_TYPE`: `postgres` (code default), `sqlite`, or `mysql` (the base compose file defaults to `sqlite`)
- PostgreSQL: `DB_HOST` (missing or blank fails before any connection attempt; any reachable hostname, network alias or IP address works, for example the container name on `DB_NETWORK` in Docker), `DB_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `DB_POOL_MAX`
- MySQL: `MYSQL_HOST`, `MYSQL_PORT`, `MYSQL_USER`, `MYSQL_PASSWORD`, `MYSQL_DB`, `MYSQL_POOL_MAX`
- SQLite: no host or credentials; `SQLITE_PATH` defaults to `bot.db` in `db.py`, but the base compose file forces `/data/kahya.db` (environment overrides `.env`)

Optional:
- `LOG_RETENTION_DAYS`: retention for `bot_logs` (default 30, `0` disables cleanup)
- `DEV_GUILD_ID`: optional server ID; copies global commands and syncs only that server on startup.
- `SYNC_ON_START`: defaults to `false`; `true` opts into global startup sync when `DEV_GUILD_ID` is empty.
- `COMMAND_MODE`: `both` (default), `slash`, or `prefix`. Read at startup; `prefix` skips startup sync, and `slash` disables prefix dispatch.
- Optional proxy settings for Discord API calls
- `OWNER_IDS`: overrides the default owners (the Discord application owner or, for team-owned applications, only team admins and developers)
- Command prefix configuration

### Deployment
- Containerized with Docker (Python 3.13 Alpine)
- The Discord invite needs the `applications.commands` scope to publish slash commands. Re-invite with that scope if sync reports `Missing Access`.
- Runs as non-root `botuser` account
- Uses PostgreSQL, MySQL, or SQLite (selected by `DB_TYPE`)
- `docker-compose.yml` defaults `DB_TYPE` to `sqlite` and forces `SQLITE_PATH=/data/kahya.db` on the `kahya-data:/data` volume (environment overrides `.env`), so SQLite data survives rebuilds and container recreation; `docker compose down -v` deletes the volume and data. `docker-compose.postgres.yml` and `docker-compose.mysql.yml` are overlays that join the external `dbnet` network (`DB_NETWORK`) containing an existing database container

## Extension Points

The bot is designed to be extensible:
1. Add new actions by extending the Action base class
2. Use hybrids for static commands that share prefix and slash behavior. Runtime custom commands use `/run` through the shared interaction runner.
3. Modify flag and slash-option scope handling in `scope.py`.
4. Update shared prefix/slash errors or slash sync in `bot.py`.

# Kahya

## Offline verification

From the repo root, use Python 3.12 or 3.13 with `python -m pip install -r requirements.txt`. CI (`.github/workflows/tests.yml`) compiles first, then runs each script in a fresh process. `test_offline.py` and `test_help.py` run on import, so avoid test discovery.

```sh
python -m compileall -q . && (
  status=0
  for t in tests/test_*.py; do python "$t" || status=1; done
  exit "$status"
)
```

- One suite: `python tests/test_buttons.py`. One slash case: `python tests/test_slash.py SlashTests.test_invalid_command_mode_fails_with_a_configuration_error`.
- No Discord token or database server needed. `test_sqlite_e2e.py` exercises real SQL and restart persistence; `test_db.py` and `test_mysql.py` use fake drivers for PostgreSQL/MySQL. `test_offline.py` skips Compose validation if Docker Compose is unavailable.

## Commands and permissions

- Use hybrids for shared prefix/slash commands. `scope.scope_from_args` handles both prefix flags and resolved slash options. Custom commands register at runtime as prefix commands; `/run` dispatches them without a Discord sync.
- Keep `checks.admin_only()` as one predicate: discord.py can reorder stacked checks. Check bot ownership or membership in `bot_admins` first, regardless of Discord Administrator permission. Unauthorized users get silence on prefix and a private slash denial.
- `Bot.get_context` defers hybrid interactions privately before database logging and checks. Use `ctx.send` for replies: `KahyaContext` prevents expired interactions from falling back to public messages.
- Command names are unique bot-wide. Only bot owners can write global rows (`guild_id IS NULL`) or modify another guild’s commands. Use `db.save_command` and guild-guarded deletes to enforce ownership atomically.
- Call `Dynamic._register` or `_unregister` only after the write succeeds. Prefix checks use cached scope even though callbacks reload payloads.

## Actions and persistent controls

- Register actions in `actions.ACTIONS`. `parse` returns the stored string; `run` must handle existing payloads. Triggers default to **allowed** (`allow_in_triggers`); `/run`, buttons and menus require explicit inclusion in `BUTTON_ACTION_ORDER`. Check `describe_actions()` for hard-coded guidance.
- Keep `/run` and controls on `Dynamic._run_interaction`: they share throttling per user and target, run as the invoker via `InteractionMessage`, and reply privately. Recheck panel scope before target scope on clicks, and role safety at execution.
- Preserve `buttons.py` custom IDs across restarts. Each `panel` save generates a fresh revision in `reply_text`, invalidating old posts; editing a target alone takes effect by name. Both publishing paths use `_post_panel` (admin-only, public embed, private slash acknowledgement).
- Triggers run in ID order. The first in-scope match stops processing even on cooldown. Keep the regex speed probe on add and load, plus the 50 ms timeout on each search.

## Storage and deployment

- `Bot.setup_hook` applies the selected schema before loading cogs. Keep all three `schema*.sql` files rerunnable and account for existing tables. Role/channel lists use PostgreSQL arrays and SQLite/MySQL JSON; MySQL decoding depends on `db._JSON_COLUMNS`.
- Write cog SQL with `$1` placeholders. `db.py` reorders arguments for SQLite/MySQL and rewrites only specific `ON CONFLICT` and `RETURNING` forms for MySQL. Check `MySQLDatabase.save_guild_command` separately when changing command writes.
- `python bot.py` loads `.env` at import and defaults to PostgreSQL (requires `DB_HOST`). Compose defaults to SQLite, forces `/data/kahya.db`, and always pulls from GHCR. `docker compose up --build` won't run local edits. The Dockerfile copies the whole build context; keep local keys and databases out of it.
- `COMMAND_MODE=prefix` skips startup sync, but owner `!sync` **clears global slash registrations** in that mode. With slash enabled, `DEV_GUILD_ID` takes precedence over `SYNC_ON_START`.

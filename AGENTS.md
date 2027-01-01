# Kahya

A `discord.py` bot with runtime-defined prefix commands, message triggers and hybrid management commands.

## Offline verification

From the repo root, use Python 3.12 or 3.13 (CI) and run `python -m pip install -r requirements.txt`. Match `.github/workflows/tests.yml`: compile first, then run each script in a fresh process. Avoid discovery: `test_offline.py` and `test_help.py` run on import.

```sh
python -m compileall -q *.py cogs tests && (
  status=0
  for t in tests/test_*.py; do python "$t" || status=1; done
  exit "$status"
)
```

- Run one suite: `python tests/test_buttons.py`. Run one slash case: `python tests/test_slash.py SlashTests.test_invalid_command_mode_fails_with_a_configuration_error`.
- Run offline without a token or database server. Use `test_sqlite_e2e.py` for real SQL and restart persistence; `test_db.py` and `test_mysql.py` use fake PostgreSQL/MySQL drivers.
- Install Docker Compose to exercise `docker compose config` in `test_offline.py`. Static checks still run without it.

## Commands and permissions

- Use hybrids for shared prefix/slash commands. `scope.scope_from_args` handles both prefix flags and resolved slash options. Custom commands register at runtime as prefix commands; `/run` dispatches them without a Discord sync.
- Keep `checks.admin_only()` as one predicate: `discord.py` can reorder stacked checks. Check bot ownership or membership in `bot_admins` first, regardless of Discord Administrator permission. Keep `NotAuthorized` silent on prefix and private on slash.
- Defer hybrid interactions privately in `Bot.get_context` before database logging and checks. Use `ctx.send` for replies: `KahyaContext` prevents expired interactions from falling back to public messages.
- Enforce ownership atomically with `db.save_command` and guild-guarded deletes. Names are unique bot-wide; only bot owners can write global rows (`guild_id IS NULL`) or modify another guild's commands.
- On add/remove, call `Dynamic._register` or `Dynamic._unregister` only after the write succeeds. Prefix checks use cached scope even though callbacks reload payloads.

## Actions and persistent controls

- Register actions in `actions.ACTIONS`. `parse` returns the stored string; `run` must handle existing payloads. Check `describe_actions()` for hard-coded guidance.
- Preserve bot-wide mention suppression (`allowed_mentions=NO_MENTIONS`). Use `render()` for templates: it expands placeholders, then truncates to 2,000 characters without escaping Markdown.
- To rate-limit a new action, add it to `ACTION_COOLDOWNS` in `actions.py` and call `self.check_cooldown(message)` in `run`.
- Set `allow_in_triggers = False` for command-only actions (`dmusers`, `dmrole`, `embedbutton`, `panel`). The default is `True`.
- Gate `/run`, buttons and menus with `button_allowed()`. It checks both `ACTIONS` and `BUTTON_ACTIONS`; `BUTTON_ACTION_ORDER` populates the latter and orders the error message.
- Keep `/run` and controls on `Dynamic._run_interaction`: they share throttling per user and target, run as the invoker via `InteractionMessage`, and reply privately. Recheck panel scope before target scope on clicks, and role safety at execution.
- Preserve `buttons.py` custom IDs across restarts. Each `panel` save generates a fresh revision in `reply_text`, invalidating old posts; editing a target alone takes effect by name. Both publishing paths use `_post_panel` (admin-only, public embed, private slash acknowledgement).
- Preserve trigger cache order: load by ID, append on add. Stop at the first in-scope match even on cooldown. Keep the regex speed probe on add and load, plus the 50 ms timeout on each search.

## Storage and deployment

- Keep all three `schema*.sql` files rerunnable against existing tables: `Bot.setup_hook` applies the selected schema before loading cogs. Role/channel lists use PostgreSQL arrays and SQLite/MySQL JSON; MySQL row decoding depends on `db._JSON_COLUMNS`.
- Write cog SQL with `$1` placeholders. `db.py` reorders arguments for SQLite/MySQL and rewrites only specific `ON CONFLICT` and `RETURNING` forms for MySQL. Check `MySQLDatabase.save_guild_command` separately when changing command writes.
- Account for `bot.py` loading `.env` at import. Direct runs default to PostgreSQL (requires `DB_HOST`); Compose defaults to SQLite and forces `/data/kahya.db`.
- Avoid `docker compose up --build` for local edits: the supplied files use a GHCR image with `pull_policy: always` and no `build:`. Keep keys and databases out of the build context (`Dockerfile` uses `COPY . .`).
- Treat owner `!sync` as destructive in `COMMAND_MODE=prefix`: it clears global slash registrations even though startup skips sync. With slash enabled, `DEV_GUILD_ID` takes precedence over `SYNC_ON_START`.

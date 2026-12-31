"""Database backends for the bot.

Cogs only use the small async interface on `Database`:
    execute(sql, *args) -> affected row count
    fetch(sql, *args)   -> list of dict rows
    fetchrow(...)       -> dict row or None
    fetchval(...)       -> first column of the first row or None
    purge_logs(days)    -> delete old bot_logs rows, return count
    apply_schema()      -> create/upgrade tables

Queries are written with PostgreSQL-style `$1` placeholders. Backends that use
another syntax (SQLite uses `?`, MySQL uses `%s`) translate placeholders in
`_translate`. Select the backend with DB_TYPE=postgres|sqlite|mysql.
"""
import contextlib
import json
import logging
import os
import pathlib
import re
import sqlite3
import warnings
from typing import Any, Protocol

import aiomysql
import aiosqlite
import asyncpg

logger = logging.getLogger("bot.db")

BASE_DIR = pathlib.Path(__file__).parent
SUPPORTED_BACKENDS = ("postgres", "sqlite", "mysql")
_PLACEHOLDER_RE = re.compile(r"\$(\d+)")

# SQLite has no array type; store lists as JSON text.
sqlite3.register_adapter(list, json.dumps)
sqlite3.register_converter("JSON", lambda raw: json.loads(raw.decode()))


class Database(Protocol):
    name: str

    async def apply_schema(self) -> None: ...
    async def execute(self, sql: str, *args: Any) -> int: ...
    async def fetch(self, sql: str, *args: Any) -> list[dict]: ...
    async def fetchrow(self, sql: str, *args: Any) -> dict | None: ...
    async def fetchval(self, sql: str, *args: Any) -> Any: ...
    async def purge_logs(self, days: int) -> int: ...
    async def close(self) -> None: ...


def _translate(
    sql: str,
    args: tuple,
    placeholder: str = "?",
    escape_percent: bool = False,
) -> tuple[str, tuple]:
    """Rewrite `$1..$n` placeholders and order args to match.

    MySQL's driver performs its own %-formatting, so literal percent signs must
    be doubled before `%s` placeholders are introduced.
    """
    if escape_percent:
        sql = sql.replace("%", "%%")
    order: list[int] = []

    def repl(match: re.Match) -> str:
        order.append(int(match.group(1)) - 1)
        return placeholder

    translated = _PLACEHOLDER_RE.sub(repl, sql)
    return translated, tuple(args[i] for i in order)


def _split_sql_statements(script: str) -> list[str]:
    """Split a simple SQL script into statements, ignoring full-line comments."""
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("--")]
    return [stmt.strip() for stmt in "\n".join(lines).split(";") if stmt.strip()]


def _parse_status_count(status: str) -> int:
    """Turn asyncpg status strings such as 'INSERT 0 1' into a row count."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


# MySQL rewrites for PostgreSQL syntax used by the cogs.
_ON_CONFLICT_UPDATE_RE = re.compile(
    r"\s+ON\s+CONFLICT\s*(?:\([^)]*\))?\s+DO\s+UPDATE\s+SET\s+"
    r"(?P<assignments>.+?)\s*$",
    re.I | re.S,
)
_ON_CONFLICT_NOTHING_RE = re.compile(
    r"\s+ON\s+CONFLICT\s*(?:\([^)]*\))?\s+DO\s+NOTHING\s*$", re.I
)
_EXCLUDED_RE = re.compile(r"\bEXCLUDED\.([A-Za-z_]\w*)", re.I)
_RETURNING_RE = re.compile(r"\s+RETURNING\s+([A-Za-z_]\w*)\s*$", re.I)
_INSERT_RE = re.compile(r"(?is)^\s*INSERT\b")
_INSERT_COLUMNS_RE = re.compile(
    r"(?is)^\s*INSERT\s+INTO\s+[`A-Za-z_]\w*`?\s*\(([^)]*)\)"
)
_DELETE_RE = re.compile(
    r"(?is)^\s*DELETE\s+FROM\s+([A-Za-z_]\w*)\s+WHERE\s+(.+)$"
)
_JSON_COLUMNS = frozenset({"required_roles", "channel_ids"})


_COMMAND_INSERT = """
    INSERT INTO dynamic_commands
        (name, action_type, reply_text, required_roles, guild_id, channel_ids)
    VALUES ($1, $2, $3, $4, $5, $6)
"""


async def save_command(
    db: Database, name: str, action: str, payload: str, roles: list[int],
    guild_id: int | None, channels: list[int], *, is_owner: bool,
) -> bool:
    """Return whether the caller was allowed to insert or replace this command."""
    args = (name, action, payload, roles, guild_id, channels)
    if not is_owner and isinstance(db, MySQLDatabase):
        return await db.save_guild_command(*args)

    sql = _COMMAND_INSERT + """
        ON CONFLICT (name) DO UPDATE SET
            action_type = EXCLUDED.action_type,
            reply_text = EXCLUDED.reply_text,
            required_roles = EXCLUDED.required_roles,
            guild_id = EXCLUDED.guild_id,
            channel_ids = EXCLUDED.channel_ids
    """
    if not is_owner:
        sql += " WHERE dynamic_commands.guild_id = EXCLUDED.guild_id"
    affected = await db.execute(sql, *args)
    return is_owner or affected > 0  # MySQL also reports zero for an identical owner save.


MAX_SCHEDULES = 20


async def add_schedule(
    db: Database, guild_id: int, channel_id: int, created_by: int,
    action: str, payload: str, cadence: str, daily_minute: int | None,
    offset_minutes: int, interval_seconds: int | None, next_due: int,
) -> int | None:
    """Reserve one of 20 slots, including disabled rows, even across bot processes."""
    rows = await db.fetch("SELECT slot FROM schedules WHERE guild_id = $1", guild_id)
    taken = {row["slot"] for row in rows}
    for slot in range(1, MAX_SCHEDULES + 1):
        if slot in taken:
            continue
        schedule_id = await db.fetchval(
            """
            INSERT INTO schedules
                (guild_id, slot, channel_id, created_by, action_type, payload, cadence,
                 daily_minute, offset_minutes, interval_seconds, next_due)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (guild_id, slot) DO NOTHING RETURNING id
            """,
            guild_id, slot, channel_id, created_by, action, payload, cadence,
            daily_minute, offset_minutes, interval_seconds, next_due,
        )
        if schedule_id:  # Another worker may have taken this slot; try the next.
            return schedule_id
    return None


async def claim_schedule(db: Database, row: dict, now: int) -> int | None:
    """Advance from the original cadence; only the winner may send this occurrence."""
    due = row["next_due"]
    if due > now:
        return None
    period = 86400 if row["cadence"] == "daily" else row["interval_seconds"]
    missed = (now - due) // period
    occurrence = due + missed * period
    changed = await db.execute(
        """
        UPDATE schedules SET next_due = $1, last_claimed = $2, claimed_at = $3,
            outcome = 'pending', missed_count = $4
        WHERE guild_id = $5 AND id = $6 AND enabled = 1 AND next_due = $7
            AND outcome <> 'pending'
        """,
        occurrence + period, occurrence, now, missed, row["guild_id"], row["id"], due,
    )
    return occurrence if changed else None


def _rewrite_on_conflict(sql: str) -> str:
    """Translate PostgreSQL ON CONFLICT clauses to MySQL syntax."""
    match = _ON_CONFLICT_UPDATE_RE.search(sql)
    if match:
        assignments = _EXCLUDED_RE.sub(r"VALUES(\1)", match.group("assignments"))
        return sql[: match.start()] + " ON DUPLICATE KEY UPDATE " + assignments

    match = _ON_CONFLICT_NOTHING_RE.search(sql)
    if match:
        base = sql[: match.start()].rstrip()
        insert = _INSERT_COLUMNS_RE.match(base)
        if insert:
            first_column = insert.group(1).split(",", 1)[0].strip().strip("`")
            if re.fullmatch(r"[A-Za-z_]\w*", first_column):
                return (
                    f"{base} ON DUPLICATE KEY UPDATE "
                    f"{first_column} = {first_column}"
                )
        return re.sub(
            r"(?is)^(\s*)INSERT\s+INTO\b", r"\1INSERT IGNORE INTO", base, count=1
        )
    return sql


def _mysql_arg(value: Any) -> Any:
    """Encode lists as JSON text; MySQL has no array type."""
    if isinstance(value, (list, tuple, set, frozenset)):
        return json.dumps(list(value))
    return value


def _decode_json_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode()
    if isinstance(value, str):
        return json.loads(value)
    return value


def _row_to_dict(columns: list[str], row) -> dict:
    data = dict(zip(columns, row))
    for key in _JSON_COLUMNS:
        if key in data:
            data[key] = _decode_json_value(data[key])
    return data


class PostgresDatabase:
    name = "postgres"

    def __init__(self, pool: asyncpg.Pool, schema_path: pathlib.Path | None = None):
        self._pool = pool
        self._schema_path = pathlib.Path(schema_path or BASE_DIR / "schema.sql")

    @classmethod
    async def connect(cls) -> "PostgresDatabase":
        import asyncio

        host = os.getenv("DB_HOST", "").strip()
        if not host:
            raise RuntimeError(
                "DB_HOST is required when DB_TYPE=postgres "
                "(the name of your PostgreSQL container on DB_NETWORK)."
            )

        kwargs = dict(
            host=host,
            port=int(os.getenv("DB_PORT", "5432")),
            user=os.getenv("POSTGRES_USER", "botuser"),
            password=os.getenv("POSTGRES_PASSWORD"),
            database=os.getenv("POSTGRES_DB", "botdb"),
            min_size=1,
            max_size=int(os.getenv("DB_POOL_MAX", "2")),
        )
        for attempt in range(1, 11):
            try:
                pool = await asyncpg.create_pool(**kwargs)
                return cls(pool)
            except (OSError, asyncpg.PostgresError) as exc:
                logger.warning("DB connect attempt %d/10 failed: %s", attempt, exc)
                await asyncio.sleep(3)
        raise RuntimeError("Could not connect to PostgreSQL")

    async def apply_schema(self) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(self._schema_path.read_text())

    async def execute(self, sql: str, *args: Any) -> int:
        return _parse_status_count(await self._pool.execute(sql, *args))

    async def fetch(self, sql: str, *args: Any) -> list[dict]:
        rows = await self._pool.fetch(sql, *args)
        return [dict(row) for row in rows]

    async def fetchrow(self, sql: str, *args: Any) -> dict | None:
        row = await self._pool.fetchrow(sql, *args)
        return dict(row) if row is not None else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return await self._pool.fetchval(sql, *args)

    async def purge_logs(self, days: int) -> int:
        if days <= 0:
            return 0
        return await self.execute(
            "DELETE FROM bot_logs WHERE timestamp < now() - make_interval(days => $1)",
            days,
        )

    async def close(self) -> None:
        await self._pool.close()


class SQLiteDatabase:
    name = "sqlite"

    def __init__(self, conn: aiosqlite.Connection, schema_path: pathlib.Path | None = None):
        self._conn = conn
        self._schema_path = pathlib.Path(schema_path or BASE_DIR / "schema_sqlite.sql")

    @classmethod
    async def connect(cls, path: str) -> "SQLiteDatabase":
        file = pathlib.Path(path)
        if str(file.parent) not in ("", "."):
            file.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(
            str(file),
            isolation_level=None,  # autocommit, matching asyncpg's behavior
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        return cls(conn)

    async def apply_schema(self) -> None:
        await self._conn.executescript(self._schema_path.read_text())

    async def execute(self, sql: str, *args: Any) -> int:
        q, a = _translate(sql, args)
        cur = await self._conn.execute(q, a)
        count = cur.rowcount
        await cur.close()
        return max(count, 0)

    async def fetch(self, sql: str, *args: Any) -> list[dict]:
        q, a = _translate(sql, args)
        cur = await self._conn.execute(q, a)
        rows = await cur.fetchall()
        await cur.close()
        return [dict(row) for row in rows]

    async def fetchrow(self, sql: str, *args: Any) -> dict | None:
        q, a = _translate(sql, args)
        cur = await self._conn.execute(q, a)
        row = await cur.fetchone()
        await cur.close()
        return dict(row) if row is not None else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        q, a = _translate(sql, args)
        cur = await self._conn.execute(q, a)
        row = await cur.fetchone()
        await cur.close()
        return row[0] if row is not None else None

    async def purge_logs(self, days: int) -> int:
        if days <= 0:
            return 0
        return await self.execute(
            "DELETE FROM bot_logs WHERE timestamp < datetime('now', '-' || $1 || ' days')",
            days,
        )

    async def close(self) -> None:
        await self._conn.close()


class MySQLDatabase:
    name = "mysql"

    def __init__(self, pool: aiomysql.Pool, schema_path: pathlib.Path | None = None):
        self._pool = pool
        self._schema_path = pathlib.Path(schema_path or BASE_DIR / "schema_mysql.sql")

    @classmethod
    async def connect(cls) -> "MySQLDatabase":
        import asyncio

        kwargs = dict(
            host=os.getenv("MYSQL_HOST", "mysql"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER", "botuser"),
            password=os.getenv("MYSQL_PASSWORD", ""),
            db=os.getenv("MYSQL_DB", "botdb"),
            minsize=1,
            maxsize=int(os.getenv("MYSQL_POOL_MAX", "2")),
            autocommit=True,
            charset="utf8mb4",
        )
        for attempt in range(1, 11):
            try:
                pool = await aiomysql.create_pool(**kwargs)
                return cls(pool)
            except (OSError, aiomysql.Error) as exc:
                logger.warning("MySQL connect attempt %d/10 failed: %s", attempt, exc)
                await asyncio.sleep(3)
        raise RuntimeError("Could not connect to MySQL")

    @contextlib.asynccontextmanager
    async def _cursor(self):
        async with self._pool.acquire() as conn:
            async with conn.cursor() as cur:
                yield cur

    def _prepare(self, sql: str, args: tuple) -> tuple[str, tuple]:
        sql = _rewrite_on_conflict(sql)
        query, ordered = _translate(sql, args, "%s", escape_percent=True)
        return query, tuple(_mysql_arg(value) for value in ordered)

    async def apply_schema(self) -> None:
        statements = _split_sql_statements(self._schema_path.read_text())
        # MySQL warns when IF NOT EXISTS skips an existing table; expected here.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Warning)
            async with self._cursor() as cur:
                for statement in statements:
                    await cur.execute(statement)

    async def execute(self, sql: str, *args: Any) -> int:
        query, ordered = self._prepare(sql, args)
        async with self._cursor() as cur:
            await cur.execute(query, ordered)
            return max(cur.rowcount, 0)

    async def save_guild_command(self, name, action, payload, roles, guild_id, channels) -> bool:
        # A guild save never changes guild_id. NULL fails every comparison.
        sql = _COMMAND_INSERT + " ON DUPLICATE KEY UPDATE " + ", ".join(
            f"{col} = IF(guild_id = VALUES(guild_id), VALUES({col}), {col})"
            for col in ("action_type", "reply_text", "required_roles", "channel_ids")
        )
        query, args = self._prepare(sql, (name, action, payload, roles, guild_id, channels))
        async with self._pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor() as cur:
                    await cur.execute(query, args)
                    allowed = True
                    if cur.rowcount != 2:
                        # Only a changed update (2) is unambiguous. A no-op can mean
                        # identical or denied (0, or 1 like an insert with FOUND_ROWS).
                        # Check while InnoDB still holds the row's exclusive lock.
                        await cur.execute(
                            "SELECT guild_id FROM dynamic_commands WHERE name = %s FOR UPDATE",
                            (name,),
                        )
                        row = await cur.fetchone()
                        allowed = row is not None and row[0] == guild_id
                await conn.commit()
                return allowed
            except BaseException:
                await conn.rollback()
                raise

    async def fetch(self, sql: str, *args: Any) -> list[dict]:
        query, ordered = self._prepare(sql, args)
        async with self._cursor() as cur:
            await cur.execute(query, ordered)
            rows = await cur.fetchall()
            columns = [description[0] for description in (cur.description or ())]
            return [_row_to_dict(columns, row) for row in rows]

    async def fetchrow(self, sql: str, *args: Any) -> dict | None:
        query, ordered = self._prepare(sql, args)
        async with self._cursor() as cur:
            await cur.execute(query, ordered)
            row = await cur.fetchone()
            if row is None:
                return None
            columns = [description[0] for description in (cur.description or ())]
            return _row_to_dict(columns, row)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        returning = _RETURNING_RE.search(sql)
        if returning:
            base = sql[: returning.start()].rstrip()
            column = returning.group(1)
            if _INSERT_RE.match(base):
                query, ordered = self._prepare(base, args)
                async with self._cursor() as cur:
                    await cur.execute(query, ordered)
                    return cur.lastrowid if cur.rowcount else None
            delete = _DELETE_RE.match(base)
            if delete:
                table, where = delete.group(1), delete.group(2)
                select_sql = f"SELECT {column} FROM {table} WHERE {where}"
                select_query, select_args = self._prepare(select_sql, args)
                delete_query, delete_args = self._prepare(base, args)
                async with self._cursor() as cur:
                    await cur.execute(select_query, select_args)
                    row = await cur.fetchone()
                    if row is None:
                        return None
                    value = row[0]
                    await cur.execute(delete_query, delete_args)
                    return value if cur.rowcount else None
            raise ValueError(
                f"RETURNING is not supported for this MySQL statement: {sql!r}"
            )

        query, ordered = self._prepare(sql, args)
        async with self._cursor() as cur:
            await cur.execute(query, ordered)
            row = await cur.fetchone()
            return row[0] if row is not None else None

    async def purge_logs(self, days: int) -> int:
        if days <= 0:
            return 0
        return await self.execute(
            "DELETE FROM bot_logs WHERE timestamp < DATE_SUB(NOW(), INTERVAL $1 DAY)",
            days,
        )

    async def close(self) -> None:
        self._pool.close()
        await self._pool.wait_closed()


async def create_database() -> Database:
    """Create the backend selected by the DB_TYPE environment variable."""
    db_type = (os.getenv("DB_TYPE", "postgres").strip().lower() or "postgres")
    if db_type in ("postgres", "postgresql"):
        return await PostgresDatabase.connect()
    if db_type == "sqlite":
        path = os.getenv("SQLITE_PATH", "bot.db").strip() or "bot.db"
        return await SQLiteDatabase.connect(path)
    if db_type == "mysql":
        return await MySQLDatabase.connect()
    raise ValueError(
        f"Unsupported DB_TYPE {db_type!r}. Supported values: {', '.join(SUPPORTED_BACKENDS)}"
    )

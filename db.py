"""Database backends for the bot.

Cogs only use the small async interface on `Database`:
    execute(sql, *args) -> affected row count
    fetch(sql, *args)   -> list of dict rows
    fetchrow(...)       -> dict row or None
    fetchval(...)       -> first column of the first row or None
    apply_schema()      -> create/upgrade tables

Queries are written with PostgreSQL-style `$1` placeholders. Backends that use
another syntax (SQLite uses `?`) translate placeholders in `_translate`.
Select the backend with DB_TYPE=postgres|sqlite.
"""
import json
import logging
import os
import pathlib
import re
import sqlite3
from typing import Any, Protocol

import aiosqlite
import asyncpg

logger = logging.getLogger("bot.db")

BASE_DIR = pathlib.Path(__file__).parent
SUPPORTED_BACKENDS = ("postgres", "sqlite")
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
    async def close(self) -> None: ...


def _translate(sql: str, args: tuple) -> tuple[str, tuple]:
    """Rewrite `$1..$n` placeholders to `?` and order args to match."""
    order: list[int] = []

    def repl(match: re.Match) -> str:
        order.append(int(match.group(1)) - 1)
        return "?"

    translated = _PLACEHOLDER_RE.sub(repl, sql)
    return translated, tuple(args[i] for i in order)


def _parse_status_count(status: str) -> int:
    """Turn asyncpg status strings such as 'INSERT 0 1' into a row count."""
    try:
        return int(status.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


class PostgresDatabase:
    name = "postgres"

    def __init__(self, pool: asyncpg.Pool, schema_path: pathlib.Path | None = None):
        self._pool = pool
        self._schema_path = pathlib.Path(schema_path or BASE_DIR / "schema.sql")

    @classmethod
    async def connect(cls) -> "PostgresDatabase":
        import asyncio

        kwargs = dict(
            host=os.getenv("DB_HOST", "db"),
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

    async def close(self) -> None:
        await self._conn.close()


async def create_database() -> Database:
    """Create the backend selected by the DB_TYPE environment variable."""
    db_type = (os.getenv("DB_TYPE", "postgres").strip().lower() or "postgres")
    if db_type in ("postgres", "postgresql"):
        return await PostgresDatabase.connect()
    if db_type == "sqlite":
        path = os.getenv("SQLITE_PATH", "bot.db").strip() or "bot.db"
        return await SQLiteDatabase.connect(path)
    raise ValueError(
        f"Unsupported DB_TYPE {db_type!r}. Supported values: {', '.join(SUPPORTED_BACKENDS)}"
    )

"""Tests for the database backend layer.

Run from the project folder:
    python tests/test_db.py

SQLite tests use a real temporary database file. The PostgreSQL and MySQL
wrappers use fake drivers; no database server is required.
"""
import asyncio
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   <-- {detail}"))


class FakePgConn:
    def __init__(self, owner):
        self.owner = owner

    async def execute(self, sql):
        self.owner.schema_sql = sql


class FakePgPool:
    def __init__(self):
        self.status = {}
        self.rows = []
        self.row = None
        self.value = None
        self.closed = False
        self.schema_sql = None
        self.queries = []
        self.conn = FakePgConn(self)

    def acquire(self):
        pool = self

        class CM:
            async def __aenter__(self):
                return pool.conn

            async def __aexit__(self, *exc):
                return False

        return CM()

    async def execute(self, sql, *args):
        self.queries.append((sql, args))
        return self.status.get(sql, "INSERT 0 1")

    async def fetch(self, sql, *args):
        return [dict(r) for r in self.rows]

    async def fetchrow(self, sql, *args):
        return dict(self.row) if self.row is not None else None

    async def fetchval(self, sql, *args):
        return self.value

    async def close(self):
        self.closed = True


async def test_sqlite():
    from db import create_database

    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "nested", "bot.db")
        os.environ["DB_TYPE"] = "sqlite"
        os.environ["SQLITE_PATH"] = path

        db = await create_database()
        check("create_database selects sqlite backend", db.name == "sqlite", db.name)

        await db.apply_schema()
        tables = {
            r["name"]
            for r in await db.fetch("SELECT name FROM sqlite_master WHERE type='table'")
        }
        check(
            "schema creates all tables",
            {"dynamic_commands", "dynamic_triggers", "bot_logs", "bot_admins", "schedules"} <= tables,
            tables,
        )
        await db.apply_schema()
        check("schema can be applied twice", True)

        n = await db.execute(
            "INSERT INTO bot_admins (user_id, added_by) VALUES ($1, $2)", 10, 1
        )
        check("execute returns affected row count", n == 1, n)
        n2 = await db.execute(
            "INSERT INTO bot_admins (user_id, added_by) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            10,
            1,
        )
        check("duplicate insert affects 0 rows", n2 == 0, n2)

        rows = await db.fetch("SELECT user_id FROM bot_admins ORDER BY user_id")
        check("fetch returns list of dicts", rows == [{"user_id": 10}], rows)
        row = await db.fetchrow(
            "SELECT user_id, added_by FROM bot_admins WHERE user_id = $1", 10
        )
        check("fetchrow returns dict", row == {"user_id": 10, "added_by": 1}, row)
        missing = await db.fetchrow(
            "SELECT user_id FROM bot_admins WHERE user_id = $1", 999
        )
        check("fetchrow returns None when missing", missing is None, missing)

        tid = await db.fetchval(
            "INSERT INTO dynamic_triggers "
            "(guild_id, match_type, pattern, action_type, payload) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            5,
            "word",
            "hi",
            "reply",
            "hello",
        )
        check("fetchval returns RETURNING id", tid == 1, tid)

        await db.execute(
            "INSERT INTO dynamic_commands "
            "(name, action_type, reply_text, required_roles, guild_id, channel_ids) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            "vault",
            "reply",
            "secret",
            [101, 102],
            55,
            [201],
        )
        row = await db.fetchrow(
            "SELECT name, required_roles, guild_id, channel_ids "
            "FROM dynamic_commands WHERE name = $1",
            "vault",
        )
        check(
            "list columns round-trip",
            row
            == {
                "name": "vault",
                "required_roles": [101, 102],
                "guild_id": 55,
                "channel_ids": [201],
            },
            row,
        )

        await db.execute(
            "INSERT INTO dynamic_commands "
            "(name, action_type, reply_text, required_roles, guild_id, channel_ids) "
            "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (name) DO UPDATE SET "
            "reply_text = EXCLUDED.reply_text, required_roles = EXCLUDED.required_roles, "
            "guild_id = EXCLUDED.guild_id, channel_ids = EXCLUDED.channel_ids",
            "vault",
            "reply",
            "public",
            [],
            None,
            [],
        )
        row = await db.fetchrow(
            "SELECT reply_text, required_roles, guild_id, channel_ids "
            "FROM dynamic_commands WHERE name = $1",
            "vault",
        )
        check(
            "upsert updates row",
            row
            == {
                "reply_text": "public",
                "required_roles": [],
                "guild_id": None,
                "channel_ids": [],
            },
            row,
        )

        v = await db.fetchval("SELECT $2 || '-' || $1", "a", "b")
        check("$n placeholders map to args in order", v == "b-a", v)

        d1 = await db.execute("DELETE FROM dynamic_commands WHERE name = $1", "vault")
        d2 = await db.execute("DELETE FROM dynamic_commands WHERE name = $1", "vault")
        check("delete returns 1 then 0", (d1, d2) == (1, 0), (d1, d2))

        await db.execute(
            "INSERT INTO bot_logs (level, command, user_id) VALUES ($1, $2, $3)",
            "INFO",
            "ping",
            10,
        )
        log = await db.fetchrow(
            "SELECT level, command, user_id FROM bot_logs ORDER BY id DESC LIMIT 1"
        )
        check(
            "bot_logs insert/select",
            log == {"level": "INFO", "command": "ping", "user_id": 10},
            log,
        )

        await db.execute(
            "INSERT INTO bot_logs (level, command, user_id, timestamp) "
            "VALUES ($1, $2, $3, datetime('now', '-40 days'))",
            "INFO",
            "oldcmd",
            10,
        )
        await db.execute(
            "INSERT INTO bot_logs (level, command, user_id, timestamp) "
            "VALUES ($1, $2, $3, datetime('now', '-5 days'))",
            "INFO",
            "recentcmd",
            10,
        )
        zero = await db.purge_logs(0)
        count_after_zero = await db.fetchval("SELECT COUNT(*) FROM bot_logs")
        check(
            "sqlite purge_logs(0) deletes nothing",
            zero == 0 and count_after_zero == 3,
            (zero, count_after_zero),
        )
        removed = await db.purge_logs(30)
        remaining = [
            r["command"] for r in await db.fetch("SELECT command FROM bot_logs ORDER BY id")
        ]
        check(
            "sqlite purge_logs deletes only rows older than N days",
            removed == 1 and remaining == ["ping", "recentcmd"],
            (removed, remaining),
        )

        await db.close()
        db2 = await create_database()
        await db2.apply_schema()
        rows = await db2.fetch("SELECT user_id FROM bot_admins")
        check("data persists in sqlite file", rows == [{"user_id": 10}], rows)
        await db2.close()


async def test_unknown_backend():
    from db import create_database

    os.environ["DB_TYPE"] = "oracle"
    try:
        await create_database()
        check("unknown DB_TYPE is rejected", False, "no error raised")
    except ValueError as exc:
        msg = str(exc)
        check(
            "unknown DB_TYPE is rejected with supported options",
            "postgres" in msg and "sqlite" in msg and "mysql" in msg,
            msg,
        )


async def test_postgres_wrapper():
    from db import PostgresDatabase

    with tempfile.TemporaryDirectory() as td:
        schema = pathlib.Path(td) / "schema.sql"
        schema.write_text("CREATE TABLE x (a INT);")

        pool = FakePgPool()
        db = PostgresDatabase(pool, schema)
        await db.apply_schema()
        check(
            "postgres apply_schema executes schema file",
            pool.schema_sql == "CREATE TABLE x (a INT);",
            pool.schema_sql,
        )

        pool.status["INSERT 0 1"] = "INSERT 0 1"
        check(
            "postgres execute parses affected count",
            await db.execute("INSERT 0 1") == 1,
        )
        pool.status["DELETE 0"] = "DELETE 0"
        check(
            "postgres execute returns 0 for DELETE 0",
            await db.execute("DELETE 0") == 0,
        )

        pool.rows = [{"user_id": 1}, {"user_id": 2}]
        rows = await db.fetch("SELECT ...")
        check(
            "postgres fetch returns list of dicts",
            rows == [{"user_id": 1}, {"user_id": 2}] and type(rows[0]) is dict,
            rows,
        )
        pool.row = {"name": "x"}
        check(
            "postgres fetchrow returns dict",
            await db.fetchrow("SELECT ...") == {"name": "x"},
        )
        pool.row = None
        check("postgres fetchrow returns None when missing", await db.fetchrow("x") is None)
        pool.value = 42
        check("postgres fetchval returns value", await db.fetchval("x") == 42)

        purge_sql = (
            "DELETE FROM bot_logs WHERE timestamp < now() - make_interval(days => $1)"
        )
        pool.status[purge_sql] = "DELETE 2"
        n = await db.purge_logs(30)
        sql, args = pool.queries[-1]
        check(
            "postgres purge_logs deletes rows older than N days",
            n == 2 and sql == purge_sql and args == (30,),
            (n, sql, args),
        )
        before = len(pool.queries)
        n0 = await db.purge_logs(0)
        check(
            "postgres purge_logs(0) is a no-op",
            n0 == 0 and len(pool.queries) == before,
            (n0, pool.queries[before:]),
        )

        await db.close()
        check("postgres close closes pool", pool.closed)


async def test_command_ownership():
    """Run the cog against each backend, using SQLite to evaluate the fake drivers' SQL."""
    import discord
    from discord.ext import commands
    from actions import ACTIONS
    from cogs.dynamic import Dynamic
    from db import MySQLDatabase, PostgresDatabase, SQLiteDatabase
    from test_mysql import FakeCursor, FakePool

    with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(
        os.path.join(td, "drivers.db"), isolation_level=None, detect_types=sqlite3.PARSE_DECLTYPES
    )) as store:
        store.executescript((pathlib.Path(__file__).resolve().parents[1] / "schema_sqlite.sql").read_text())

        class CommandPgPool(FakePgPool):
            async def execute(self, sql, *args):
                count = store.execute(sql.replace("$", "?"), args).rowcount
                return f"INSERT 0 {count}"

            async def fetchrow(self, sql, *args):
                row = store.execute(sql.replace("$", "?"), args).fetchone()
                return {"guild_id": row[0]} if row else None

        class CommandCursor(FakeCursor):
            async def execute(self, sql, args=()):
                # Adapt the driver's dialect, preserving all assignment expressions.
                if "FOR UPDATE" in sql:
                    assert store.in_transaction, "ownership check must still hold the row lock"
                sql = sql.replace("%s", "?").replace(" FOR UPDATE", "")
                prefix, duplicate, update = sql.partition("ON DUPLICATE KEY UPDATE")
                if duplicate:
                    update = re.sub(r"VALUES\((\w+)\)", r"excluded.\1", update)
                    sql = prefix + "ON CONFLICT(name) DO UPDATE SET " + update.replace("IF(", "IIF(")
                before = store.execute("SELECT * FROM dynamic_commands").fetchone()
                cur = store.execute(sql, args)
                self.description = cur.description
                self._rows = cur.fetchall()
                self.rowcount = cur.rowcount
                if duplicate and before:
                    after = store.execute("SELECT * FROM dynamic_commands").fetchone()
                    self.rowcount = int(pool.found_rows) if before == after else 2

        pool = FakePool()
        pool.found_rows = False
        pool.conn.cursor_obj = CommandCursor(pool)
        pool.conn.begin = AsyncMock(side_effect=lambda: store.execute("BEGIN"))
        pool.conn.commit = AsyncMock(side_effect=store.commit)
        pool.conn.rollback = AsyncMock(side_effect=store.rollback)
        sqlite = await SQLiteDatabase.connect(os.path.join(td, "real.db"))
        await sqlite.apply_schema()
        try:
            for db in (sqlite, PostgresDatabase(CommandPgPool()), MySQLDatabase(pool)):
                bot = commands.Bot(command_prefix="!", intents=discord.Intents.none(), owner_ids={1})
                bot.db = db
                cog = Dynamic(bot)
                ctx = NS(bot=bot, author=NS(id=2), guild=NS(id=10), interaction=None,
                         clean_prefix="!", send=AsyncMock())
                select = "SELECT * FROM dynamic_commands WHERE name = 'race'"

                async def read_row():
                    if db is sqlite:
                        return await db.fetchrow(select)
                    return store.execute(select).fetchone()

                cases = [(20, False), (None, False)]
                if db.name == "mysql":
                    cases.append((30, True))  # Also exercise CLIENT.FOUND_ROWS.
                for winner, found_rows in cases:
                    pool.found_rows = found_rows
                    # Ownership passes at SELECT. Another save wins during parse.
                    await db.execute("DELETE FROM dynamic_commands")
                    await db.execute("INSERT INTO dynamic_commands (name, reply_text, guild_id) "
                                     "VALUES ('race', 'original', 10)")
                    snapshots = []

                    async def interleave(ctx, args):
                        await db.execute("UPDATE dynamic_commands SET action_type = 'dm', "
                                         "reply_text = 'winner', required_roles = $1, guild_id = $2, "
                                         "channel_ids = $3 WHERE name = 'race'", [77], winner, [88])
                        snapshots.append(await read_row())
                        return args

                    with patch.object(ACTIONS["reply"], "parse", interleave):
                        await cog.add.callback(cog, ctx, "race", "reply", args="loser")
                    check(f"{db.name}: concurrent owner {winner} keeps every column",
                          snapshots == [await read_row()])
                    check(f"{db.name}: rejected save for owner {winner} never registers",
                          ctx.send.await_args.args == ("That name is already used by another server.",)
                          and bot.get_command("race") is None)
                    cog._unregister("race")

                pool.found_rows = False
                ctx.author.id = 1
                await cog.add.callback(cog, ctx, "race", "reply", args="--server allowed")
                ctx.author.id = 2
                cog._unregister("race")
                await cog.add.callback(cog, ctx, "race", "reply", args="allowed")
                check(f"{db.name}: identical guild save succeeds after owner override",
                      "saved" in ctx.send.await_args.args[0] and bot.get_command("race") is not None)
                await cog.add.callback(cog, ctx, "race", "reply", args="changed")
                row = await read_row()
                check(f"{db.name}: same guild can change the payload",
                      (row["reply_text"] if db is sqlite else row[1]) == "changed")
        finally:
            await sqlite.close()


async def check_schedules(db, check):
    """Exercise the same writes through each driver, including its schema twice."""
    import db as backend

    await db.apply_schema()
    name = db.name
    sid = await backend.add_schedule(db, 10, 20, 30, "reply", "news", "every", None, 0, 900, 1000)
    await db.apply_schema()
    select = "SELECT * FROM schedules WHERE guild_id = $1 AND id = $2"
    row = await db.fetchrow(select, 10, sid)
    check(f"{name}: schedule survives schema reapplication",
          sid == 1 and row["payload"] == "news" and row["next_due"] == 1000)
    claim = backend.claim_schedule
    check(f"{name}: no early or cross-guild claim",
          await claim(db, row, 999) is None and await claim(db, dict(row, guild_id=11), 2801) is None)
    check(f"{name}: only one worker advances from the original due time",
          await claim(db, row, 2801) == 2800 and await claim(db, row, 2801) is None)
    await db.apply_schema()
    saved = await db.fetchrow(select, 10, sid)
    check(f"{name}: pending claim and missed count persist",
          (saved["next_due"], saved["last_claimed"], saved["claimed_at"], saved["outcome"],
           saved["missed_count"]) == (3700, 2800, 2801, "pending", 2))
    await db.execute("UPDATE schedules SET enabled = 0, outcome = 'disabled' WHERE id = $1", sid)
    check(f"{name}: disabled rows cannot be claimed", await claim(db, saved, 3700) is None)


async def test_schedules():
    from db import PostgresDatabase, SQLiteDatabase

    sqlite = await SQLiteDatabase.connect(":memory:")
    try:
        await check_schedules(sqlite, check)
    finally:
        await sqlite.close()

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as store:
        store.row_factory = sqlite3.Row

        class ScheduleConn:
            async def execute(self, sql):
                # Evaluate the actual schedules DDL, omitting unrelated PG-only types.
                ddl = sql[sql.index("CREATE TABLE IF NOT EXISTS schedules "):]
                store.executescript(ddl.replace("BIGSERIAL", "INTEGER"))

        class SchedulePool(FakePgPool):
            def query(self, sql, args):
                return store.execute(sql.replace("$", "?"), args)

            async def fetch(self, sql, *args):
                return self.query(sql, args).fetchall()

            async def fetchval(self, sql, *args):
                row = self.query(sql, args).fetchone()
                return row[0] if row else None

            async def fetchrow(self, sql, *args):
                return self.query(sql, args).fetchone()

            async def execute(self, sql, *args):
                return f"UPDATE {self.query(sql, args).rowcount}"

        pool = SchedulePool()
        pool.conn = ScheduleConn()
        await check_schedules(PostgresDatabase(pool), check)


async def main():
    try:
        await test_sqlite()
        await test_unknown_backend()
        await test_postgres_wrapper()
        await test_command_ownership()
        await test_schedules()
    finally:
        for key in ("DB_TYPE", "SQLITE_PATH"):
            os.environ.pop(key, None)

    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

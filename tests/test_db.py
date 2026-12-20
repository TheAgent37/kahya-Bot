"""Tests for the database backend layer.

Run from the project folder:
    python tests/test_db.py

SQLite tests use a real temporary database file. The PostgreSQL wrapper is
tested against a fake pool; no PostgreSQL server is required.
"""
import asyncio
import os
import pathlib
import sys
import tempfile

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
            {"dynamic_commands", "dynamic_triggers", "bot_logs", "bot_admins"} <= tables,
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


async def main():
    try:
        await test_sqlite()
        await test_unknown_backend()
        await test_postgres_wrapper()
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

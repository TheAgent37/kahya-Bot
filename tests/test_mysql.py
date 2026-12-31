"""Tests for the MySQL backend using a fake aiomysql driver.

Run from the project folder:
    python tests/test_mysql.py

No MySQL server is required. The fake pool records the SQL and arguments that
would be sent to the driver; the real MySQLDatabase translation, schema
loading, JSON handling and RETURNING emulation are exercised.
"""
import asyncio
import json
import os
import pathlib
import re
import sqlite3
import sys
import warnings
from contextlib import closing
from dataclasses import dataclass, field

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   <-- {detail}"))


@dataclass
class FakeResult:
    rows: list = field(default_factory=list)
    rowcount: int = 0
    lastrowid: int = 0
    description: list | None = None


class FakeCursor:
    def __init__(self, pool):
        self.pool = pool
        self.rowcount = -1
        self.lastrowid = 0
        self.description = None
        self._rows = []
        self.closed = False

    async def execute(self, sql, args=None):
        self.pool.queries.append((sql, args))
        if self.pool.warn_on_execute:
            warnings.warn("Table already exists", Warning)
        result = self.pool.results.pop(0) if self.pool.results else FakeResult(rowcount=1)
        self.rowcount = result.rowcount
        self.lastrowid = result.lastrowid
        self.description = result.description
        self._rows = list(result.rows)

    async def fetchall(self):
        return list(self._rows)

    async def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    async def close(self):
        self.closed = True


class FakeCursorCM:
    def __init__(self, cursor):
        self.cursor = cursor

    async def __aenter__(self):
        return self.cursor

    async def __aexit__(self, *exc):
        await self.cursor.close()
        return False


class FakeConn:
    def __init__(self, pool):
        self.pool = pool
        self.cursor_obj = FakeCursor(pool)

    def cursor(self):
        return FakeCursorCM(self.cursor_obj)


class FakeAcquireCM:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self):
        self.queries = []
        self.results = []
        self.conn = FakeConn(self)
        self.closed = False
        self.waited = False
        self.warn_on_execute = False

    def acquire(self):
        return FakeAcquireCM(self.conn)

    def queue(self, **kwargs):
        self.results.append(FakeResult(**kwargs))

    def close(self):
        self.closed = True

    async def wait_closed(self):
        self.waited = True


def _clean_env():
    for key in (
        "DB_TYPE",
        "SQLITE_PATH",
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MYSQL_USER",
        "MYSQL_PASSWORD",
        "MYSQL_DB",
        "MYSQL_POOL_MAX",
    ):
        os.environ.pop(key, None)


async def test_create_database_selects_mysql():
    import db

    original = db.aiomysql.create_pool
    created = {}
    pool = FakePool()

    async def fake_create_pool(**kwargs):
        created.update(kwargs)
        return pool

    db.aiomysql.create_pool = fake_create_pool
    try:
        os.environ.update(
            DB_TYPE="mysql",
            MYSQL_HOST="mysql.example",
            MYSQL_PORT="3307",
            MYSQL_USER="botuser",
            MYSQL_PASSWORD="pw",
            MYSQL_DB="botdb",
            MYSQL_POOL_MAX="5",
        )
        database = await db.create_database()
        check("create_database selects mysql backend", database.name == "mysql", database.name)
        check(
            "mysql connect uses MYSQL_* environment variables",
            created.get("host") == "mysql.example"
            and created.get("port") == 3307
            and created.get("user") == "botuser"
            and created.get("password") == "pw"
            and created.get("db") == "botdb",
            created,
        )
        check(
            "mysql connect uses autocommit and utf8mb4",
            created.get("autocommit") is True and created.get("charset") == "utf8mb4",
            created,
        )
        check("mysql pool size comes from MYSQL_POOL_MAX", created.get("maxsize") == 5, created)

        await database.apply_schema()
        statements = [sql for sql, _ in pool.queries]
        check("mysql schema executes five CREATE TABLE statements", len(statements) == 5, statements)
        check(
            "mysql schema creates all tables",
            all(
                f"CREATE TABLE IF NOT EXISTS {table}" in statements[i]
                for i, table in enumerate(
                    ("dynamic_commands", "dynamic_triggers", "bot_logs", "bot_admins", "schedules")
                )
            ),
            statements,
        )
        check(
            "mysql schema uses InnoDB and utf8mb4",
            all("ENGINE=InnoDB" in sql and "utf8mb4" in sql for sql in statements),
            statements,
        )

        await database.close()
        check("mysql close closes and waits for the pool", pool.closed and pool.waited)
    finally:
        db.aiomysql.create_pool = original
        _clean_env()


async def test_mysql_queries():
    from db import MySQLDatabase

    pool = FakePool()
    database = MySQLDatabase(pool)

    pool.queue(rowcount=3)
    n = await database.execute("UPDATE some_table SET a = $2, b = $1", "first", "second")
    sql, args = pool.queries[-1]
    check("mysql execute returns affected row count", n == 3, n)
    check(
        "mysql translates $n placeholders and reorders args",
        sql == "UPDATE some_table SET a = %s, b = %s" and args == ("second", "first"),
        (sql, args),
    )

    pool.queue(rowcount=1)
    await database.execute("UPDATE some_table SET note = '50%' WHERE id = $1", 7)
    sql, args = pool.queries[-1]
    check(
        "mysql escapes literal percent signs for driver formatting",
        sql == "UPDATE some_table SET note = '50%%' WHERE id = %s" and args == (7,),
        (sql, args),
    )

    pool.queue(rowcount=1)
    await database.execute(
        "INSERT INTO dynamic_commands (name, required_roles, channel_ids) "
        "VALUES ($1, $2, $3)",
        "vault",
        [101, 102],
        [],
    )
    sql, args = pool.queries[-1]
    check(
        "mysql encodes list arguments as JSON",
        args[0] == "vault"
        and isinstance(args[1], str)
        and json.loads(args[1]) == [101, 102]
        and isinstance(args[2], str)
        and json.loads(args[2]) == [],
        args,
    )

    pool.queue(rowcount=0)
    n = await database.execute(
        "INSERT INTO bot_admins (user_id, added_by) VALUES ($1, $2) ON CONFLICT DO NOTHING",
        10,
        1,
    )
    sql, args = pool.queries[-1]
    check(
        "mysql ON CONFLICT DO NOTHING becomes a no-op ON DUPLICATE KEY UPDATE",
        n == 0
        and sql
        == "INSERT INTO bot_admins (user_id, added_by) VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE user_id = user_id"
        and args == (10, 1),
        (n, sql, args),
    )

    pool.queue(rowcount=2)
    await database.execute(
        """
        INSERT INTO dynamic_commands
            (name, action_type, reply_text, required_roles, guild_id, channel_ids)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (name) DO UPDATE SET
            action_type = EXCLUDED.action_type,
            reply_text = EXCLUDED.reply_text,
            required_roles = EXCLUDED.required_roles,
            guild_id = EXCLUDED.guild_id,
            channel_ids = EXCLUDED.channel_ids
        """,
        "vault",
        "reply",
        "secret",
        [101, 102],
        55,
        [201],
    )
    sql, args = pool.queries[-1]
    check(
        "mysql ON CONFLICT UPDATE becomes ON DUPLICATE KEY UPDATE",
        "ON DUPLICATE KEY UPDATE" in sql
        and "ON CONFLICT" not in sql
        and "EXCLUDED" not in sql
        and "action_type = VALUES(action_type)" in sql
        and "channel_ids = VALUES(channel_ids)" in sql,
        sql,
    )
    check(
        "mysql upsert keeps all six arguments",
        len(args) == 6 and json.loads(args[3]) == [101, 102] and json.loads(args[5]) == [201],
        args,
    )

    pool.queue(
        rows=[
            ("vault", "[101, 102]", 55, "[201]"),
            ("hello", b"[]", None, "[]"),
        ],
        description=[
            ("name", 253, None, None, None, None, None),
            ("required_roles", 245, None, None, None, None, None),
            ("guild_id", 8, None, None, None, None, None),
            ("channel_ids", 245, None, None, None, None, None),
        ],
    )
    rows = await database.fetch(
        "SELECT name, required_roles, guild_id, channel_ids FROM dynamic_commands ORDER BY name"
    )
    check(
        "mysql fetch returns dicts and decodes JSON list columns",
        rows
        == [
            {"name": "vault", "required_roles": [101, 102], "guild_id": 55, "channel_ids": [201]},
            {"name": "hello", "required_roles": [], "guild_id": None, "channel_ids": []},
        ],
        rows,
    )

    pool.queue(rows=[], description=[("id", 8, None, None, None, None, None)])
    check(
        "mysql fetchrow returns None when missing",
        await database.fetchrow("SELECT id FROM dynamic_triggers WHERE id = $1", 99) is None,
    )

    pool.queue(
        rows=[("b", "a")],
        description=[("second", 253, None, None, None, None, None), ("first", 253, None, None, None, None, None)],
    )
    value = await database.fetchval("SELECT $2 AS second, $1 AS first", "a", "b")
    sql, args = pool.queries[-1]
    check(
        "mysql fetchval returns the first column with reordered args",
        value == "b" and sql == "SELECT %s AS second, %s AS first" and args == ("b", "a"),
        (value, sql, args),
    )

    pool.queue(rowcount=1, lastrowid=7)
    value = await database.fetchval(
        """
        INSERT INTO dynamic_triggers
            (guild_id, match_type, pattern, action_type, payload, created_by,
             required_roles, channel_ids)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id
        """,
        5,
        "word",
        "hi",
        "reply",
        "hello",
        10,
        [101],
        [201],
    )
    sql, args = pool.queries[-1]
    check(
        "mysql INSERT RETURNING id uses lastrowid",
        value == 7 and "RETURNING" not in sql and sql.count("%s") == 8,
        (value, sql),
    )
    check(
        "mysql insert returning encodes JSON arguments",
        json.loads(args[6]) == [101] and json.loads(args[7]) == [201],
        args,
    )

    pool.queue(
        rows=[(55,)],
        description=[("guild_id", 8, None, None, None, None, None)],
    )
    pool.queue(rowcount=1)
    value = await database.fetchval(
        "DELETE FROM dynamic_triggers WHERE id = $1 RETURNING guild_id", 3
    )
    select_sql, select_args = pool.queries[-2]
    delete_sql, delete_args = pool.queries[-1]
    check(
        "mysql DELETE RETURNING emulates a select before delete",
        value == 55
        and select_sql == "SELECT guild_id FROM dynamic_triggers WHERE id = %s"
        and select_args == (3,)
        and delete_sql == "DELETE FROM dynamic_triggers WHERE id = %s"
        and delete_args == (3,),
        (value, select_sql, select_args, delete_sql, delete_args),
    )

    before = len(pool.queries)
    pool.queue(rows=[], description=[("guild_id", 8, None, None, None, None, None)])
    value = await database.fetchval(
        "DELETE FROM dynamic_triggers WHERE id = $1 RETURNING guild_id", 404
    )
    check(
        "mysql DELETE RETURNING returns None when missing",
        value is None and len(pool.queries) == before + 1,
        (value, pool.queries[before:]),
    )

    pool.queue(rows=[(55,)], description=[("guild_id", 8, None, None, None, None, None)])
    pool.queue(rowcount=1)
    value = await database.fetchval(
        "DELETE FROM dynamic_triggers WHERE id = $1 AND guild_id = $2 RETURNING guild_id",
        3,
        55,
    )
    select_sql, select_args = pool.queries[-2]
    delete_sql, delete_args = pool.queries[-1]
    check(
        "mysql guarded DELETE RETURNING keeps both placeholders",
        value == 55
        and select_sql
        == "SELECT guild_id FROM dynamic_triggers WHERE id = %s AND guild_id = %s"
        and select_args == (3, 55)
        and delete_sql
        == "DELETE FROM dynamic_triggers WHERE id = %s AND guild_id = %s"
        and delete_args == (3, 55),
        (value, select_sql, select_args, delete_sql, delete_args),
    )

    pool.queue(rowcount=4)
    n = await database.purge_logs(30)
    sql, args = pool.queries[-1]
    check(
        "mysql purge_logs uses DATE_SUB interval",
        n == 4
        and sql == "DELETE FROM bot_logs WHERE timestamp < DATE_SUB(NOW(), INTERVAL %s DAY)"
        and args == (30,),
        (n, sql, args),
    )
    before = len(pool.queries)
    n0 = await database.purge_logs(0)
    check(
        "mysql purge_logs(0) is a no-op",
        n0 == 0 and len(pool.queries) == before,
        (n0, pool.queries[before:]),
    )

    await database.close()
    check("mysql close closes and waits for the pool", pool.closed and pool.waited)


async def test_schema_splitter():
    from db import _split_sql_statements

    script = "-- header comment\nCREATE TABLE a (id INT);\n\nCREATE TABLE b (id INT);\n-- trailing\n"
    statements = _split_sql_statements(script)
    check(
        "mysql schema splitter drops comments and splits statements",
        statements == ["CREATE TABLE a (id INT)", "CREATE TABLE b (id INT)"],
        statements,
    )


async def test_schema_warnings_suppressed():
    from db import MySQLDatabase

    pool = FakePool()
    pool.warn_on_execute = True
    database = MySQLDatabase(pool)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await database.apply_schema()
    check(
        "mysql apply_schema suppresses expected table-exists warnings",
        caught == [] and len(pool.queries) == 5,
        (len(caught), len(pool.queries)),
    )


async def test_schedules():
    from db import MySQLDatabase
    from test_db import check_schedules

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as store:
        class ScheduleCursor(FakeCursor):
            async def execute(self, sql, args=()):
                if sql.startswith("CREATE TABLE"):
                    if "schedules (" not in sql:
                        return
                    sql = sql.split(" ENGINE=")[0]
                    sql = re.sub(r"BIGINT\s+NOT NULL AUTO_INCREMENT PRIMARY KEY",
                                 "INTEGER PRIMARY KEY AUTOINCREMENT", sql)
                    sql = re.sub(r",\s*INDEX schedules_due_idx \(enabled, next_due\)", "", sql)
                # Evaluate MySQL's translated placeholders and duplicate insert no-op.
                sql = sql.split(" ON DUPLICATE KEY UPDATE")[0].replace("%s", "?")
                cur = store.execute(sql, args)
                self._rows = cur.fetchall()
                self.description, self.rowcount, self.lastrowid = cur.description, cur.rowcount, cur.lastrowid

        pool = FakePool()
        pool.conn.cursor_obj = ScheduleCursor(pool)
        await check_schedules(MySQLDatabase(pool), check)


async def main():
    try:
        await test_create_database_selects_mysql()
        await test_mysql_queries()
        await test_schema_splitter()
        await test_schema_warnings_suppressed()
        await test_schedules()
    finally:
        _clean_env()

    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

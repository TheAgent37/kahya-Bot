"""Offline test: real discord.py + real cogs, fake Discord objects and an in-memory fake pool.

Run from the project folder (needs discord.py/asyncpg/python-dotenv installed):
    python tests/test_offline.py
It does NOT talk to Discord or PostgreSQL, so SQL syntax and schema.sql are not exercised.
"""
import asyncio, os, pathlib, sys, time, traceback
import json
import shutil
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

OWNER, ADMIN, USER, MODU, STRANGER = (900000000000000000 + i for i in (1, 2, 3, 4, 5))
G_A, G_B = 111111111111111111, 222222222222222222
CH_A1, CH_A2, CH_B1, THREAD_A1, CAT_A = 333333333333333331, 333333333333333332, 444444444444444441, 333333333333333399, 555555555555555551
R_MOD, R_VIP = 666666666666666661, 666666666666666662

os.environ.update(POSTGRES_PASSWORD="x", BOT_PREFIX="!", OWNER_IDS=str(OWNER))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import discord
from discord.ext import commands
import bot as botmod
import db as dbmod

OUT = []          # everything the bot "sent": (channel_id, content, kwargs)
RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   <-- {detail}"))

# ----------------------------------------------------------------- fakes
class FakeChannel(discord.abc.GuildChannel):
    def __init__(self, id, guild, parent_id=None, category_id=None):
        self.id, self.guild, self.parent_id, self.category_id = id, guild, parent_id, category_id
        self.can_manage = True; self.purge = AsyncMock(return_value=list(range(6)))
    def permissions_for(self, m): return NS(manage_messages=self.can_manage, read_message_history=True)
    async def send(self, content=None, **kw):
        OUT.append((self.id, content, kw)); return NS()

class FakeDM:
    id = 1; guild = None
    async def send(self, content=None, **kw):
        OUT.append((self.id, content, kw)); return NS()

class FakeRole:
    def __init__(self, id, name, permissions=None, members=()):
        self.id, self.name = id, name
        self.permissions = permissions or discord.Permissions.none()
        self.managed = False
        self.members = list(members)
    def is_default(self): return False
    def is_assignable(self): return True
    def __ge__(self, other): return False

class FakeGuild:
    def __init__(self, id, name):
        self.id, self.name = id, name
        self.me = NS(id=999, display_name="bot", top_role=NS())
        self._roles = {R_MOD: NS(id=R_MOD, name="Mod Team"), R_VIP: NS(id=R_VIP, name="VIP Üye")} if id == G_A else {}
        self._channels = {}
        self._members = {}
    def get_role(self, i): return self._roles.get(i)
    def get_member(self, i): return self._members.get(i)
    def get_channel(self, i): return self._channels.get(i)
    get_channel_or_thread = get_channel

class FakeMember:
    def __init__(self, id, roles=(), bot=False):
        self.id, self.bot, self.display_name = id, bot, f"user{id % 100}"
        self.roles = [NS(id=r) for r in roles]; self.mention = f"<@{id}>"
        self.send = AsyncMock()
    def __str__(self): return self.display_name

class FakeMessage:
    _n = 0
    def __init__(self, content, author, channel):
        FakeMessage._n += 1
        self.id, self.content, self.author, self.channel = FakeMessage._n, content, author, channel
        self.guild = channel.guild; self._state = MagicMock(); self.mentions = []; self.attachments = []
        self.add_reaction = AsyncMock(); self.remove_reaction = AsyncMock()
        self.edited_at = None
        self.created_at = datetime.now(timezone.utc)

class FakePool:
    def __init__(self):
        self.cmds, self.trigs, self.admins, self.logs, self._tid = {}, {}, {}, [], 0
        self.purged = []
        self.fail_purge = False
        self.closed = False
    @staticmethod
    def _n(s): return " ".join(s.split())
    async def purge_logs(self, days):
        self.purged.append(days)
        if self.fail_purge:
            raise RuntimeError("db down")
        return 2
    async def close(self):
        self.closed = True
    async def execute(self, sql, *a):
        s = self._n(sql)
        if s.startswith("INSERT INTO bot_logs"): self.logs.append(a); return 1
        if s.startswith("INSERT INTO dynamic_commands"):
            n, act, txt, roles, gid, ch = a
            self.cmds[n] = dict(name=n, action_type=act, reply_text=txt, required_roles=list(roles), guild_id=gid, channel_ids=list(ch))
            return 1
        if s.startswith("DELETE FROM dynamic_commands"):
            if len(a) == 2:
                row = self.cmds.get(a[0])
                if row is None or row["guild_id"] != a[1]:
                    return 0
            return 1 if self.cmds.pop(a[0], None) is not None else 0
        if s.startswith("DELETE FROM dynamic_triggers"):
            if "AND guild_id = $2" in s:
                r = self.trigs.get(a[0])
                if r is None or r["guild_id"] != a[1]:
                    return 0
                self.trigs.pop(a[0])
                return 1
            return 1 if self.trigs.pop(a[0], None) is not None else 0
        if s.startswith("INSERT INTO bot_admins"):
            if a[0] in self.admins: return 0
            self.admins[a[0]] = a[1]; return 1
        if s.startswith("DELETE FROM bot_admins"):
            return 1 if self.admins.pop(a[0], 0) != 0 else 0
        raise AssertionError("unhandled execute: " + s)
    async def fetch(self, sql, *a):
        s = self._n(sql)
        if s.startswith("SELECT user_id FROM bot_admins"): return [dict(user_id=u) for u in self.admins]
        if s.startswith("SELECT name, guild_id, required_roles, channel_ids FROM dynamic_commands"): return list(self.cmds.values())
        if s.startswith("SELECT name, action_type, guild_id, required_roles, channel_ids FROM dynamic_commands"):
            return sorted(self.cmds.values(), key=lambda r: r["name"])
        if s.startswith("SELECT id, guild_id, match_type, pattern, action_type, payload, required_roles, channel_ids FROM dynamic_triggers"):
            return [self.trigs[i] for i in sorted(self.trigs)]
        raise AssertionError("unhandled fetch: " + s)
    async def fetchrow(self, sql, *a):
        s = self._n(sql)
        if s.startswith("SELECT action_type, reply_text FROM dynamic_commands WHERE name"):
            return self.cmds.get(a[0])
        if s == "SELECT guild_id FROM dynamic_commands WHERE name = $1":
            row = self.cmds.get(a[0])
            return {"guild_id": row["guild_id"]} if row is not None else None
        if s == "SELECT guild_id FROM dynamic_triggers WHERE id = $1":
            row = self.trigs.get(a[0])
            return {"guild_id": row["guild_id"]} if row is not None else None
        raise AssertionError("unhandled fetchrow: " + s)
    async def fetchval(self, sql, *a):
        s = self._n(sql)
        if s.startswith("INSERT INTO dynamic_triggers"):
            self._tid += 1
            g, m, p, act, pay, by, roles, ch = a
            self.trigs[self._tid] = dict(id=self._tid, guild_id=g, match_type=m, pattern=p, action_type=act, payload=pay, required_roles=list(roles), channel_ids=list(ch))
            return self._tid
        if s.startswith("DELETE FROM dynamic_triggers WHERE id"):
            if "AND guild_id = $2" in s:
                r = self.trigs.get(a[0])
                if r is None or r["guild_id"] != a[1]:
                    return None
                self.trigs.pop(a[0])
                return r["guild_id"]
            r = self.trigs.pop(a[0], None); return r["guild_id"] if r else None
        raise AssertionError("unhandled fetchval: " + s)

async def _ctx_send(self, content=None, **kw):
    return await self.channel.send(content, **kw)
commands.Context.send = _ctx_send

# ----------------------------------------------------------------- harness
async def make_bot():
    bot = botmod.Bot()
    await bot._async_setup_hook()  # binds bot.loop like login() would
    bot.db = FakePool()
    bot._connection.user = NS(id=999, name="bot", display_name="bot", mention="<@999>")
    bot.get_user = lambda uid: NS(id=uid, bot=False, __str__=None) if False else type("U", (), {"id": uid, "bot": False, "__str__": lambda s: f"u{uid % 100}"})()
    type(bot).latency = property(lambda s: 0.0421)
    for ext in botmod.EXTENSIONS:
        await bot.load_extension(ext)
    return bot

async def say(bot, content, author, channel):
    msg = FakeMessage(content, author, channel)
    ctx = await bot.get_context(msg)
    o0, l0 = len(OUT), len(bot.db.logs)
    await bot.invoke(ctx)
    await asyncio.sleep(0.05)
    outs = [(c if c is not None else kw.get("embed")) for _, c, kw in OUT[o0:]]
    return outs, bot.db.logs[l0:]

def reset_command_cooldowns(bot):
    for cmd in bot.commands:
        buckets = getattr(cmd, "_buckets", None)
        cache = getattr(buckets, "_cache", None)
        if cache is not None:
            cache.clear()


async def chat(bot, content, author, channel):
    """Plain (non-command) message, goes through on_message listeners."""
    o0, l0 = len(OUT), len(bot.db.logs)
    bot.dispatch("message", FakeMessage(content, author, channel))
    await asyncio.sleep(0.08)
    return [(c if c is not None else kw.get("embed")) for _, c, kw in OUT[o0:]], bot.db.logs[l0:]


async def check_database_hosts():
    missing_host_error = (
        "DB_HOST is required when DB_TYPE=postgres "
        "(the name of your PostgreSQL container on DB_NETWORK)."
    )
    for host, label in ((None, "unset"), ("", "empty"), ("   ", "whitespace-only")):
        with (
            patch.dict(os.environ, DB_TYPE="postgres", clear=True),
            patch.object(dbmod.asyncpg, "create_pool", AsyncMock(side_effect=ConnectionRefusedError)) as create_pool,
            patch.object(asyncio, "sleep", AsyncMock()) as sleep,
        ):
            if host is not None:
                os.environ["DB_HOST"] = host
            error = None
            try:
                async with botmod.Bot() as startup_bot:
                    await startup_bot.setup_hook()
            except RuntimeError as exc:
                error = str(exc)
            check(
                f"postgres startup rejects {label} DB_HOST before connecting or sleeping",
                error == missing_host_error and create_pool.call_count == 0 and sleep.call_count == 0,
                (error, create_pool.call_count, sleep.call_count),
            )

    with (
        patch.dict(os.environ, DB_TYPE="postgres", DB_HOST="  postgres-server  ", clear=True),
        patch.object(dbmod.asyncpg, "create_pool", AsyncMock()) as create_pool,
    ):
        database = await dbmod.create_database()
        check(
            "postgres connects with the stripped DB_HOST",
            database.name == "postgres" and create_pool.await_count == 1
            and create_pool.call_args.kwargs["host"] == "postgres-server",
        )
        await database.close()

    with (
        patch.dict(os.environ, DB_TYPE="sqlite", SQLITE_PATH=":memory:", clear=True),
        patch.object(dbmod.os, "getenv", wraps=os.getenv) as getenv,
    ):
        database = await dbmod.create_database()
        try:
            check(
                "sqlite connects without reading DB_HOST",
                database.name == "sqlite" and await database.fetchval("SELECT 1") == 1
                and all(call.args[0] != "DB_HOST" for call in getenv.call_args_list),
            )
        finally:
            await database.close()

    pool = NS(close=MagicMock(), wait_closed=AsyncMock())
    with (
        patch.dict(os.environ, DB_TYPE="mysql", MYSQL_HOST="mysql-server", clear=True),
        patch.object(dbmod.aiomysql, "create_pool", AsyncMock(return_value=pool)) as create_pool,
        patch.object(dbmod.os, "getenv", wraps=os.getenv) as getenv,
    ):
        database = await dbmod.create_database()
        check(
            "mysql connects with MYSQL_HOST without reading DB_HOST",
            database.name == "mysql" and create_pool.await_count == 1
            and create_pool.call_args.kwargs["host"] == "mysql-server"
            and all(call.args[0] != "DB_HOST" for call in getenv.call_args_list),
        )
        await database.close()


def check_compose_config(root, pg_compose):
    docker = shutil.which("docker")
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    options = dict(cwd=root, capture_output=True, text=True, timeout=10)
    if not docker or subprocess.run(
        [docker, "compose", "version"], env=env, **options
    ).returncode != 0:
        print("SKIP compose config checks (docker compose not available)")
        check(
            "postgres overlay declares DB_HOST as required",
            "DB_HOST: ${DB_HOST:?set DB_HOST in .env}" in pg_compose,
            pg_compose,
        )
        return

    def config(overlay=None, **variables):
        # Isolate interpolation and skip the service's optional .env file.
        command = [docker, "compose", "--env-file", os.devnull, "-f", "docker-compose.yml"]
        if overlay:
            command += ["-f", f"docker-compose.{overlay}.yml"]
        return subprocess.run(
            command + ["config", "--no-env-resolution"], env={**env, **variables}, **options
        )

    postgres_env = {"DB_TYPE": "postgres", "DB_NETWORK": "kahya-test-network"}
    for label, host_env in (("unset", {}), ("empty", {"DB_HOST": ""})):
        result = config("postgres", **postgres_env, **host_env)
        check(
            f"postgres overlay rejects {label} DB_HOST",
            result.returncode != 0 and "set DB_HOST in .env" in result.stderr,
            (result.returncode, result.stderr),
        )

    result = config("postgres", **postgres_env, DB_HOST="my-postgres")
    check(
        "postgres overlay renders the configured DB_HOST",
        result.returncode == 0 and "my-postgres" in result.stdout,
        (result.returncode, result.stderr),
    )
    result = config()
    check("sqlite base config works without DB_HOST or DB_NETWORK", result.returncode == 0, result.stderr)
    result = config("mysql", DB_TYPE="mysql", DB_NETWORK="kahya-test-network")
    check("mysql overlay config works without DB_HOST", result.returncode == 0, result.stderr)


async def check_sequences(bot, owner, channel):
    from actions import ACTIONS, ActionError, describe_actions

    for slash in (False, True):
        help_text = describe_actions(slash=slash)
        check(f"sequence help fits one message (slash={slash})",
              "sequence" in help_text and r"\;" in help_text and len(help_text) <= 2000)

    user = FakeMember(9010)
    add = "!command add steps sequence --server "
    out, _ = await say(bot, add + r"reply a\;b ; embed Title | Body ; random X | Y ; reply {username} ; reply end", owner, channel)
    check("five-step command saved", out and "saved" in out[0], out)
    out, _ = await say(bot, "!steps", user, channel)
    check("sequence preserves order, escaped semicolon, pipes and actor",
          len(out) == 5 and out[0] == "a;b" and out[1].title == "Title" and out[1].description == "Body"
          and out[2] in ("X", "Y") and out[3:] == [user.display_name, "end"], out)
    out, _ = await say(bot, "!steps", user, channel)
    check("one prefix throttle for all steps", len(out) == 1 and "Slow down" in out[0], out)
    sequence = ACTIONS["sequence"]
    msg = FakeMessage("!steps", user, channel)
    ctx = await bot.get_context(msg)
    case = TestCase()
    limit = "reply a;reply ".ljust(2000, "z")
    payload = await sequence.parse(ctx, limit)
    await sequence.run(msg, payload)
    check("2000-character input can run after JSON encoding", len(OUT[-1][1]) == 1986)
    for args, reason in (
        ("reply a", "2"), (";".join(["reply x"] * 6), "5"), (limit + "z", "2000"),
        (";reply b", "Step 1"), ("reply a; ;reply b", "Step 2"), ("reply a;", "Step 2"),
        ("reply a;random one", "Step 2"), ("reply a;embed title|", "Step 2"),
        ("reply a;react invalid", "Step 2"),
        *((f"reply a;{name} x", "Step 2") for name in ("sequence", "embedbutton", "dmusers", "dmrole", "!steps")),
    ):
        with case.assertRaisesRegex(ActionError, reason):
            await sequence.parse(ctx, args)
    check("count, input length, empty steps and forbidden children rejected", not msg.add_reaction.called)

    before = len(OUT)
    for bad in ("{", '[true,[["reply","a"],["reply","b"]]]', '[2,[["reply","a"],["reply","b"]]]',
                *(json.dumps([1, [["reply", "first"], step]]) for step in (
                    [], [[], "x"], ["reply", None], ["dm", ""], ["role", "bad"], ["react", "bad"],
                    ["random", "only"], ["embed", "title|"], ["sequence", payload], ["dmrole", "1|x"],
                    ["reply", "x" * 2000],
                ))):
        with case.assertRaises(ActionError):
            await sequence.run(msg, bad)
    check("malformed stored sequences do nothing", len(OUT) == before)

    closed = discord.Forbidden(NS(status=403, reason="Forbidden"), "private details")
    user.send.side_effect = closed
    await say(bot, add + "reply first ; dm private text ; reply last", owner, channel)
    with case.assertLogs("bot.actions", level="WARNING") as logs:
        out, _ = await say(bot, "!steps", user, channel)
    check("closed DMs stop after first effect and log only step metadata",
          len(out) == 2 and out[0] == "first" and "Step 2 (dm)" in out[1] and "Step 1 completed" in out[1]
          and "private" not in str(out + logs.output) and "dm" in str(logs.output) and "2" in str(logs.output), out)
    user.send.side_effect = None
    await say(bot, add + "dm first ; dm second ; reply last", owner, channel)
    out, _ = await say(bot, "!steps", FakeMember(9011), channel)
    check("repeated DM hits original action cooldown", len(out) == 1 and "Step 2 (dm)" in out[0]
          and "Try again" in out[0], out)

    msg.add_reaction.side_effect = closed
    with case.assertRaisesRegex(ActionError, r"Step 1 \(react\)"):
        await sequence.run(msg, await sequence.parse(ctx, "react ✅ ; reply never"))
    await ACTIONS["react"].run(msg, "✅")
    check("failed sequence reaction stops; standalone reaction still ignores failure",
          msg.add_reaction.await_count == 2)

    trigger = "!trigger add exact seqhit sequence reply first ; react ✅"
    with patch.object(ACTIONS["react"], "allow_in_triggers", False):
        out, _ = await say(bot, trigger, owner, channel)
        check("trigger creation checks each child's current policy", out and "Step 2" in out[0]
              and not any(t["pattern"] == "seqhit" for t in bot.db.trigs.values()), out)
    await say(bot, trigger, owner, channel)
    trig = bot.get_cog("Triggers")
    msg = FakeMessage("seqhit", user, channel)
    before = len(OUT)
    with patch.object(ACTIONS["react"], "allow_in_triggers", False):
        await trig.on_message(msg)
    check("changed trigger policy blocks even the first step", len(OUT) == before and not msg.add_reaction.called)
    trig._last_fired.clear()
    await trig.on_message(msg)
    await trig.on_message(msg)
    check("message trigger runs reaction once per channel cooldown",
          [c for _, c, _ in OUT[before:]] == ["first"] and msg.add_reaction.await_count == 1)
    trig._last_fired.clear()
    with patch.object(channel, "send", side_effect=closed):
        await trig.on_message(msg)
        ctx = await bot.get_context(FakeMessage("!steps", FakeMember(9012), channel))
        await ctx.command.callback(ctx)
    check("lost send permission stops trigger and prefix without a second failure", msg.add_reaction.await_count == 1)


async def main():
    await check_database_hosts()
    bot = await make_bot()
    gA, gB = FakeGuild(G_A, "Alpha"), FakeGuild(G_B, "Beta")
    a1, a2, thread = FakeChannel(CH_A1, gA, category_id=CAT_A), FakeChannel(CH_A2, gA), FakeChannel(THREAD_A1, gA, parent_id=CH_A1, category_id=CAT_A)
    b1 = FakeChannel(CH_B1, gB)
    gA._channels = {CH_A1: a1, CH_A2: a2, THREAD_A1: thread}
    dm = FakeDM()
    owner, admin, user, modu, stranger = (FakeMember(i) for i in (OWNER, ADMIN, USER, MODU, STRANGER))
    modu.roles = [NS(id=R_MOD)]

    # -- loading
    names = {c.name for c in bot.commands}
    check("extensions load, built-ins registered", {"admin", "command", "trigger", "ping", "botinfo", "clear"} <= names, names)
    check("prefix comes from BOT_PREFIX", bot.command_prefix == "!")
    mentions = bot.allowed_mentions
    check(
        "bot disables mentions by default",
        mentions is not None and mentions.to_dict() == discord.AllowedMentions.none().to_dict(),
        mentions,
    )

    # -- built-ins
    out, logs = await say(bot, "!ping", user, a1)
    check("!ping replies with latency", out and "42 ms" in out[0], out)
    check("members intent enabled for dmrole", bot.intents.members is True, bot.intents)
    out, _ = await say(bot, "!help", user, a1)
    help_embed = out[0] if out else None
    check(
        "!help lists available commands",
        isinstance(help_embed, discord.Embed)
        and any("ping" in f.value for f in help_embed.fields),
        help_embed,
    )
    check("on_command logged INFO row", logs and logs[0] == ("INFO", "ping", USER), logs)

    # -- log retention task
    prev_retention = os.environ.get("LOG_RETENTION_DAYS")
    try:
        os.environ.pop("LOG_RETENTION_DAYS", None)
        check("default log retention is 30 days", botmod._log_retention_days() == 30)
        os.environ["LOG_RETENTION_DAYS"] = "0"
        check("LOG_RETENTION_DAYS=0 disables cleanup", botmod._log_retention_days() == 0)
        os.environ["LOG_RETENTION_DAYS"] = "7"
        check("LOG_RETENTION_DAYS is parsed", botmod._log_retention_days() == 7)
    finally:
        if prev_retention is None:
            os.environ.pop("LOG_RETENTION_DAYS", None)
        else:
            os.environ["LOG_RETENTION_DAYS"] = prev_retention

    bot.log_retention_days = 7
    bot.db.purged.clear()
    await bot._purge_logs_loop.coro(bot)
    check("purge loop calls db.purge_logs with configured days", bot.db.purged == [7], bot.db.purged)
    bot.log_retention_days = 0
    bot.db.purged.clear()
    await bot._purge_logs_loop.coro(bot)
    check("purge loop skips cleanup when retention is 0", bot.db.purged == [], bot.db.purged)
    bot.log_retention_days = 30
    bot.db.fail_purge = True
    try:
        await bot._purge_logs_loop.coro(bot)
        survived = True
    except Exception:
        survived = False
    bot.db.fail_purge = False
    check("purge loop logs database errors without crashing", survived)

    closer = botmod.Bot()
    await closer._async_setup_hook()
    closer.db = FakePool()
    closer._purge_logs_loop.start()
    await asyncio.sleep(0)
    was_running = closer._purge_logs_loop.is_running()
    await closer.close()
    check(
        "bot close stops the purge loop and closes the db",
        was_running and not closer._purge_logs_loop.is_running() and closer.db.closed,
        (was_running, closer._purge_logs_loop.is_running(), closer.db.closed),
    )

    out, _ = await say(bot, "!botinfo", user, a1)
    check("!botinfo sends an embed with uptime+memory", out and isinstance(out[0], discord.Embed) and {f.name for f in out[0].fields} >= {"Uptime", "Memory"}, out)

    # -- access control on management commands
    out, logs = await say(bot, "!command add x reply hi", stranger, a1)
    check("stranger: management command ignored silently", out == [], out)
    check("stranger: attempt logged as WARNING", any(l[0] == "WARNING" and l[1] == "command add" for l in logs), logs)
    print("     (log rows for that attempt:", [l[0] for l in logs], ")")
    out, _ = await say(bot, "!clear 5", stranger, a1)
    check("stranger: !clear ignored silently", out == [], out)
    out, _ = await say(bot, "!clear 5", stranger, dm)
    check("stranger: !clear in DM also silent", out == [], out)
    out, _ = await say(bot, "!command list", stranger, a1)
    check("stranger can use !command list", out and "No custom commands" in out[0], out)

    # -- admin management
    out, _ = await say(bot, f"!admin add <@{ADMIN}>", owner, a1)
    check("owner: !admin add works", out and "added as admin" in out[0] and ADMIN in bot.db.admins, out)
    out, _ = await say(bot, f"!admin add <@{ADMIN}>", owner, a1)
    check("owner: duplicate add reported", out and "already" in out[0], out)
    out, _ = await say(bot, f"!admin add <@{STRANGER}>", admin, a1)
    check("DB admin cannot add admins (owner only)", out and "Only the bot owner" in out[0] and STRANGER not in bot.db.admins, out)
    out, _ = await say(bot, f"!admin add <@{STRANGER}>", stranger, a1)
    check("stranger cannot add admins (silent)", out == [] and STRANGER not in bot.db.admins, out)
    out, _ = await say(bot, "!admin list", admin, a1)
    check("DB admin can list admins", out and str(ADMIN) in out[0], out)
    out, _ = await say(bot, "!admin list", stranger, a1)
    check("stranger cannot list admins", out == [], out)
    out, _ = await say(bot, "!clear 5", admin, dm)
    check("admin: !clear in DM -> server-only message", out and "only be used in a server" in out[0], out)
    a1.can_manage = False
    out, _ = await say(bot, "!clear 5", admin, a1)
    check("admin: !clear without bot perms -> message", out and "missing permissions" in out[0], out)
    a1.can_manage = True
    out, _ = await say(bot, "!clear 5", admin, a1)
    check("admin: !clear purges amount+1 and confirms", a1.purge.await_args.kwargs == {"limit": 6} and out and "Deleted 5" in out[0], (a1.purge.await_args, out))
    out, _ = await say(bot, "!clear 500", admin, a1)
    check("!clear rejects amount > 100", out and "Usage" in out[0] or out and "100" in out[0], out)

    # -- dynamic commands: basic actions
    out, _ = await say(bot, "!command add hello reply Hi {user} from {server}!", admin, a1)
    check("admin: !command add reply", out and "saved (reply)" in out[0] and "hello" in bot.db.cmds, out)
    check("admin command is pinned to the admin's server", bot.db.cmds["hello"]["guild_id"] == G_A)
    await say(bot, "!command add hello reply Hi {user} from {server}!", owner, a1)  # owner makes it global
    check("owner can make a command global", bot.db.cmds["hello"]["guild_id"] is None)
    out, _ = await say(bot, "!hello", stranger, a2)
    check("anyone can run dynamic cmd; placeholders rendered", out == [f"Hi <@{STRANGER}> from Alpha!"], out)
    check("allowed_mentions disabled on reply", OUT[-1][2].get("allowed_mentions") is not None and not OUT[-1][2]["allowed_mentions"].everyone)
    out, _ = await say(bot, "!command add ping reply nope", admin, a1)
    check("cannot shadow built-in", out and "conflicts" in out[0], out)
    out, _ = await say(bot, "!command add Bad!Name reply x", admin, a1)
    check("invalid name rejected", out and "Names must be" in out[0], out)
    out, _ = await say(bot, "!command add foo", admin, a1)
    check("missing args -> usage hint", out and out[0].startswith("Usage: `!command add"), out)
    out, _ = await say(bot, "!command add foo bogus text", admin, a1)
    check("unknown action rejected", out and "Unknown action" in out[0], out)
    out, _ = await say(bot, "!command add coin random Heads | Tails", admin, a1)
    out, _ = await say(bot, "!coin", user, a1)
    check("random action picks an option", out and out[0] in ("Heads", "Tails"), out)
    out, _ = await say(bot, "!command add rules embed Rules | No spam {username}", admin, a1)
    out, _ = await say(bot, "!rules", user, a1)
    check("embed action", out and isinstance(out[0], discord.Embed) and out[0].title == "Rules" and "user3" in out[0].description, out)
    out, _ = await say(bot, "!command add yes react ✅ 👍", admin, a1)
    check("react action validated+saved", out and "saved (react)" in out[0], out)
    msg_react = FakeMessage("!yes", user, a1); ctx = await bot.get_context(msg_react); await bot.invoke(ctx); await asyncio.sleep(0.02)
    check("react action reacts", [c.args[0] for c in msg_react.add_reaction.call_args_list] == ["✅", "👍"])
    out, _ = await say(bot, "!command add dmme dm secret for {username}", admin, a1)
    await say(bot, "!dmme", user, a1)
    check("dm action DMs the invoker", user.send.await_count == 1 and "user3" in user.send.call_args.args[0])
    out, _ = await say(bot, "!command actions", user, a1)
    check("!command actions lists everything", out and all(k in out[0] for k in ("reply", "embed", "dm", "react", "random", "role", "--server")), out)

    # -- per-user cooldowns
    await say(bot, "!command add spammy reply slow down test", admin, a1)
    out, _ = await say(bot, "!spammy", user, a1)
    out2, _ = await say(bot, "!spammy", user, a1)
    check("custom command cooldown blocks same user", out == ["slow down test"] and out2 and "Slow down" in out2[0], (out, out2))
    out3, _ = await say(bot, "!spammy", stranger, a1)
    check("custom command cooldown is per user", out3 == ["slow down test"], out3)

    import actions as actions_mod
    last_run = getattr(actions_mod, "_last_action_run", None)
    if last_run is not None:
        last_run.clear()
    dm_user = FakeMember(9001)
    dm_msg = FakeMessage("x", dm_user, a1)
    await actions_mod.ACTIONS["dm"].run(dm_msg, "hello")
    blocked = False
    try:
        await actions_mod.ACTIONS["dm"].run(dm_msg, "again")
    except actions_mod.ActionError as exc:
        blocked = "Try again" in str(exc)
    check("dm action has per-user cooldown", dm_user.send.await_count == 1 and blocked, (dm_user.send.await_count, blocked))

    # -- bulk DM actions
    check(
        "bulk DM actions have 120s cooldowns and 1s send delay",
        actions_mod.ACTION_COOLDOWNS.get("dmusers") == 120.0
        and actions_mod.ACTION_COOLDOWNS.get("dmrole") == 120.0
        and actions_mod.BULK_DM_DELAY == 1.0,
        (actions_mod.ACTION_COOLDOWNS, getattr(actions_mod, "BULK_DM_DELAY", None)),
    )
    actions_mod.BULK_DM_DELAY = 0
    dm_a, dm_b = FakeMember(8101), FakeMember(8102)
    dm_bot = FakeMember(8103, bot=True)
    dm_fail = FakeMember(8104)
    dm_fail.send = AsyncMock(side_effect=discord.HTTPException(NS(status=403, reason="Forbidden"), "closed DMs"))
    gA._members = {m.id: m for m in (dm_a, dm_b, dm_bot, dm_fail)}

    out, _ = await say(bot, f"!command add blast dmusers <@{dm_a.id}> {dm_b.id} | Hello {{username}} from {{server}}", admin, a1)
    check("dmusers action saved", out and "saved (dmusers)" in out[0], out)
    actions_mod._last_action_run.clear()
    out, _ = await say(bot, "!blast", user, a1)
    check(
        "dmusers sends to listed users with invoker placeholders",
        out == ["Delivered: 2, failed: 0"]
        and dm_a.send.await_count == 1
        and dm_b.send.await_count == 1
        and dm_a.send.call_args.args[0] == "Hello user3 from Alpha"
        and dm_b.send.call_args.args[0] == "Hello user3 from Alpha"
        and dm_a.send.call_args.kwargs.get("allowed_mentions") is not None
        and not dm_a.send.call_args.kwargs["allowed_mentions"].everyone,
        (out, dm_a.send.call_args_list, dm_b.send.call_args_list),
    )

    out, _ = await say(bot, f"!command add toomany dmusers {' '.join(str(800000000000000000 + i) for i in range(26))} | hi", admin, a1)
    check("dmusers rejects more than 25 users", out and "at most 25" in out[0] and "toomany" not in bot.db.cmds, out)
    out, _ = await say(bot, f"!command add botdm dmusers <@{dm_bot.id}> | hi", admin, a1)
    check("dmusers rejects bots at parse time", out and "bot" in out[0].lower() and "botdm" not in bot.db.cmds, out)

    actions_mod._last_action_run.clear()
    dm_a.send.reset_mock()
    dm_fail.send.reset_mock()
    before_self = user.send.await_count
    out, _ = await say(bot, f"!command add blast2 dmusers <@{USER}> <@{dm_a.id}> <@{dm_fail.id}> | again", admin, a1)
    actions_mod._last_action_run.clear()
    out, _ = await say(bot, "!blast2", user, a1)
    check(
        "dmusers skips self, counts closed DMs as failed",
        out == ["Delivered: 1, failed: 1"]
        and dm_a.send.await_count == 1
        and dm_fail.send.await_count == 1
        and user.send.await_count == before_self,
        (out, dm_a.send.await_count, dm_fail.send.await_count, user.send.await_count),
    )

    actions_mod._last_action_run.clear()
    dm_a.send.reset_mock()
    one_msg = FakeMessage("x", user, a1)
    await actions_mod.ACTIONS["dmusers"].run(one_msg, f"{dm_a.id}|one")
    blocked = False
    try:
        await actions_mod.ACTIONS["dmusers"].run(one_msg, f"{dm_a.id}|two")
    except actions_mod.ActionError as exc:
        blocked = "Try again" in str(exc)
    check("dmusers enforces per-user action cooldown", blocked and dm_a.send.await_count == 1, (blocked, dm_a.send.await_count))

    role_dm = FakeRole(10**15 + 8301, "Announce", members=[dm_a, dm_b, dm_bot, user, dm_fail])
    gA._roles[role_dm.id] = role_dm
    out, _ = await say(bot, f"!command add announce dmrole <@&{role_dm.id}> | Hi {{user}}", admin, a1)
    check("dmrole action saved", out and "saved (dmrole)" in out[0], out)
    actions_mod._last_action_run.clear()
    dm_a.send.reset_mock(); dm_b.send.reset_mock(); dm_bot.send.reset_mock(); dm_fail.send.reset_mock(); user.send.reset_mock()
    out, _ = await say(bot, "!announce", user, a1)
    check(
        "dmrole sends to role members, skips bots/self, counts failures",
        out == ["Delivered: 2, failed: 1"]
        and dm_a.send.await_count == 1
        and dm_b.send.await_count == 1
        and dm_bot.send.await_count == 0
        and user.send.await_count == 0
        and dm_a.send.call_args.args[0] == f"Hi <@{USER}>",
        (out, dm_a.send.await_count, dm_b.send.await_count, dm_bot.send.await_count, user.send.await_count),
    )

    skipped_members = [dm_bot, FakeMember(8299, bot=True), user]
    limit_members = [FakeMember(8100 + i) for i in range(50)]
    limit_role = FakeRole(10**15 + 8303, "LimitRole", members=limit_members + skipped_members)
    gA._roles[limit_role.id] = limit_role
    await say(bot, f"!command add limitdm dmrole {limit_role.id} | hi", admin, a1)
    actions_mod._last_action_run.clear()
    out, _ = await say(bot, "!limitdm", user, a1)
    check(
        "dmrole delivers to 50 recipients even when the role includes bots and the invoker",
        out == ["Delivered: 50, failed: 0"]
        and all(member.send.await_count == 1 for member in limit_members)
        and all(member.send.await_count == 0 for member in skipped_members),
        out,
    )

    big_members = [FakeMember(8200 + i) for i in range(51)]
    big_role = FakeRole(10**15 + 8302, "BigRole", members=big_members)
    gA._roles[big_role.id] = big_role
    await say(bot, f"!command add bigdm dmrole {big_role.id} | hi", admin, a1)
    actions_mod._last_action_run.clear()
    out, _ = await say(bot, "!bigdm", user, a1)
    check(
        "dmrole rejects roles over 50 recipients",
        out and "too many recipients (51)" in out[0]
        and all(member.send.await_count == 0 for member in big_members),
        out,
    )

    big_role.members.extend(skipped_members)
    reset_command_cooldowns(bot)
    out, _ = await say(bot, "!bigdm", user, a1)
    check(
        "dmrole rejects an oversized role again without starting the action cooldown",
        out == ["That role has too many recipients (51); the limit is 50."]
        and all(member.send.await_count == 0 for member in big_role.members),
        out,
    )

    no_targets_role = FakeRole(10**15 + 8304, "NoRecipients", members=skipped_members)
    gA._roles[no_targets_role.id] = no_targets_role
    await say(bot, f"!command add nodm dmrole {no_targets_role.id} | hi", admin, a1)
    actions_mod._last_action_run.clear()
    out, _ = await say(bot, "!nodm", user, a1)
    check(
        "dmrole reports when the role has no eligible recipients",
        out == ["No one to message in that role."]
        and all(member.send.await_count == 0 for member in skipped_members),
        out,
    )

    empty_role = FakeRole(10**15 + 8305, "EmptyRole", members=[])
    gA._roles[empty_role.id] = empty_role
    await say(bot, f"!command add emptydm dmrole {empty_role.id} | hi", admin, a1)
    actions_mod._last_action_run.clear()
    dm_counts = [member.send.await_count for member in role_dm.members]
    out, _ = await say(bot, "!emptydm", user, a1)
    check(
        "dmrole reports an empty role without sending DMs",
        out == ["No one to message in that role."]
        and [member.send.await_count for member in role_dm.members] == dm_counts,
        out,
    )

    reset_command_cooldowns(bot)
    dm_a.send.reset_mock()
    out, _ = await say(bot, "!announce", user, a1)
    check(
        "dmrole can send immediately after a run with an empty role",
        out == ["Delivered: 2, failed: 1"] and dm_a.send.await_count == 1,
        out,
    )

    reset_command_cooldowns(bot)
    out, _ = await say(bot, "!announce", user, a1)
    check(
        "dmrole enforces the action cooldown after sending",
        out and out[0].startswith("Try again in ") and dm_a.send.await_count == 1,
        out,
    )

    out, _ = await say(bot, f"!trigger add contains hi dmusers <@{dm_a.id}> | hi", admin, a1)
    check("dmusers rejected in trigger add", out and "trigger" in out[0].lower() and not any(t["action_type"] == "dmusers" for t in bot.db.trigs.values()), out)
    out, _ = await say(bot, f"!trigger add contains hi dmrole <@&{role_dm.id}> | hi", admin, a1)
    check("dmrole rejected in trigger add", out and "trigger" in out[0].lower() and not any(t["action_type"] == "dmrole" for t in bot.db.trigs.values()), out)
    actions_mod.BULK_DM_DELAY = 1.0

    # -- scoped commands
    out, _ = await say(bot, f"!command add vault reply --role <@&{R_MOD}> --channel <#{CH_A1}> top secret", admin, a1)
    row = bot.db.cmds.get("vault", {})
    check("scoped add stores guild+roles+channels", row.get("guild_id") == G_A and row.get("required_roles") == [R_MOD] and row.get("channel_ids") == [CH_A1] and row.get("reply_text") == "top secret", row)
    check("scoped add message mentions lock", out and "server-locked" in out[0] and "1 role" in out[0] and "1 channel" in out[0], out)
    out, _ = await say(bot, "!vault", modu, a1)
    check("vault: right guild+channel+role -> works", out == ["top secret"], out)
    reset_command_cooldowns(bot)
    out, _ = await say(bot, "!vault", modu, thread)
    check("vault: thread under allowed channel -> works", out == ["top secret"], out)
    out, _ = await say(bot, "!vault", user, a1)
    check("vault: missing role -> message", out and "allowed to use" in out[0], out)
    out, _ = await say(bot, "!vault", modu, a2)
    check("vault: wrong channel -> silent", out == [], out)
    out, _ = await say(bot, "!vault", modu, b1)
    check("vault: other server -> silent", out == [], out)
    out, _ = await say(bot, "!vault", modu, dm)
    check("vault: DM -> silent", out == [], out)

    out, _ = await say(bot, '!command add vipzone reply --role "Mod Team" --role <@&%d> vip stuff' % R_VIP, admin, a2)
    check("quoted role name resolves, 2 roles", bot.db.cmds["vipzone"]["required_roles"] == [R_MOD, R_VIP], bot.db.cmds.get("vipzone"))
    out, _ = await say(bot, "!command add curly reply --role “VIP Üye” curly ok", admin, a2)
    check("curly-quoted role name resolves", out and "saved" in out[0] and bot.db.cmds.get("curly", {}).get("required_roles") == [R_VIP], (out, bot.db.cmds.get("curly")))

    missing_perms = [
        p for p in (
            "manage_threads", "manage_nicknames", "manage_expressions", "manage_events",
            "view_audit_log", "mute_members", "deafen_members", "move_members",
        )
        if not getattr(actions_mod.DANGEROUS_PERMS, p)
    ]
    check("DANGEROUS_PERMS includes moderation permissions", not missing_perms, missing_perms)
    dangerous_role = FakeRole(777777777777777701, "ThreadMod", discord.Permissions(manage_threads=True))
    gA._roles[dangerous_role.id] = dangerous_role
    out, _ = await say(bot, f"!command add badrole2 role <@&{dangerous_role.id}>", admin, a1)
    check("role action rejects role with manage_threads", out and "moderation/admin" in out[0] and "badrole2" not in bot.db.cmds, (out, bot.db.cmds.get("badrole2")))
    out, _ = await say(bot, "!command add onlyhere reply --server 12345 digits stay in text", admin, a1)
    check("--server pins guild; numeric payload preserved", bot.db.cmds["onlyhere"]["guild_id"] == G_A and bot.db.cmds["onlyhere"]["reply_text"] == "12345 digits stay in text", bot.db.cmds.get("onlyhere"))
    out, _ = await say(bot, "!onlyhere", user, a2)
    check("--server cmd works anywhere in its server", out == ["12345 digits stay in text"], out)
    out, _ = await say(bot, "!onlyhere", user, b1)
    check("--server cmd silent in other server", out == [], out)
    out, _ = await say(bot, "!command add nofilter reply --role", admin, a1)
    check("dangling --role gives usage error", out and "Usage" in out[0], out)
    out, _ = await say(bot, "!command add badrole reply --role <@&777777777777777777> hi", admin, a1)
    check("unknown role rejected", out and "couldn't find the role" in out[0], out)
    out, _ = await say(bot, "!command add badchan reply --channel <#777777777777777777> hi", admin, a1)
    check("unknown channel rejected", out and "couldn't find the channel" in out[0], out)
    await say(bot, "!command add vault reply public now", owner, a1)
    check("re-add without flags clears restrictions", bot.db.cmds["vault"]["guild_id"] is None and not bot.db.cmds["vault"]["required_roles"])
    out, _ = await say(bot, "!vault", stranger, b1)
    check("cleared command is global again", out == ["public now"], out)
    await say(bot, f"!command add vault reply --role <@&{R_MOD}> --channel <#{CH_A1}> top secret", owner, a1)

    # -- command list visibility + filters
    out, _ = await say(bot, "!command list", admin, a1)
    check("admin list shows everything incl. scope", out and all(n in out[0] for n in ("!hello", "!vault", "!vipzone", "!onlyhere")) and f"server {G_A}" in out[0], out)
    out, _ = await say(bot, "!command list", user, b1)
    check("non-admin in other server: only global cmds", out and "!hello" in out[0] and "!vault" not in out[0] and "!onlyhere" not in out[0], out)
    out, _ = await say(bot, "!command list", user, dm)
    check("non-admin in DM: only global cmds", out and "!hello" in out[0] and "!vault" not in out[0], out)
    out, _ = await say(bot, f"!command list {R_VIP}", admin, a1)
    check("filter by role id", out and "!vipzone" in out[0] and "!vault" not in out[0] and "!hello" not in out[0], out)
    out, _ = await say(bot, f"!command list <#{CH_A1}>", admin, a1)
    check("filter by channel mention", out and "!vault" in out[0] and "!vipzone" not in out[0], out)
    out, _ = await say(bot, f"!command list {G_A}", admin, a1)
    check("filter by guild id", out and all(n in out[0] for n in ("!vault", "!onlyhere", "!vipzone")) and "!hello" not in out[0], out)
    out, _ = await say(bot, "!command list banana", admin, a1)
    check("bad filter -> helpful message", out and "ID" in out[0], out)
    out, _ = await say(bot, "!command list 123456789012345678", admin, a1)
    check("filter with no hits", out and "No custom commands" in out[0], out)

    # -- remove + ownership
    out, _ = await say(bot, "!command remove hello", admin, a1)
    check("admin cannot remove a global command", out and "Only the bot owner" in out[0] and "hello" in bot.db.cmds, out)
    out, _ = await say(bot, "!command remove hello", owner, a1)
    check("owner removes global command + unregisters", out and "removed" in out[0] and bot.get_command("hello") is None, out)
    out, _ = await say(bot, "!hello", user, a1)
    check("removed command no longer exists", out == [], out)
    out, _ = await say(bot, "!command remove hello", admin, a1)
    check("remove unknown reports", out and "No custom command" in out[0], out)

    out, _ = await say(bot, "!command add localrules reply --server only here", admin, a1)
    check("A admin adds server command", out and "saved" in out[0] and bot.db.cmds["localrules"]["guild_id"] == G_A, out)
    out, _ = await say(bot, "!command add localrules reply hijacked", admin, b1)
    check("B admin cannot overwrite A command", out and "already used by another server" in out[0] and bot.db.cmds["localrules"]["reply_text"] == "only here" and bot.db.cmds["localrules"]["guild_id"] == G_A, out)
    out, _ = await say(bot, "!command remove localrules", admin, b1)
    check("B admin cannot remove A command", out and "Only the bot owner" in out[0] and "localrules" in bot.db.cmds, out)
    out, _ = await say(bot, "!command add localrules reply --server changed by A", admin, a1)
    check("A admin can overwrite own server command", out and "saved" in out[0] and bot.db.cmds["localrules"]["reply_text"] == "changed by A", out)
    out, _ = await say(bot, "!command remove localrules", admin, a1)
    check("A admin can remove own server command", out and "removed" in out[0] and "localrules" not in bot.db.cmds and bot.get_command("localrules") is None, out)

    # Admin commands added without flags are pinned to the admin's own server, so the
    # admin can still edit/remove them (regression: they used to become global and locked).
    out, _ = await say(bot, "!command add plaina reply first", admin, a1)
    check("admin plain add is pinned to own server", out and "saved" in out[0] and bot.db.cmds["plaina"]["guild_id"] == G_A, out)
    out, _ = await say(bot, "!command add plaina reply second", admin, a1)
    check("admin can edit own plain command", out and "saved" in out[0] and bot.db.cmds["plaina"]["reply_text"] == "second", out)
    out, _ = await say(bot, "!command add plaina reply hijack", admin, b1)
    check("B admin cannot overwrite A's plain command", out and "already used by another server" in out[0] and bot.db.cmds["plaina"]["reply_text"] == "second", out)
    out, _ = await say(bot, "!plaina", stranger, b1)
    check("plain admin command does not run in other servers", out == [], out)
    out, _ = await say(bot, "!command remove plaina", admin, a1)
    check("admin can remove own plain command", out and "removed" in out[0] and "plaina" not in bot.db.cmds, out)

    out, _ = await say(bot, "!command add ownerover reply --server mine", admin, a1)
    out, _ = await say(bot, "!command add ownerover reply owner override", owner, b1)
    check("owner can overwrite another server's command", out and "saved" in out[0] and bot.db.cmds["ownerover"]["reply_text"] == "owner override" and bot.db.cmds["ownerover"]["guild_id"] is None, out)
    await say(bot, "!command remove ownerover", owner, b1)

    out, _ = await say(bot, "!command add globalcmd reply global", owner, a1)
    out, _ = await say(bot, "!command add globalcmd reply taken", admin, a1)
    check("admin cannot overwrite a global command", out and "already used by another server" in out[0] and bot.db.cmds["globalcmd"]["reply_text"] == "global", out)
    out, _ = await say(bot, "!command remove globalcmd", admin, a1)
    check("admin cannot remove a global command", out and "Only the bot owner" in out[0] and "globalcmd" in bot.db.cmds, out)
    out, _ = await say(bot, "!command remove globalcmd", owner, a1)
    check("owner can remove a global command", out and "removed" in out[0] and "globalcmd" not in bot.db.cmds, out)

    # -- triggers
    out, _ = await say(bot, '!trigger add word "good morning" reply Morning {user}!', admin, a1)
    check("trigger add (quoted pattern)", out and "#1" in out[0], out)
    out, _ = await chat(bot, "well Good Morning everyone", user, a1)
    check("word trigger fires, case-insensitive", out == [f"Morning <@{USER}>!"], out)
    out, lg = await chat(bot, "good morning again", user, a1)
    check("cooldown suppresses repeat in same channel", out == [], out)
    out, lg = await chat(bot, "goodmorning", user, a2)
    check("word trigger needs whole words", out == [], out)
    out, lg = await chat(bot, "good morning", user, a2)
    check("fires in another channel (own cooldown) + logs trigger:1", out and any(l[1] == "trigger:1" for l in lg), (out, lg))
    out, _ = await chat(bot, "good morning", user, b1)
    check("trigger does not fire in other server", out == [], out)
    out, _ = await chat(bot, "!ping good morning", user, a1)
    check("real commands don't also fire triggers", len(out) == 1 and "Pong" in out[0], out)
    bot.get_cog("Triggers")._last_fired.clear()

    out, _ = await say(bot, f"!trigger add contains secret react --role <@&{R_MOD}> --channel <#{CH_A1}> 🔒", admin, a1)
    check("scoped trigger saved", out and "#2" in out[0] and "server-locked" in out[0], out)
    msgs = {}
    for label, who, chan in (("ok", modu, a1), ("norole", user, a1), ("wrongchan", modu, a2), ("thread", modu, thread)):
        m = FakeMessage("the secret word", who, chan); bot.dispatch("message", m); await asyncio.sleep(0.05); msgs[label] = m.add_reaction.await_count
    check("scoped trigger: role+channel enforced (thread ok)", msgs == {"ok": 1, "norole": 0, "wrongchan": 0, "thread": 1}, msgs)

    out, _ = await say(bot, '!trigger add regex "^(hi|hey)$" random Hello | Howdy', admin, b1)
    out, _ = await say(bot, '!trigger add regex "([" reply x', admin, a1)
    check("invalid regex rejected", out and "Invalid regex" in out[0], out)
    out, _ = await say(bot, '!trigger add regex "(a|aa)+$" reply x', admin, a1)
    check("catastrophic regex rejected on add", out and "too slow" in out[0], out)

    from cogs.triggers import Trigger, _compile

    class _TimeoutRegex:
        def search(self, text, timeout=None):
            if timeout is None:
                return True
            raise TimeoutError

    timed = Trigger(90, G_A, "regex", "x", "reply", "x", _TimeoutRegex())
    check("regex timeout is caught as no match", timed.matches("anything") is False)

    slow = Trigger(91, G_A, "regex", "(a+)+$", "reply", "x", _compile("regex", "(a+)+$"))
    started = time.monotonic()
    result = slow.matches("a" * 24 + "!")
    elapsed = time.monotonic() - started
    check("catastrophic regex finishes quickly", result is False and elapsed < 0.5, (result, elapsed))

    started = time.monotonic()
    result = slow.matches("a" * 30 + "!")
    elapsed = time.monotonic() - started
    check("catastrophic regex with 30 chars is under 1s", result is False and elapsed < 1.0, (result, elapsed))

    out, _ = await say(bot, "!trigger add bogus hi reply x", admin, a1)
    check("invalid match type rejected", out and "Match type" in out[0], out)
    out, _ = await say(bot, "!trigger add word hi reply x", stranger, a1)
    check("stranger cannot add triggers", out == [], out)

    out, _ = await say(bot, "!trigger list", admin, a1)
    check("admin trigger list shows all servers", out and "#1" in out[0] and "#2" in out[0] and "#3" in out[0], out)
    out, _ = await say(bot, "!trigger list", user, a1)
    check("non-admin sees only this server's triggers", out and "#1" in out[0] and "#3" not in out[0], out)
    out, _ = await say(bot, "!trigger list", user, dm)
    check("non-admin in DM sees none", out and "No triggers" in out[0], out)
    out, _ = await say(bot, f"!trigger list {R_MOD}", admin, a1)
    check("trigger list filter by role", out and "#2" in out[0] and "#1" not in out[0], out)
    out, _ = await say(bot, f"!trigger list {G_B}", admin, a1)
    check("trigger list filter by guild", out and "#3" in out[0] and "#1" not in out[0], out)
    out, _ = await say(bot, f"!trigger list {CH_A1}", admin, a1)
    check("trigger list filter by channel", out and "#2" in out[0] and "#3" not in out[0], out)
    out, _ = await say(bot, "!trigger add contains temp reply tmp", admin, a1)
    temp_id = max(bot.db.trigs)
    out, _ = await say(bot, f"!trigger remove {temp_id}", admin, a1)
    check("admin removes trigger of own server", out and "removed" in out[0] and temp_id not in bot.db.trigs, out)
    out, _ = await say(bot, "!trigger remove 3", admin, a1)
    check("admin cannot remove trigger of another server", out and "Only the bot owner" in out[0] and 3 in bot.db.trigs, out)
    out, _ = await say(bot, "!trigger remove 3", owner, a1)
    check("owner removes trigger of another server", out and "removed" in out[0] and 3 not in bot.db.trigs, out)
    out, _ = await say(bot, "!trigger remove 99", admin, a1)
    check("remove unknown trigger", out and "No trigger" in out[0], out)
    out, _ = await say(bot, "!trigger", user, a1)
    check("!trigger usage text uses prefix", out and "`!trigger add" in out[0], out)

    # -- persistence across restart
    bot2 = await make_bot(); bot2.db = bot.db
    for ext in list(bot2.extensions): await bot2.reload_extension(ext)
    check("restart: dynamic commands re-registered", bot2.get_command("vault") is not None and bot2.get_command("coin") is not None)
    out, _ = await say(bot2, "!vault", modu, a2)
    check("restart: scope restored (wrong channel silent)", out == [], out)
    out, _ = await say(bot2, "!vault", modu, a1)
    check("restart: scope restored (allowed)", out == ["top secret"], out)
    bot2.get_cog("Triggers")._last_fired.clear()
    m = FakeMessage("the secret word", modu, a1); bot2.dispatch("message", m); await asyncio.sleep(0.05)
    check("restart: triggers reloaded with scope", m.add_reaction.await_count == 1)
    m = FakeMessage("the secret word", user, a1); bot2.dispatch("message", m); await asyncio.sleep(0.05)
    check("restart: trigger role lock still enforced", m.add_reaction.await_count == 0)
    check("restart: admins reloaded", ADMIN in bot2.get_cog("Admin")._admin_ids)

    await check_sequences(bot, owner, a1)

    # -- DB admin lifecycle
    out, _ = await say(bot, f"!admin remove <@{ADMIN}>", owner, a1)
    check("owner removes admin", out and "removed" in out[0] and ADMIN not in bot.db.admins, out)
    out, _ = await say(bot, "!command add late reply x", admin, a1)
    check("removed admin loses access immediately", out == [], out)

    root = pathlib.Path(__file__).resolve().parent.parent
    base_compose = (root / "docker-compose.yml").read_text()
    pg_compose = (root / "docker-compose.postgres.yml").read_text()
    my_compose = (root / "docker-compose.mysql.yml").read_text()
    check(
        "base compose mounts kahya-data and needs no DB_NETWORK",
        "kahya-data:/data" in base_compose and "DB_NETWORK" not in base_compose,
        base_compose,
    )
    check(
        "postgres and mysql overlays join dbnet",
        all("dbnet" in c and "DB_NETWORK" in c for c in (pg_compose, my_compose)),
        (pg_compose, my_compose),
    )
    check_compose_config(root, pg_compose)

    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
        sys.exit(1)

asyncio.run(main())

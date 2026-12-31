"""End-to-end test: real bot cogs + real SQLite database file.

Run from the project folder:
    python tests/test_sqlite_e2e.py

Discord objects are fakes (no network), but every database query goes through
db.SQLiteDatabase and schema_sqlite.sql, so SQL and persistence are exercised.
"""
import asyncio
import os
import pathlib
import sys
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

OUT = []
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   <-- {detail}"))


OWNER, ADMIN, USER, MODU = (
    100000000000000001,
    100000000000000002,
    100000000000000003,
    100000000000000004,
)
G_A, G_B = 200000000000000001, 200000000000000002
CH_A1, CH_A2, THREAD_A1, CH_B1 = (
    300000000000000001,
    300000000000000002,
    300000000000000003,
    300000000000000004,
)
R_MOD, R_VIP = 400000000000000001, 400000000000000002

os.environ.update(
    DB_TYPE="sqlite", BOT_PREFIX="!", OWNER_IDS=str(OWNER), POSTGRES_PASSWORD="x"
)

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402
import bot as botmod  # noqa: E402
from db import add_schedule, claim_schedule, create_database  # noqa: E402


class FakeChannel(discord.abc.GuildChannel):
    def __init__(self, id, guild, parent_id=None, category_id=None):
        self.id, self.guild, self.parent_id, self.category_id = (
            id,
            guild,
            parent_id,
            category_id,
        )
        self.can_manage = True
        self.purge = AsyncMock(return_value=list(range(6)))

    def permissions_for(self, member):
        return NS(manage_messages=self.can_manage, read_message_history=True)

    async def send(self, content=None, **kw):
        OUT.append((self.id, content, kw))
        return NS()


class FakeGuild:
    def __init__(self, id, name):
        self.id, self.name = id, name
        self.me = NS(id=999, display_name="bot", top_role=NS())
        self._roles = (
            {R_MOD: NS(id=R_MOD, name="Mod Team"), R_VIP: NS(id=R_VIP, name="VIP")}
            if id == G_A
            else {}
        )
        self._channels = {}

    def get_role(self, i):
        return self._roles.get(i)

    def get_channel(self, i):
        return self._channels.get(i)

    get_channel_or_thread = get_channel


class FakeMember:
    def __init__(self, id, roles=()):
        self.id, self.bot, self.display_name = id, False, f"user{id}"
        self.roles = [NS(id=r) for r in roles]
        self.mention = f"<@{id}>"
        self.send = AsyncMock()

    def __str__(self):
        return self.display_name


class FakeMessage:
    _n = 0

    def __init__(self, content, author, channel):
        FakeMessage._n += 1
        self.id = FakeMessage._n
        self.content, self.author, self.channel = content, author, channel
        self.guild = channel.guild
        self._state = MagicMock()
        self.mentions = []
        self.attachments = []
        self.add_reaction = AsyncMock()
        self.remove_reaction = AsyncMock()
        self.edited_at = None
        self.created_at = datetime.now(timezone.utc)


async def _ctx_send(self, content=None, **kw):
    return await self.channel.send(content, **kw)


commands.Context.send = _ctx_send


async def make_bot(path):
    os.environ["DB_TYPE"] = "sqlite"
    os.environ["SQLITE_PATH"] = str(path)
    bot = botmod.Bot()
    await bot._async_setup_hook()
    bot.db = await create_database()
    await bot.db.apply_schema()
    bot._connection.user = NS(id=999, name="bot", display_name="bot", mention="<@999>")
    bot.get_user = lambda uid: NS(id=uid, bot=False)
    type(bot).latency = property(lambda self: 0.0421)
    for ext in botmod.EXTENSIONS:
        await bot.load_extension(ext)
    return bot


def reset_cooldowns(bot):
    for cmd in bot.commands:
        buckets = getattr(cmd, "_buckets", None)
        cache = getattr(buckets, "_cache", None)
        if cache is not None:
            cache.clear()


async def say(bot, content, author, channel):
    message = FakeMessage(content, author, channel)
    ctx = await bot.get_context(message)
    start = len(OUT)
    await bot.invoke(ctx)
    await asyncio.sleep(0.05)
    return [c if c is not None else kw.get("embed") for _, c, kw in OUT[start:]]


async def chat(bot, content, author, channel):
    start = len(OUT)
    bot.dispatch("message", FakeMessage(content, author, channel))
    await asyncio.sleep(0.08)
    return [c if c is not None else kw.get("embed") for _, c, kw in OUT[start:]]


async def check_trigger_limit(bot):
    from cogs.triggers import Triggers

    async def seed(guild_id, count):
        for i in range(count):
            await bot.db.execute(
                "INSERT INTO dynamic_triggers (guild_id, match_type, pattern, action_type, payload) "
                "VALUES ($1, 'exact', $2, 'reply', 'ok')", guild_id, str(i),
            )

    await seed(10, 49)
    cog = Triggers(bot)
    await cog.cog_load()
    ctx = NS(guild=NS(id=10), author=NS(id=ADMIN), interaction=None, send=AsyncMock())
    await asyncio.gather(*(
        cog.add.callback(cog, ctx, "word", f"race{i}", "reply", args="ok")
        for i in range(5)
    ))
    replies = [call.args[0] for call in ctx.send.await_args_list]
    check("only one concurrent trigger add gets the last slot",
          sum("added" in r for r in replies) == 1
          and replies.count("This server already has 50 triggers.") == 4, replies)
    counts = "SELECT COUNT(*) FROM dynamic_triggers WHERE guild_id = $1"
    check("concurrent trigger adds stop at 50 in both cache and SQLite",
          len(cog._cache[10]) == await bot.db.fetchval(counts, 10) == 50)

    await seed(20, 52)
    await seed(30, 51)
    reloaded = Triggers(bot)
    with TestCase().assertLogs("bot.triggers", level="INFO") as logs:
        await reloaded.cog_load()
    warnings = [record.getMessage() for record in logs.records if record.levelname == "WARNING"]
    check("load warns once per over-limit guild and never at 50",
          len(warnings) == 2 and any("20" in w and "52" in w for w in warnings)
          and any("30" in w and "51" in w for w in warnings), warnings)
    for guild_id, count in ((20, 52), (30, 51)):
        check(f"load retains all {count} triggers for guild {guild_id}",
              len(reloaded._cache[guild_id]) == await bot.db.fetchval(counts, guild_id) == count)


async def main():
    with tempfile.TemporaryDirectory() as td:
        path = pathlib.Path(td) / "bot.db"
        bot = await make_bot(path)

        gA, gB = FakeGuild(G_A, "Alpha"), FakeGuild(G_B, "Beta")
        a1 = FakeChannel(CH_A1, gA)
        a2 = FakeChannel(CH_A2, gA)
        thread = FakeChannel(THREAD_A1, gA, parent_id=CH_A1)
        b1 = FakeChannel(CH_B1, gB)
        gA._channels = {CH_A1: a1, CH_A2: a2, THREAD_A1: thread}
        gB._channels = {CH_B1: b1}
        owner = FakeMember(OWNER)
        admin = FakeMember(ADMIN)
        user = FakeMember(USER)
        mod = FakeMember(MODU, roles=(R_MOD,))

        # -- startup and admin
        names = {c.name for c in bot.commands}
        check(
            "extensions load, built-ins registered",
            {"admin", "command", "trigger", "ping", "botinfo", "clear"} <= names,
            names,
        )
        out = await say(bot, f"!admin add <@{ADMIN}>", owner, a1)
        check("owner adds admin", out and "added as admin" in out[0], out)
        rows = await bot.db.fetch("SELECT user_id FROM bot_admins")
        check("admin stored in sqlite", rows == [{"user_id": ADMIN}], rows)

        # -- dynamic commands
        out = await say(bot, "!command add hello reply Hi {user} from {server}!", admin, a1)
        check("admin adds dynamic command", out and "saved (reply)" in out[0], out)
        row = await bot.db.fetchrow(
            "SELECT action_type, reply_text, required_roles, guild_id, channel_ids "
            "FROM dynamic_commands WHERE name = $1",
            "hello",
        )
        check(
            "dynamic command stored in sqlite",
            row
            == {
                "action_type": "reply",
                "reply_text": "Hi {user} from {server}!",
                "required_roles": [],
                "guild_id": G_A,  # non-owner admins can only create server-pinned commands
                "channel_ids": [],
            },
            row,
        )
        out = await say(bot, "!hello", user, a2)
        check("dynamic command runs from sqlite", out == [f"Hi <@{USER}> from Alpha!"], out)

        out = await say(bot, "!command add ping reply nope", admin, a1)
        check("built-in shadow rejected", out and "conflicts" in out[0], out)

        # -- scoped command
        out = await say(
            bot,
            f"!command add vault reply --role <@&{R_MOD}> --channel <#{CH_A1}> top secret",
            admin,
            a1,
        )
        row = await bot.db.fetchrow(
            "SELECT required_roles, guild_id, channel_ids FROM dynamic_commands WHERE name = $1",
            "vault",
        )
        check(
            "scoped command stores guild/roles/channels",
            row == {"required_roles": [R_MOD], "guild_id": G_A, "channel_ids": [CH_A1]},
            row,
        )
        out = await say(bot, "!vault", mod, a1)
        check("scoped command works in scope", out == ["top secret"], out)
        reset_cooldowns(bot)
        out = await say(bot, "!vault", mod, thread)
        check("scoped command works in thread", out == ["top secret"], out)
        out = await say(bot, "!vault", mod, a2)
        check("scoped command silent in other channel", out == [], out)
        out = await say(bot, "!vault", mod, b1)
        check("scoped command silent in other server", out == [], out)
        out = await say(bot, "!vault", user, a1)
        check("scoped command tells user about missing role", out and "role" in out[0], out)

        # -- per-server command ownership
        out = await say(bot, "!command add local reply --server only here", admin, a1)
        check("local command added", out and "saved" in out[0], out)
        out = await say(bot, "!command add local reply hijacked", admin, b1)
        check("other server admin cannot overwrite", out and "already used" in out[0], out)
        out = await say(bot, "!command remove local", admin, b1)
        check("other server admin cannot remove", out and "Only the bot owner" in out[0], out)
        row = await bot.db.fetchrow(
            "SELECT reply_text, guild_id FROM dynamic_commands WHERE name = $1", "local"
        )
        check(
            "ownership block leaves row intact",
            row == {"reply_text": "only here", "guild_id": G_A},
            row,
        )
        out = await say(bot, "!command add local reply --server owner override", owner, b1)
        check("owner can overwrite server command", out and "saved" in out[0], out)
        out = await say(bot, "!command remove local", admin, b1)
        check("new owning server admin can remove", out and "removed" in out[0], out)

        # unauthorized attempt stays silent and is logged
        out = await say(bot, "!command add nope reply x", user, a1)
        check("stranger management attempt is silent", out == [], out)
        log = await bot.db.fetchrow(
            "SELECT level, command, user_id FROM bot_logs ORDER BY id DESC LIMIT 1"
        )
        check(
            "unauthorized attempt logged as WARNING",
            log == {"level": "WARNING", "command": "command add", "user_id": USER},
            log,
        )

        # -- triggers
        out = await say(bot, '!trigger add word "good morning" reply Morning {user}!', admin, a1)
        check("trigger add works against sqlite", out and "#1" in out[0], out)
        trig = await bot.db.fetchrow(
            "SELECT match_type, pattern, action_type, payload, required_roles, channel_ids "
            "FROM dynamic_triggers WHERE id = $1",
            1,
        )
        check(
            "trigger stored in sqlite",
            trig
            == {
                "match_type": "word",
                "pattern": "good morning",
                "action_type": "reply",
                "payload": "Morning {user}!",
                "required_roles": [],
                "channel_ids": [],
            },
            trig,
        )
        out = await chat(bot, "well Good Morning everyone", user, a1)
        check("word trigger fires", out == [f"Morning <@{USER}>!"], out)
        out = await chat(bot, "good morning again", user, a1)
        check("trigger cooldown suppresses repeat", out == [], out)
        out = await chat(bot, "good morning", user, a2)
        check("trigger fires in another channel", out == [f"Morning <@{USER}>!"], out)
        out = await chat(bot, "good morning", user, b1)
        check("trigger does not fire in other server", out == [], out)
        out = await chat(bot, "!ping good morning", user, a1)
        check("real commands don't fire triggers", len(out) == 1 and "Pong" in out[0], out)

        bot.get_cog("Triggers")._last_fired.clear()
        out = await say(
            bot,
            f"!trigger add contains secret react --role <@&{R_MOD}> --channel <#{CH_A1}> 🔒",
            admin,
            a1,
        )
        check("scoped trigger saved", out and "#2" in out[0] and "server-locked" in out[0], out)
        mod_msg = FakeMessage("the secret word", mod, a1)
        user_msg = FakeMessage("the secret word", user, a1)
        bot.dispatch("message", mod_msg)
        bot.dispatch("message", user_msg)
        await asyncio.sleep(0.1)
        check(
            "scoped trigger enforces role from sqlite",
            mod_msg.add_reaction.await_count == 1 and user_msg.add_reaction.await_count == 0,
            (mod_msg.add_reaction.await_count, user_msg.add_reaction.await_count),
        )

        # -- trigger removal ownership
        out = await say(bot, "!trigger add contains scratch reply scratch", admin, a1)
        scratch_id = int(out[0].split("#")[1].split("`")[0])
        out = await say(bot, f"!trigger remove {scratch_id}", admin, a1)
        check("admin removes own-server trigger", out and "removed" in out[0], out)
        out = await say(bot, "!trigger add contains other reply other", admin, b1)
        other_id = int(out[0].split("#")[1].split("`")[0])
        out = await say(bot, f"!trigger remove {other_id}", admin, a1)
        check("admin cannot remove other-server trigger", out and "Only the bot owner" in out[0], out)
        row = await bot.db.fetchrow("SELECT guild_id FROM dynamic_triggers WHERE id = $1", other_id)
        check("other-server trigger still exists", row == {"guild_id": G_B}, row)
        out = await say(bot, f"!trigger remove {other_id}", owner, a1)
        check("owner removes other-server trigger", out and "removed" in out[0], out)

        # -- clear
        out = await say(bot, "!clear 5", admin, a1)
        check(
            "clear works and purges amount+1",
            a1.purge.await_args.kwargs == {"limit": 6} and out and "Deleted 5" in out[0],
            (a1.purge.await_args, out),
        )

        # -- persistence across restart
        sid = await add_schedule(bot.db, G_A, CH_A1, ADMIN, "reply", "Hello {server}",
                                 "every", None, 0, 900, 900)
        schedule = "SELECT * FROM schedules WHERE id = $1 AND guild_id = $2"
        before = await bot.db.fetchrow(schedule, sid, G_A)
        # Insert directly to simulate regexes stored before add-time validation.
        trigger_ids = {}
        for name, match_type, pattern in (
            ("slow", "regex", "(a|aa)+$"),
            ("invalid", "regex", "["),
            ("valid", "regex", r"^ready \d+$"),
            ("exact", "exact", "["),
            ("starts", "starts", "("),
        ):
            trigger_ids[name] = await bot.db.fetchval(
                "INSERT INTO dynamic_triggers (guild_id, match_type, pattern, action_type, payload) "
                "VALUES ($1, $2, $3, 'reply', $4) RETURNING id",
                G_A, match_type, pattern, name,
            )
        await bot.close()
        with TestCase().assertLogs("bot.triggers", level="WARNING") as startup_logs:
            bot2 = await make_bot(path)
        await bot2.db.apply_schema()
        check("restart: schedule persists unchanged", await bot2.db.fetchrow(schedule, sid, G_A) == before)
        target = MagicMock(spec=discord.TextChannel, id=CH_A1, guild=gA)
        target.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
        target.send = AsyncMock()
        with patch.object(type(bot2), "guilds", [gA]), patch.object(gA, "get_channel", return_value=target), \
             patch("cogs.schedules.time", return_value=3642):
            await bot2.get_cog("Schedules").tick()
            await bot2.get_cog("Schedules").tick()
        saved = await bot2.db.fetchrow(schedule, sid, G_A)
        check("restart: one latest catch-up with no cadence drift",
              target.send.await_count == 1 and target.send.await_args.args == ("Hello Alpha",)
              and (saved["last_claimed"], saved["next_due"], saved["missed_count"]) == (3600, 4500, 3))
        check("restart: stale snapshot cannot reclaim", await claim_schedule(bot2.db, before, 3642) is None)
        slow_id, invalid_id = trigger_ids["slow"], trigger_ids["invalid"]
        for trigger_id, reason in ((slow_id, "regex too slow"), (invalid_id, "invalid regex")):
            check(
                f"restart: warns with trigger ID for {reason}",
                f"WARNING:bot.triggers:Skipped trigger {trigger_id} ({reason})" in startup_logs.output,
                startup_logs.output,
            )
        out = await say(bot2, "!trigger list", owner, a1)
        listing = out[0] if out else ""
        check("restart: slow trigger omitted from list", f"`#{slow_id}`" not in listing, listing)
        check("restart: invalid trigger omitted from list", f"`#{invalid_id}`" not in listing, listing)
        active_ids = (1, 2, trigger_ids["valid"], trigger_ids["exact"], trigger_ids["starts"])
        check(
            "restart: list includes valid triggers of every match type",
            all(f"`#{trigger_id}`" in listing for trigger_id in active_ids),
            listing,
        )
        rows = await bot2.db.fetch(
            "SELECT id FROM dynamic_triggers WHERE id IN ($1, $2) ORDER BY id",
            slow_id, invalid_id,
        )
        check(
            "restart: skipped triggers remain in SQLite",
            rows == [{"id": slow_id}, {"id": invalid_id}],
            rows,
        )
        out = await chat(bot2, "READY 123", user, a1)
        check("restart: valid regex trigger still fires", out == ["valid"], out)
        check(
            "restart: dynamic commands reloaded from sqlite",
            bot2.get_command("hello") is not None and bot2.get_command("vault") is not None,
        )
        out = await say(bot2, "!vault", mod, a1)
        check("restart: scoped command works", out == ["top secret"], out)
        out = await say(bot2, "!vault", mod, a2)
        check("restart: scope still enforced", out == [], out)
        check(
            "restart: admins reloaded",
            ADMIN in bot2.get_cog("Admin")._admin_ids,
        )
        bot2.get_cog("Triggers")._last_fired.clear()
        m = FakeMessage("the secret word", mod, a1)
        bot2.dispatch("message", m)
        await asyncio.sleep(0.08)
        check("restart: trigger reloaded with scope", m.add_reaction.await_count == 1)
        m2 = FakeMessage("the secret word", user, a1)
        bot2.dispatch("message", m2)
        await asyncio.sleep(0.08)
        check("restart: trigger role lock still enforced", m2.add_reaction.await_count == 0)

        rows = await bot2.db.fetch("SELECT name FROM dynamic_commands ORDER BY name")
        check(
            "restart: rows persisted",
            rows == [{"name": "hello"}, {"name": "vault"}],
            rows,
        )
        await bot2.close()

        limit_bot = await make_bot(pathlib.Path(td) / "limits.db")
        try:
            await check_trigger_limit(limit_bot)
        finally:
            await limit_bot.close()

    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

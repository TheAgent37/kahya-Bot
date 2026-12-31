"""Offline tests for giverole, embedbutton, and persistent button interactions.

Run from the project folder:
    python tests/test_buttons.py

Uses a real SQLite database file and fake Discord objects. It never contacts Discord.
"""
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


def _id(n):
    return 10**15 + n


OWNER, ADMIN, USER, MOD, OTHER = (_id(i) for i in (1, 2, 3, 4, 5))
G_A, G_B = _id(10), _id(11)
CH_A1, CH_A2, THREAD_A1, CH_B1 = (_id(i) for i in (20, 21, 22, 23))
R_VIP, R_MOD, R_DANGER, R_MANAGED, R_EVERYONE, R_ABOVE = (
    _id(i) for i in (30, 31, 32, 33, 34, 35)
)

os.environ.update(
    DB_TYPE="sqlite",
    BOT_PREFIX="!",
    OWNER_IDS=str(OWNER),
    POSTGRES_PASSWORD="x",
)

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402

import actions as actions_mod  # noqa: E402
import bot as botmod  # noqa: E402
from db import create_database  # noqa: E402

OUT = []
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   <-- {detail}"))


def no_mentions(kwargs):
    am = kwargs.get("allowed_mentions")
    return (
        isinstance(am, discord.AllowedMentions)
        and not am.everyone
        and not am.users
        and not am.roles
        and not am.replied_user
    )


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
        return NS(manage_messages=self.can_manage, read_message_history=True, embed_links=True, send_messages=True)

    async def send(self, content=None, **kw):
        OUT.append((self.id, content, kw))
        return NS()


class FakeRole:
    def __init__(
        self,
        id,
        name,
        *,
        permissions=None,
        managed=False,
        default=False,
        position=1,
        assignable=True,
    ):
        self.id, self.name = id, name
        self.permissions = permissions or discord.Permissions.none()
        self.managed = managed
        self._default = default
        self.position = position
        self.assignable = assignable

    def is_default(self):
        return self._default

    def is_assignable(self):
        return self.assignable and not self._default and not self.managed

    def __ge__(self, other):
        return self.position >= getattr(other, "position", 0)

    def __gt__(self, other):
        return self.position > getattr(other, "position", 0)


class FakeGuild:
    def __init__(self, id, name):
        self.id, self.name = id, name
        self.top_role = FakeRole(_id(90), "BotRole", position=100)
        self.me = NS(
            id=_id(999),
            display_name="bot",
            top_role=self.top_role,
            mention=f"<@{_id(999)}>",
        )
        self.owner_id = _id(98)
        self._roles = {}
        self._channels = {}
        self._members = {}

    def get_role(self, i):
        return self._roles.get(i)

    def get_member(self, i):
        return self._members.get(i)

    def get_channel(self, i):
        return self._channels.get(i)

    get_channel_or_thread = get_channel


class FakeMember:
    def __init__(self, id, roles=(), bot=False):
        self.id, self.bot = id, bot
        self.display_name = f"user{id % 100000}"
        self.roles = list(roles)
        self.mention = f"<@{id}>"
        self.dms = []
        self.dm_error = None
        self.forbidden = False
        self.added = []
        self.removed = []

    def __str__(self):
        return self.display_name

    async def send(self, content=None, **kwargs):
        if self.dm_error is not None:
            raise self.dm_error
        self.dms.append((content, kwargs))
        return NS()

    async def add_roles(self, *roles, reason=None):
        if self.forbidden:
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "missing permissions")
        for role in roles:
            if role not in self.roles:
                self.roles.append(role)
            self.added.append((role, reason))

    async def remove_roles(self, *roles, reason=None):
        if self.forbidden:
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "missing permissions")
        for role in roles:
            self.roles = [r for r in self.roles if r.id != role.id]
            self.removed.append((role, reason))


class FakeMessage:
    _n = 0

    def __init__(self, content, author, channel):
        FakeMessage._n += 1
        self.id = FakeMessage._n
        self.content, self.author, self.channel = content, author, channel
        self.guild = getattr(channel, "guild", None)
        self._state = MagicMock()
        self.mentions = []
        self.attachments = []
        self.add_reaction = AsyncMock()
        self.remove_reaction = AsyncMock()
        self.edited_at = None
        self.created_at = datetime.now(timezone.utc)


class FakeResponse:
    def __init__(self, interaction):
        self.interaction = interaction
        self.calls = []
        self.messages = []

    async def defer(self, *, ephemeral=False, thinking=False):
        self.calls.append(("defer", ephemeral, thinking))
        self.interaction.events.append(("defer", ephemeral))
        if self.interaction.defer_error is not None:
            raise self.interaction.defer_error

    async def send_message(self, content=None, **kwargs):
        self.calls.append(("send_message", content, kwargs))
        self.messages.append((content, kwargs))
        self.interaction.events.append(("response", content))
        return NS()


class FakeFollowup:
    def __init__(self, interaction):
        self.interaction = interaction

    async def send(self, content=None, **kwargs):
        if self.interaction.followup_error is not None:
            raise self.interaction.followup_error
        self.interaction.events.append(("followup", content))
        self.interaction.followups.append((content, kwargs))
        return NS()


class FakeInteraction:
    _n = 0

    def __init__(self, client, user, guild, channel):
        FakeInteraction._n += 1
        self.id = _id(9000 + FakeInteraction._n)
        self.client = client
        self.user = user
        self.guild = guild
        self.channel = channel
        self.events = []
        self.followups = []
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)
        self.defer_error = None
        self.followup_error = None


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
    bot._connection.user = NS(id=_id(999), name="bot", display_name="bot", mention=f"<@{_id(999)}>")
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


def reset_timers(bot):
    import cogs.dynamic as dynamic_mod

    actions_mod._last_action_run.clear()
    dynamic_mod._last_button_use.clear()
    reset_cooldowns(bot)


async def say(bot, content, author, channel):
    message = FakeMessage(content, author, channel)
    ctx = await bot.get_context(message)
    start = len(OUT)
    await bot.invoke(ctx)
    await asyncio.sleep(0.02)
    outs = [c if c is not None else kw.get("embed") for _, c, kw in OUT[start:]]
    return outs, OUT[start:]


async def chat(bot, content, author, channel):
    start = len(OUT)
    bot.dispatch("message", FakeMessage(content, author, channel))
    await asyncio.sleep(0.08)
    return [c if c is not None else kw.get("embed") for _, c, kw in OUT[start:]]


async def error_of(coro):
    try:
        await coro
    except actions_mod.ActionError as exc:
        return str(exc)
    return None


def make_roles(guild):
    roles = [
        FakeRole(R_VIP, "VIP", position=10),
        FakeRole(R_MOD, "Mod Team", position=20),
        FakeRole(
            R_DANGER,
            "Danger",
            permissions=discord.Permissions(manage_roles=True),
            position=30,
        ),
        FakeRole(R_MANAGED, "Managed", managed=True, position=40),
        FakeRole(R_EVERYONE, "everyone", default=True, position=0),
        FakeRole(R_ABOVE, "Above", position=200, assignable=False),
    ]
    guild._roles = {role.id: role for role in roles}
    return {role.name: role for role in roles}


async def test_giverole(bot, gA, a1, users):
    action = actions_mod.ACTIONS.get("giverole")
    check("giverole action registered", action is not None)
    if action is None:
        return
    ctx_a = NS(guild=gA, bot=bot)
    dm_ctx = NS(guild=None, bot=bot)

    check(
        "giverole metadata/trigger flag",
        action.name == "giverole"
        and action.allow_in_triggers is True
        and "never removes" in action.description.lower()
        and actions_mod.ACTION_COOLDOWNS.get("giverole") == 10.0,
    )

    payload = await action.parse(ctx_a, f"<@&{R_VIP}>")
    check("giverole parse accepts role mention", payload == str(R_VIP), payload)
    check(
        "giverole parse accepts role name",
        await action.parse(ctx_a, "VIP") == str(R_VIP),
    )
    err = await error_of(action.parse(ctx_a, f"<@&{R_DANGER}>"))
    check("giverole parse rejects dangerous role", err and "moderation/admin" in err, err)
    err = await error_of(action.parse(ctx_a, f"<@&{R_MANAGED}>"))
    check("giverole parse rejects managed role", err and "can't be assigned" in err, err)
    err = await error_of(action.parse(ctx_a, f"<@&{R_EVERYONE}>"))
    check("giverole parse rejects @everyone", err and "can't be assigned" in err, err)
    err = await error_of(action.parse(ctx_a, f"<@&{R_ABOVE}>"))
    check("giverole parse rejects role above bot", err and "above my highest role" in err, err)
    err = await error_of(action.parse(ctx_a, f"<@&{_id(500)}>"))
    check("giverole parse rejects unknown role", err and "couldn't find" in err, err)
    err = await error_of(action.parse(dm_ctx, f"<@&{R_VIP}>"))
    check("giverole parse rejects DM usage", err and "server" in err, err)

    # Same validation helper keeps RoleAction messages intact.
    role_action = actions_mod.ACTIONS["role"]
    check("role parse still works", await role_action.parse(ctx_a, f"<@&{R_VIP}>") == str(R_VIP))
    err = await error_of(role_action.parse(ctx_a, f"<@&{R_DANGER}>"))
    check("role parse keeps dangerous error wording", err == "Roles with moderation/admin permissions can't be used here.", err)

    roles = gA._roles
    r_vip = roles[R_VIP]

    member = FakeMember(USER)
    msg = FakeMessage("x", member, a1)
    reset_timers(bot)
    await action.run(msg, str(R_VIP))
    check(
        "giverole run gives the role with reason",
        any(r.id == R_VIP for r in member.roles)
        and member.added
        and member.added[-1][0].id == R_VIP
        and member.added[-1][1] == "Dynamic command/trigger",
        (member.roles, member.added),
    )
    check(
        "giverole run sends confirmation",
        OUT and OUT[-1][1] == "You now have the **VIP** role." and no_mentions(OUT[-1][2]),
        OUT[-1] if OUT else None,
    )

    before_added = len(member.added)
    reset_timers(bot)
    await action.run(msg, str(R_VIP))
    check(
        "giverole second run says already have and never removes",
        OUT[-1][1] == "You already have the **VIP** role."
        and not member.removed
        and len(member.added) == before_added
        and any(r.id == R_VIP for r in member.roles),
        (OUT[-1], member.removed, member.added),
    )

    # Cooldown
    cool_member = FakeMember(OTHER)
    cool_msg = FakeMessage("x", cool_member, a1)
    reset_timers(bot)
    await action.run(cool_msg, str(R_VIP))
    err = await error_of(action.run(cool_msg, str(R_VIP)))
    check("giverole enforces cooldown", err and "Try again" in err, err)

    # Forbidden
    forbid_member = FakeMember(_id(40))
    forbid_member.forbidden = True
    reset_timers(bot)
    err = await error_of(action.run(FakeMessage("x", forbid_member, a1), str(R_VIP)))
    check(
        "giverole handles Forbidden",
        err == "I don't have permission to change that role.",
        err,
    )

    # Runtime re-check when role became dangerous
    danger_member = FakeMember(_id(41))
    old_perms = r_vip.permissions
    r_vip.permissions = discord.Permissions(administrator=True)
    reset_timers(bot)
    err = await error_of(action.run(FakeMessage("x", danger_member, a1), str(R_VIP)))
    r_vip.permissions = old_perms
    check(
        "giverole re-checks dangerous role at run time",
        err == "I can't assign that role." and not danger_member.added,
        err,
    )

    # Runtime role re-check for managed/non-assignable
    old_managed = r_vip.managed
    r_vip.managed = True
    reset_timers(bot)
    err = await error_of(action.run(FakeMessage("x", FakeMember(_id(42)), a1), str(R_VIP)))
    r_vip.managed = old_managed
    check("giverole re-checks assignability at run time", err == "I can't assign that role.", err)

    # Missing role at run time
    reset_timers(bot)
    err = await error_of(action.run(FakeMessage("x", FakeMember(_id(43)), a1), str(_id(501))))
    check("giverole reports missing role at run time", err == "That role no longer exists.", err)

    # DM run
    reset_timers(bot)
    dm_channel = NS(id=1, guild=None, mention="DM", send=AsyncMock())
    err = await error_of(action.run(FakeMessage("x", FakeMember(_id(44)), dm_channel), str(R_VIP)))
    check("giverole run rejects DM", err == "This only works in a server.", err)

    # Regression: role still toggles
    toggle_member = FakeMember(_id(45))
    toggle_msg = FakeMessage("x", toggle_member, a1)
    reset_timers(bot)
    await role_action.run(toggle_msg, str(R_VIP))
    added = (
        any(r.id == R_VIP for r in toggle_member.roles)
        and OUT[-1][1] == "You now have the **VIP** role."
    )
    reset_timers(bot)
    await role_action.run(toggle_msg, str(R_VIP))
    removed = (
        not any(r.id == R_VIP for r in toggle_member.roles)
        and OUT[-1][1] == "Removed the **VIP** role."
    )
    check("role action still toggles", added and removed, (added, removed, OUT[-1]))


async def test_dm_action_disables_mentions(bot, gA, a1, users):
    action = actions_mod.ACTIONS["dm"]
    member = FakeMember(_id(46))
    reset_timers(bot)
    await action.run(FakeMessage("x", member, a1), "hello <@&123>")
    check(
        "dm action sends with mentions disabled",
        len(member.dms) == 1
        and member.dms[0][0] == "hello <@&123>"
        and no_mentions(member.dms[0][1]),
        member.dms,
    )


async def test_embedbutton_parse_and_run(bot, gA, gB, a1, users):
    action = actions_mod.ACTIONS.get("embedbutton")
    check("embedbutton action registered", action is not None)
    if action is None:
        return
    check(
        "embedbutton metadata",
        action.name == "embedbutton"
        and action.allow_in_triggers is False
        and action.usage
        == "embedbutton <command> | <button label> | <title> | <description>"
        and actions_mod.ACTION_COOLDOWNS.get("embedbutton") == 10.0,
    )
    check(
        "button action whitelist",
        actions_mod.BUTTON_ACTIONS
        == {"reply", "embed", "dm", "random", "role", "giverole"},
        getattr(actions_mod, "BUTTON_ACTIONS", None),
    )
    check(
        "NAME_RE single source imported by dynamic",
        getattr(actions_mod, "NAME_RE", None) is not None
        and __import__("cogs.dynamic", fromlist=["NAME_RE"]).NAME_RE
        is actions_mod.NAME_RE,
    )

    ctx_a = NS(guild=gA, bot=bot)
    ctx_b = NS(guild=gB, bot=bot)
    dm_ctx = NS(guild=None, bot=bot)

    async def insert_cmd(name, action_type, guild_id=G_A, payload="x"):
        await bot.db.execute(
            "INSERT INTO dynamic_commands (name, action_type, reply_text, guild_id) "
            "VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (name) DO UPDATE SET action_type = EXCLUDED.action_type, "
            "reply_text = EXCLUDED.reply_text, guild_id = EXCLUDED.guild_id",
            name,
            action_type,
            payload,
            guild_id,
        )

    await insert_cmd("targetreply", "reply")
    await insert_cmd("targetembed", "embed")
    await insert_cmd("targetdm", "dm")
    await insert_cmd("targetrandom", "random")
    await insert_cmd("targetrole", "role")
    await insert_cmd("targetgive", "giverole")
    await insert_cmd("targetreact", "react")
    await insert_cmd("targetdmusers", "dmusers")
    await insert_cmd("targetdmrole", "dmrole")
    await insert_cmd("targetloop", "embedbutton")
    await insert_cmd("otherserver", "reply", guild_id=G_B)
    await insert_cmd("globaltarget", "reply", guild_id=None)

    normalized = await action.parse(
        ctx_a, " !TargetGive | Verify now |  | Press | to | continue "
    )
    check(
        "embedbutton parse normalizes leading !, lowercase, empty title, pipe in description",
        normalized == "targetgive|Verify now||Press | to | continue",
        normalized,
    )

    for name in (
        "targetreply",
        "targetembed",
        "targetdm",
        "targetrandom",
        "targetrole",
        "targetgive",
        "globaltarget",
    ):
        payload = await action.parse(ctx_a, f"{name} | Label | Title | Text")
        check(f"embedbutton accepts target action for {name}", payload.startswith(name + "|"), payload)

    err = await error_of(action.parse(ctx_a, "targetreply | Label | Title"))
    check("embedbutton rejects missing parts", err and "Usage:" in err, err)

    invalid_names = ("", "Bad Name", "x" * 33, "bad!name")
    errs = [
        await error_of(action.parse(ctx_a, f"{name} | Label | Title | Text"))
        for name in invalid_names
    ]
    check(
        "embedbutton rejects invalid target command names",
        all(err and "command names" in err.lower() for err in errs),
        errs,
    )

    err = await error_of(action.parse(ctx_a, "targetreply |  | Title | Text"))
    check("embedbutton rejects empty label", err and "label" in err.lower(), err)
    err = await error_of(action.parse(ctx_a, "targetreply | " + "x" * 81 + " | Title | Text"))
    check("embedbutton rejects label over 80 chars", err and "80" in err, err)
    err = await error_of(action.parse(ctx_a, "targetreply | Label | " + "t" * 257 + " | Text"))
    check("embedbutton rejects title over 256 chars", err and "256" in err, err)
    err = await error_of(action.parse(ctx_a, "targetreply | Label | Title | " + "d" * 2001))
    check("embedbutton rejects description over MAX_TEXT", err and "2000" in err, err)
    err = await error_of(action.parse(ctx_a, "targetreply | Label | Title |  "))
    check("embedbutton requires description", err and "description" in err.lower(), err)

    err_unknown = await error_of(action.parse(ctx_a, "nosuchcmd | Label | Title | Text"))
    err_other = await error_of(action.parse(ctx_a, "otherserver | Label | Title | Text"))
    check(
        "embedbutton hides other-server command existence",
        err_unknown
        and err_unknown == err_other
        and "couldn't find" in err_unknown
        and "this server" in err_unknown,
        (err_unknown, err_other),
    )
    # Global commands are usable from any server.
    check(
        "embedbutton allows global target in another server",
        (await action.parse(ctx_b, "globaltarget | Label | Title | Text")).startswith("globaltarget|"),
    )

    for name in ("targetreact", "targetdmusers", "targetdmrole", "targetloop"):
        err = await error_of(action.parse(ctx_a, f"{name} | Label | Title | Text"))
        check(
            f"embedbutton rejects target action {name}",
            err
            and "allowed actions" in err.lower()
            and all(
                allowed in err
                for allowed in ("reply", "embed", "dm", "random", "role", "giverole")
            ),
            err,
        )

    err = await error_of(action.parse(dm_ctx, "targetreply | Label | Title | Text"))
    check("embedbutton parse rejects DM usage", err and "server" in err, err)

    # Trigger add rejects embedbutton
    out, _ = await say(
        bot,
        "!trigger add contains panelword embedbutton targetreply | Label | Title | Text",
        users["owner"],
        a1,
    )
    rows = await bot.db.fetch("SELECT id FROM dynamic_triggers")
    check(
        "embedbutton rejected in trigger add",
        out and "trigger" in out[0].lower() and rows == [],
        (out, rows),
    )

    # Listener skips an embedbutton trigger even if inserted directly.
    tid = await bot.db.fetchval(
        "INSERT INTO dynamic_triggers (guild_id, match_type, pattern, action_type, "
        "payload, created_by) VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
        G_A,
        "contains",
        "sneakypanelword",
        "embedbutton",
        "targetreply|Label|Title|Text",
        OWNER,
    )
    await bot.reload_extension("cogs.triggers")
    start = len(OUT)
    bot.dispatch("message", FakeMessage("sneakypanelword", users["user"], a1))
    await asyncio.sleep(0.08)
    skipped = OUT[start:] == []
    await bot.db.execute("DELETE FROM dynamic_triggers WHERE id = $1", tid)
    await bot.reload_extension("cogs.triggers")
    check("embedbutton listener skips non-trigger action", skipped)

    # End-to-end command setup + panel send through prefix command.
    out, _ = await say(
        bot,
        f"!command add dogrula giverole <@&{R_VIP}>",
        users["owner"],
        a1,
    )
    check("giverole command saved via !command add", out and "saved (giverole)" in out[0], out)
    row = await bot.db.fetchrow(
        "SELECT action_type, reply_text FROM dynamic_commands WHERE name = $1", "dogrula"
    )
    check(
        "giverole command stored with role id",
        row == {"action_type": "giverole", "reply_text": str(R_VIP)},
        row,
    )
    out, _ = await say(
        bot,
        "!command add panel embedbutton dogrula | Verify | Verification | Press the button to get access.",
        users["owner"],
        a1,
    )
    check(
        "embedbutton panel command saved and normalized",
        out and "saved (embedbutton)" in out[0],
        out,
    )
    row = await bot.db.fetchrow(
        "SELECT action_type, reply_text FROM dynamic_commands WHERE name = $1", "panel"
    )
    check(
        "embedbutton stored payload",
        row
        == {
            "action_type": "embedbutton",
            "reply_text": "dogrula|Verify|Verification|Press the button to get access.",
        },
        row,
    )

    reset_timers(bot)
    out, sent = await say(bot, "!panel", users["user"], a1)
    embed = out[0] if out else None
    kwargs = sent[0][2] if sent else {}
    view = kwargs.get("view")
    children = list(getattr(view, "children", []))
    label = None
    if children:
        label = getattr(children[0], "label", None) or getattr(
            getattr(children[0], "item", None), "label", None
        )
    check(
        "embedbutton run sends blurple embed with title/description",
        isinstance(embed, discord.Embed)
        and embed.title == "Verification"
        and embed.description == "Press the button to get access."
        and embed.colour == discord.Colour.blurple(),
        embed,
    )
    check(
        "embedbutton run sends persistent view with one CommandButton",
        isinstance(view, discord.ui.View)
        and view.timeout is None
        and len(children) == 1
        and children[0].custom_id == "kahya:eb:dogrula:panel"
        and label == "Verify",
        (view, children, label),
    )
    check("embedbutton send disables mentions", no_mentions(kwargs), kwargs.get("allowed_mentions"))

    reset_timers(bot)
    empty_title_msg = FakeMessage("x", users["user"], a1)
    await action.run(empty_title_msg, "targetreply|Label||A | B", panel_name="panel")
    empty_title_embed = OUT[-1][2].get("embed") if OUT else None
    check(
        "embedbutton run allows empty title and keeps pipes in description",
        isinstance(empty_title_embed, discord.Embed)
        and empty_title_embed.title is None
        and empty_title_embed.description == "A | B",
        empty_title_embed,
    )

    direct_msg = FakeMessage("x", users["user"], a1)
    reset_timers(bot)
    await action.run(direct_msg, "targetreply|Label|Title|Text", panel_name="panel")
    err = await error_of(
        action.run(direct_msg, "targetreply|Label|Title|Text", panel_name="panel")
    )
    check("embedbutton enforces cooldown", err and "Try again" in err, err)


async def rebuild_button(interaction, custom_id, label="Verify"):
    from buttons import CommandButton

    raw = discord.ui.Button(label=label, custom_id=custom_id)
    match = CommandButton.__discord_ui_compiled_template__.fullmatch(custom_id)
    assert match is not None, custom_id
    return await CommandButton.from_custom_id(interaction, raw, match)


async def click(bot, name, presser, guild, channel, *, panel_name=None):
    interaction = FakeInteraction(bot, presser, guild, channel)
    panel_name = panel_name if panel_name is not None else f"panel-{name}"
    rebuilt = await rebuild_button(interaction, f"kahya:eb:{name}:{panel_name}")
    await rebuilt.callback(interaction)
    return interaction, rebuilt


def followup_contents(interaction):
    return [content for content, _ in interaction.followups]


def followups_clean(interaction):
    return all(
        kwargs.get("ephemeral") is True and no_mentions(kwargs)
        for _, kwargs in interaction.followups
    )


def deferred_first(interaction):
    return bool(interaction.events) and interaction.events[0][:2] == ("defer", True)


async def latest_log(bot):
    return await bot.db.fetchrow(
        "SELECT level, command, user_id FROM bot_logs ORDER BY id DESC LIMIT 1"
    )


async def test_clicks(bot, gA, gB, a1, a2, thread, b1, users):
    import cogs.dynamic as dynamic_mod
    from buttons import CommandButton, InteractionMessage

    owner = users["owner"]

    template_ok = True
    proto = CommandButton("dogrula", "panel", "Verify")
    for valid in (
        "kahya:eb:a:b",
        "kahya:eb:dogrula:panel",
        "kahya:eb:abc-def_123:panel-1_a",
    ):
        template_ok = template_ok and proto.template.match(valid) is not None
    invalid_ok = True
    for invalid in (
        "kahya:eb:dogrula",  # Old one-name format.
        "kahya:eb:",
        "kahya:eb::panel",
        "kahya:eb:foo:",
        "kahya:eb:Bad:panel",
        "kahya:eb:foo:Bad",
        "kahya:eb:foo bar:panel",
        "other:eb:foo:panel",
        "kahya:eb:foo:panel/2",
        "kahya:eb:foo:panel:extra",
        f"kahya:eb:{'a' * 33}:panel",
        f"kahya:eb:foo:{'b' * 33}",
        "kahya:eb:abc!:panel",
        "kahya:eb:foo:panel\n",
    ):
        invalid_ok = invalid_ok and proto.template.match(invalid) is None
    try:
        CommandButton("foo", "Bad")
        construction_rejected = False
    except ValueError:
        construction_rejected = True
    check(
        "CommandButton template matches valid ids and rejects invalid ones",
        template_ok and invalid_ok and construction_rejected,
        (template_ok, invalid_ok, construction_rejected),
    )

    fake_inter = FakeInteraction(bot, users["user"], gA, a1)
    original = CommandButton("clickreply", "reply-panel", "Press me")
    rebuilt = await rebuild_button(fake_inter, original.custom_id, original.label)
    check(
        "CommandButton.from_custom_id rebuilds the item",
        rebuilt.name == "clickreply"
        and rebuilt.panel_name == "reply-panel"
        and rebuilt.label == "Press me"
        and rebuilt.custom_id == "kahya:eb:clickreply:reply-panel"
        and rebuilt.item.style == discord.ButtonStyle.primary,
        (rebuilt.name, rebuilt.panel_name, rebuilt.label, rebuilt.custom_id, rebuilt.item.style),
    )
    max_target, max_panel = "a" * 32, "b" * 32
    longest = CommandButton(max_target, max_panel)
    rebuilt_max = await rebuild_button(fake_inter, longest.custom_id)
    check(
        "maximum-length custom_id stays under 100 characters and round-trips",
        len(longest.custom_id) < 100
        and rebuilt_max.name == max_target
        and rebuilt_max.panel_name == max_panel,
        longest.custom_id,
    )
    rebuilt_default = await rebuild_button(fake_inter, original.custom_id, label=None)
    check("CommandButton.from_custom_id defaults missing label", rebuilt_default.label == "Run")

    # Interaction adapter unit checks
    message_user = users["user"]
    interaction_message = InteractionMessage(fake_inter)
    adapter_channel = interaction_message.channel
    adapter_ok = (
        interaction_message.author is message_user
        and interaction_message.guild is gA
        and interaction_message.id == fake_inter.id
        and adapter_channel.mention == f"<#{CH_A1}>"
        and adapter_channel.sent is False
    )
    try:
        await interaction_message.add_reaction("✅")
        reaction_error = None
    except actions_mod.ActionError as exc:
        reaction_error = str(exc)
    adapter_ok = (
        adapter_ok
        and reaction_error == "This action can't be used with a button."
    )
    await adapter_channel.send("adapter hi")
    check(
        "InteractionMessage adapts presser and InteractionChannel sends ephemeral followup",
        adapter_ok
        and adapter_channel.sent is True
        and fake_inter.followups[-1][0] == "adapter hi"
        and fake_inter.followups[-1][1].get("ephemeral") is True
        and no_mentions(fake_inter.followups[-1][1]),
        (adapter_ok, interaction_message.__dict__, fake_inter.followups),
    )

    # No Dynamic cog fallback
    class NoCogClient:
        def get_cog(self, name):
            return None

    orphan_inter = FakeInteraction(NoCogClient(), users["user"], gA, a1)
    await CommandButton("clickreply", "panel-clickreply", "Label").callback(orphan_inter)
    sent = orphan_inter.response.messages
    check(
        "CommandButton without Dynamic cog replies ephemerally",
        len(sent) == 1
        and sent[0][0] == "This button is unavailable right now."
        and sent[0][1].get("ephemeral") is True
        and no_mentions(sent[0][1]),
        sent,
    )

    # Set up targets and panels through the real command system.
    setup_commands = [
        "!command add clickreply reply Hello {user} from {channel}",
        "!command add clickembed embed Click Title | Hello {username} from {channel}",
        "!command add clickrandom random Heads | Tails",
        "!command add clickdm dm Secret for {username}",
        f"!command add clickrole role <@&{R_VIP}>",
        f"!command add clickscoped reply --role <@&{R_MOD}> --channel <#{CH_A1}> scoped ok",
        "!command add clickgone reply temporary",
        "!command add clickswitch reply original",
    ]
    setup_ok = True
    for command in setup_commands:
        name = command.split()[2]
        out, _ = await say(bot, command, owner, a1)
        setup_ok = setup_ok and bool(out) and "saved" in out[0]
        out, _ = await say(
            bot, f"!command add panel-{name} embedbutton {name} | Verify | Title | Text", owner, a1
        )
        setup_ok = setup_ok and bool(out) and "saved (embedbutton)" in out[0]
    check("click target and panel commands saved", setup_ok)
    out, _ = await say(bot, "!command remove clickgone", owner, a1)
    check("click target removal command works", out and "removed" in out[0], out)
    await bot.db.execute(
        "UPDATE dynamic_commands SET action_type = $1, reply_text = $2 WHERE name = $3",
        "react",
        "✅",
        "clickswitch",
    )

    # giverole click grants the role to the presser, not the panel creator.
    grant = FakeMember(_id(60))
    reset_timers(bot)
    interaction, _ = await click(bot, "dogrula", grant, gA, a1, panel_name="panel")
    log = await latest_log(bot)
    check(
        "giverole click grants role to presser and replies ephemerally",
        any(r.id == R_VIP for r in grant.roles)
        and not any(
            getattr(r, "id", None) == R_VIP for r in owner.roles
        )
        and followup_contents(interaction) == ["You now have the **VIP** role."]
        and deferred_first(interaction)
        and followups_clean(interaction),
        (grant.roles, followup_contents(interaction), interaction.events),
    )
    check(
        "successful button click logs INFO button:<name>",
        log == {"level": "INFO", "command": "button:dogrula", "user_id": grant.id},
        log,
    )
    second_member = FakeMember(_id(61))
    # Same presser as first click, after timers are cleared, sees "already have".
    reset_timers(bot)
    interaction2, _ = await click(bot, "dogrula", grant, gA, a1, panel_name="panel")
    check(
        "second giverole click says already have without removing",
        followup_contents(interaction2) == ["You already have the **VIP** role."]
        and any(r.id == R_VIP for r in grant.roles)
        and not grant.removed
        and followup_contents(interaction2) != followup_contents(interaction),
        (followup_contents(interaction2), grant.roles, grant.removed),
    )
    check("second giverole click leaves unrelated member untouched", not second_member.roles)

    # role target still toggles on click
    toggle = FakeMember(_id(62))
    reset_timers(bot)
    inter_role1, _ = await click(bot, "clickrole", toggle, gA, a1)
    reset_timers(bot)
    inter_role2, _ = await click(bot, "clickrole", toggle, gA, a1)
    check(
        "role target toggles on click",
        followup_contents(inter_role1) == ["You now have the **VIP** role."]
        and followup_contents(inter_role2) == ["Removed the **VIP** role."]
        and not any(r.id == R_VIP for r in toggle.roles)
        and followups_clean(inter_role1)
        and followups_clean(inter_role2),
        (followup_contents(inter_role1), followup_contents(inter_role2), toggle.roles),
    )

    # reply / embed / random targets
    reply_user = FakeMember(_id(63))
    reset_timers(bot)
    inter_reply, _ = await click(bot, "clickreply", reply_user, gA, a1)
    check(
        "reply target replies ephemerally as presser with rendered placeholders",
        followup_contents(inter_reply)
        == [f"Hello <@{reply_user.id}> from <#{CH_A1}>"]
        and deferred_first(inter_reply)
        and followups_clean(inter_reply),
        (followup_contents(inter_reply), inter_reply.events),
    )
    embed_user = FakeMember(_id(64))
    reset_timers(bot)
    inter_embed, _ = await click(bot, "clickembed", embed_user, gA, a1)
    embed_kw = inter_embed.followups[0][1] if inter_embed.followups else {}
    embed = embed_kw.get("embed")
    check(
        "embed target replies with an ephemeral rendered embed",
        isinstance(embed, discord.Embed)
        and embed.title == "Click Title"
        and embed.description == f"Hello {embed_user.display_name} from <#{CH_A1}>"
        and embed.colour == discord.Colour.blurple()
        and followups_clean(inter_embed),
        (embed, inter_embed.followups),
    )
    random_user = FakeMember(_id(65))
    reset_timers(bot)
    inter_random, _ = await click(bot, "clickrandom", random_user, gA, a1)
    check(
        "random target replies ephemerally",
        len(followup_contents(inter_random)) == 1
        and followup_contents(inter_random)[0] in ("Heads", "Tails")
        and followups_clean(inter_random),
        followup_contents(inter_random),
    )

    # dm target sends a DM and the fallback Done message
    dm_user = FakeMember(_id(66))
    reset_timers(bot)
    inter_dm, _ = await click(bot, "clickdm", dm_user, gA, a1)
    dm_kwargs = dm_user.dms[0][1] if dm_user.dms else {}
    check(
        "dm target sends DM and fallback Done message",
        len(dm_user.dms) == 1
        and dm_user.dms[0][0] == f"Secret for {dm_user.display_name}"
        and no_mentions(dm_kwargs)
        and followup_contents(inter_dm) == ["Done."]
        and deferred_first(inter_dm)
        and followups_clean(inter_dm),
        (dm_user.dms, followup_contents(inter_dm)),
    )

    # Scope enforced for the presser on every click
    mod = users["mod"]
    reset_timers(bot)
    inter_scope_ok, _ = await click(bot, "clickscoped", mod, gA, a1)
    no_role = FakeMember(_id(67))
    reset_timers(bot)
    inter_scope_role, _ = await click(bot, "clickscoped", no_role, gA, a1)
    reset_timers(bot)
    inter_scope_chan, _ = await click(bot, "clickscoped", mod, gA, a2)
    reset_timers(bot)
    inter_scope_guild, _ = await click(bot, "clickscoped", mod, gB, b1)
    reset_timers(bot)
    inter_scope_thread, _ = await click(bot, "clickscoped", mod, gA, thread)
    check(
        "scope enforced for presser on click (role/channel/server/thread)",
        followup_contents(inter_scope_ok) == ["scoped ok"]
        and followup_contents(inter_scope_thread) == ["scoped ok"]
        and followup_contents(inter_scope_role) == ["You don't have the required role."]
        and followup_contents(inter_scope_chan) == ["This isn't available here."]
        and followup_contents(inter_scope_guild) == ["This isn't available here."]
        and all(
            deferred_first(i) and followups_clean(i)
            for i in (
                inter_scope_ok,
                inter_scope_thread,
                inter_scope_role,
                inter_scope_chan,
                inter_scope_guild,
            )
        ),
        (
            followup_contents(inter_scope_ok),
            followup_contents(inter_scope_thread),
            followup_contents(inter_scope_role),
            followup_contents(inter_scope_chan),
            followup_contents(inter_scope_guild),
        ),
    )

    # Removed command
    gone_user = FakeMember(_id(68))
    reset_timers(bot)
    inter_gone, _ = await click(bot, "clickgone", gone_user, gA, a1)
    check(
        "removed command disables existing panel button",
        followup_contents(inter_gone) == ["This button is no longer available."]
        and followups_clean(inter_gone),
        followup_contents(inter_gone),
    )

    # Command re-added with a non-whitelisted action
    switch_user = FakeMember(_id(69))
    reset_timers(bot)
    inter_switch, _ = await click(bot, "clickswitch", switch_user, gA, a1)
    check(
        "re-added non-whitelisted action is blocked on click",
        followup_contents(inter_switch) == ["This button is no longer available."]
        and followups_clean(inter_switch),
        followup_contents(inter_switch),
    )

    # Per-user per-command throttle
    throttle_user = FakeMember(_id(70))
    reset_timers(bot)
    inter_throttle1, _ = await click(bot, "clickreply", throttle_user, gA, a1)
    inter_throttle2, _ = await click(bot, "clickreply", throttle_user, gA, a1)
    other_user = users["other"]
    inter_throttle3, _ = await click(bot, "clickreply", other_user, gA, a1)
    inter_throttle_othercmd, _ = await click(bot, "clickrandom", throttle_user, gA, a1)
    dynamic_mod._last_button_use[(throttle_user.id, "clickreply")] = time.monotonic() - 4
    inter_throttle_expired, _ = await click(bot, "clickreply", throttle_user, gA, a1)
    check(
        "button click throttle is per user, per command, and expires after 3s",
        followup_contents(inter_throttle1)[0].startswith("Hello ")
        and followup_contents(inter_throttle2) == ["Slow down a little."]
        and followup_contents(inter_throttle3)[0].startswith("Hello ")
        and followup_contents(inter_throttle_othercmd)[0] in ("Heads", "Tails")
        and followup_contents(inter_throttle_expired)[0].startswith("Hello ")
        and followups_clean(inter_throttle2),
        (
            followup_contents(inter_throttle1),
            followup_contents(inter_throttle2),
            followup_contents(inter_throttle3),
            followup_contents(inter_throttle_othercmd),
            followup_contents(inter_throttle_expired),
        ),
    )

    reset_timers(bot)
    now = time.monotonic()
    for index in range(dynamic_mod.MAX_BUTTON_THROTTLE_ENTRIES):
        dynamic_mod._last_button_use[(_id(10000 + index), "dummy")] = now
    bound_user = FakeMember(_id(76))
    inter_bound, _ = await click(bot, "clickreply", bound_user, gA, a1)
    check(
        "button throttle storage remains bounded",
        followup_contents(inter_bound)[0].startswith("Hello ")
        and len(dynamic_mod._last_button_use) <= dynamic_mod.MAX_BUTTON_THROTTLE_ENTRIES,
        (followup_contents(inter_bound), len(dynamic_mod._last_button_use)),
    )

    # ActionError path and runtime role re-checks
    error_user = FakeMember(_id(71))
    reset_timers(bot)
    vip_role = gA.get_role(R_VIP)
    old_perms = vip_role.permissions
    vip_role.permissions = discord.Permissions(administrator=True)
    inter_error, _ = await click(bot, "dogrula", error_user, gA, a1, panel_name="panel")
    vip_role.permissions = old_perms
    log = await latest_log(bot)
    check(
        "ActionError on click sends message and WARNING log",
        followup_contents(inter_error) == ["I can't assign that role."]
        and followups_clean(inter_error)
        and not error_user.roles
        and log == {"level": "WARNING", "command": "button:dogrula", "user_id": error_user.id},
        (followup_contents(inter_error), error_user.roles, log),
    )

    managed_user = FakeMember(_id(75))
    reset_timers(bot)
    vip_role.managed = True
    inter_managed, _ = await click(bot, "dogrula", managed_user, gA, a1, panel_name="panel")
    vip_role.managed = False
    log = await latest_log(bot)
    check(
        "non-assignable role is re-checked on click",
        followup_contents(inter_managed) == ["I can't assign that role."]
        and not managed_user.roles
        and log == {"level": "WARNING", "command": "button:dogrula", "user_id": managed_user.id},
        (followup_contents(inter_managed), managed_user.roles, log),
    )

    # Unexpected exception path
    boom_user = FakeMember(_id(72))
    reset_timers(bot)
    reply_action = actions_mod.ACTIONS["reply"]
    original_run = reply_action.run

    async def boom(message, payload):
        raise RuntimeError("boom")

    reply_action.run = boom
    try:
        with patch.object(dynamic_mod.logger, "exception") as logged_exception:
            inter_boom, _ = await click(bot, "clickreply", boom_user, gA, a1)
            traceback_logged = logged_exception.called
    finally:
        reply_action.run = original_run
    log = await latest_log(bot)
    check(
        "unexpected action error logs traceback, ERROR log, and generic message",
        followup_contents(inter_boom)
        == ["Something went wrong while running that command."]
        and deferred_first(inter_boom)
        and followups_clean(inter_boom)
        and bool(inter_boom.events)
        and traceback_logged
        and log == {"level": "ERROR", "command": "button:clickreply", "user_id": boom_user.id},
        (followup_contents(inter_boom), inter_boom.events, traceback_logged, log),
    )

    # No-guild interaction
    reset_timers(bot)
    dm_inter, _ = await click(bot, "clickreply", FakeMember(_id(73)), None, None)
    check(
        "guild-only button interaction replies ephemerally",
        followup_contents(dm_inter) == ["This only works in a server."]
        and deferred_first(dm_inter)
        and followups_clean(dm_inter),
        (followup_contents(dm_inter), dm_inter.events),
    )

    # Expired interaction: discord.NotFound must be ignored
    expired_inter = FakeInteraction(bot, FakeMember(_id(74)), gA, a1)
    expired_inter.defer_error = discord.NotFound(
        NS(status=404, reason="Not Found"), "interaction expired"
    )
    reset_timers(bot)
    try:
        await CommandButton("clickreply", "panel-clickreply", "Verify").callback(expired_inter)
        expired_survived = True
    except Exception:
        expired_survived = False
    check(
        "expired interaction NotFound is ignored",
        expired_survived and not expired_inter.followups,
        (expired_survived, expired_inter.events),
    )

    # Expired interaction on followup during action and during reply
    expired_action_inter = FakeInteraction(bot, FakeMember(_id(77)), gA, a1)
    expired_action_inter.followup_error = discord.NotFound(
        NS(status=404, reason="Not Found"), "interaction expired"
    )
    reset_timers(bot)
    try:
        await CommandButton("clickreply", "panel-clickreply", "Verify").callback(expired_action_inter)
        expired_action_survived = True
    except Exception:
        expired_action_survived = False
    expired_reply_inter = FakeInteraction(bot, FakeMember(_id(78)), gA, a1)
    expired_reply_inter.followup_error = discord.NotFound(
        NS(status=404, reason="Not Found"), "interaction expired"
    )
    reset_timers(bot)
    try:
        await CommandButton("clickgone", "panel-clickgone", "Verify").callback(expired_reply_inter)
        expired_reply_survived = True
    except Exception:
        expired_reply_survived = False
    check(
        "expired followup NotFound is ignored for action and reply paths",
        expired_action_survived
        and expired_reply_survived
        and deferred_first(expired_action_inter)
        and deferred_first(expired_reply_inter)
        and not expired_action_inter.followups
        and not expired_reply_inter.followups,
        (
            expired_action_survived,
            expired_reply_survived,
            expired_action_inter.events,
            expired_reply_inter.events,
        ),
    )


async def test_button_scope_uses_db_row(bot, gA, gB, a1, a2, b1, users):
    cog = bot.get_cog("Dynamic")
    await bot.db.execute(
        "INSERT INTO dynamic_commands "
        "(name, action_type, reply_text, required_roles, guild_id, channel_ids) "
        "VALUES ($1, $2, $3, $4, $5, $6) "
        "ON CONFLICT (name) DO UPDATE SET action_type = EXCLUDED.action_type, "
        "reply_text = EXCLUDED.reply_text, required_roles = EXCLUDED.required_roles, "
        "guild_id = EXCLUDED.guild_id, channel_ids = EXCLUDED.channel_ids",
        "ping",
        "reply",
        "DB scope ran",
        [R_MOD],
        G_A,
        [CH_A1],
    )
    await bot.db.execute(
        "INSERT INTO dynamic_commands "
        "(name, action_type, reply_text, required_roles, guild_id, channel_ids) "
        "VALUES ($1, $2, $3, $4, $5, $6) "
        "ON CONFLICT (name) DO UPDATE SET action_type = EXCLUDED.action_type, "
        "reply_text = EXCLUDED.reply_text, required_roles = EXCLUDED.required_roles, "
        "guild_id = EXCLUDED.guild_id, channel_ids = EXCLUDED.channel_ids",
        "clear",
        "reply",
        "wrong guild ran",
        [],
        G_B,
        [],
    )
    conflict_skipped = (
        cog._register("ping", G_A, {R_MOD}, {CH_A1}) is False
        and cog._register("clear", G_B, (), ()) is False
        and cog._scopes.get("ping") is None
        and cog._scopes.get("clear") is None
    )
    owner = users["owner"]
    await say(bot, "!command add panel-ping embedbutton ping | Verify | Title | Text", owner, a1)
    await say(bot, "!command add panel-clear embedbutton clear | Verify | Title | Text", owner, b1)
    no_role = FakeMember(_id(81))
    reset_timers(bot)
    inter_role, _ = await click(bot, "ping", no_role, gA, a1)
    mod = users["mod"]
    reset_timers(bot)
    inter_channel, _ = await click(bot, "ping", mod, gA, a2)
    reset_timers(bot)
    inter_guild, _ = await click(bot, "clear", mod, gA, a1)
    reset_timers(bot)
    inter_ok, _ = await click(bot, "ping", mod, gA, a1)
    check(
        "button scope is loaded from DB row when command is not in _scopes cache",
        conflict_skipped
        and followup_contents(inter_role) == ["You don't have the required role."]
        and followup_contents(inter_channel) == ["This isn't available here."]
        and followup_contents(inter_guild) == ["This isn't available here."]
        and followup_contents(inter_ok) == ["DB scope ran"]
        and all(
            deferred_first(i) and followups_clean(i)
            for i in (inter_role, inter_channel, inter_guild, inter_ok)
        )
        and not no_role.roles,
        (
            conflict_skipped,
            followup_contents(inter_role),
            followup_contents(inter_channel),
            followup_contents(inter_guild),
            followup_contents(inter_ok),
            no_role.roles,
        ),
    )
    await bot.db.execute(
        "DELETE FROM dynamic_commands WHERE name IN ($1, $2)", "ping", "clear"
    )


async def test_panel_scope(bot, a1, a2, thread, b1, users):
    vip = FakeMember(_id(86), roles=[a1.guild.get_role(R_VIP)])
    no_role = users["user"]
    owner = users["owner"]
    panel = "scope-panel embedbutton"
    payload = "scope-target | Verify | Title | Text"
    role_error = "You don't have the required role."
    place_error = "This isn't available here."
    unavailable = "This button is no longer available."

    await say(bot, "!command add scope-target reply scope passed", owner, a1)
    await say(bot, f"!command add {panel} --role <@&{R_VIP}> {payload}", owner, a1)
    _, sent = await say(bot, "!scope-panel", vip, a1)
    button = sent[0][2]["view"].children[0]

    async def press(description, member, channel, expected):
        reset_timers(bot)
        interaction = FakeInteraction(bot, member, channel.guild, channel)
        await button.callback(interaction)
        check(
            description,
            followup_contents(interaction) == [expected]
            and deferred_first(interaction)
            and followups_clean(interaction),
            followup_contents(interaction),
        )

    await press("panel role rejects a presser even with an unrestricted target", no_role, a1, role_error)
    await press("panel role admits a presser with the required role", vip, a1, "scope passed")

    await say(bot, f"!command add {panel} --channel <#{CH_A1}> {payload}", owner, a1)
    await press("updated panel channel rejects the old button outside scope", vip, a2, place_error)
    await press("panel channel permits the old button in scope", vip, a1, "scope passed")
    await press("panel channel permits threads in scope", vip, thread, "scope passed")

    await say(bot, f"!command add {panel} --server {payload}", owner, a1)
    await press("panel server rejects an unrestricted target in another server", vip, b1, place_error)
    await press("panel server admits the presser in its server", no_role, a2, "scope passed")

    await say(bot, f"!command add {panel} --role <@&{R_VIP}> {payload}", owner, a1)
    await say(
        bot, f"!command add scope-target reply --channel <#{CH_A2}> scope passed", owner, a1
    )
    await press("passing panel scope still requires target scope", vip, a1, place_error)
    await press("passing target scope still requires panel scope", no_role, a2, role_error)
    await press("panel scope failure takes precedence over target scope failure", no_role, a1, role_error)
    await press("passing both scopes runs the target", vip, a2, "scope passed")

    await say(bot, "!command remove scope-target", owner, a1)
    await press("missing target takes precedence over panel scope failure", no_role, a1, unavailable)
    await say(bot, "!command add scope-target reply scope passed", owner, a1)

    await say(bot, "!command add scope-panel reply replacement", owner, a1)
    await press("replacing a panel with a different action disables old buttons", vip, a1, unavailable)
    await say(bot, "!command remove scope-panel", owner, a1)
    await press("removing a panel disables its button", vip, a1, unavailable)

    await say(bot, f"!command add {panel} --role <@&{R_MOD}> {payload}", owner, a1)
    await press("old button uses the recreated panel's new role", vip, a1, role_error)
    await press("old button works again for users in the recreated scope", users["mod"], a1, "scope passed")
    return button.custom_id


async def test_button_db_lookup_failure(bot, gA, a1, users):
    import cogs.dynamic as dynamic_mod

    presser = FakeMember(_id(82))
    reset_timers(bot)
    failure = AsyncMock(side_effect=RuntimeError("db down"))
    with patch.object(dynamic_mod.logger, "exception") as logged_exception:
        with patch.object(bot.db, "fetch", new=failure):
            interaction, _ = await click(bot, "clickreply", presser, gA, a1)
        traceback_logged = logged_exception.called
    log = await latest_log(bot)
    check(
        "DB failure after defer replies with ephemeral error and logs",
        followup_contents(interaction)
        == ["Something went wrong while running that command."]
        and deferred_first(interaction)
        and followups_clean(interaction)
        and traceback_logged
        and log == {"level": "ERROR", "command": "button:clickreply", "user_id": presser.id},
        (followup_contents(interaction), traceback_logged, log),
    )


async def test_button_cooldown_per_command(bot, gA, a1, users):
    import cogs.dynamic as dynamic_mod

    owner = users["owner"]
    out1, _ = await say(bot, f"!command add bgive1 giverole <@&{R_VIP}>", owner, a1)
    out2, _ = await say(bot, f"!command add bgive2 giverole <@&{R_MOD}>", owner, a1)
    saved = bool(out1) and "saved" in out1[0] and bool(out2) and "saved" in out2[0]
    for panel, target in (("panel-bgive1", "bgive1"), ("panel-bgive2", "bgive2"), ("alt-bgive1", "bgive1")):
        await say(bot, f"!command add {panel} embedbutton {target} | Verify | Title | Text", owner, a1)

    panel_user = FakeMember(_id(83))
    reset_timers(bot)
    inter_first, _ = await click(bot, "bgive1", panel_user, gA, a1)
    inter_second, _ = await click(bot, "bgive2", panel_user, gA, a1)
    roles_ok = any(r.id == R_VIP for r in panel_user.roles) and any(
        r.id == R_MOD for r in panel_user.roles
    )

    same_user = FakeMember(_id(84))
    reset_timers(bot)
    inter_same1, _ = await click(bot, "bgive1", same_user, gA, a1)
    dynamic_mod._last_button_use[(same_user.id, "bgive1")] = time.monotonic() - 4
    inter_same2, _ = await click(bot, "bgive1", same_user, gA, a1, panel_name="alt-bgive1")

    prefix_user = FakeMember(_id(85))
    reset_timers(bot)
    prefix_out1, _ = await say(bot, "!bgive1", prefix_user, a1)
    reset_cooldowns(bot)
    prefix_out2, _ = await say(bot, "!bgive2", prefix_user, a1)

    check(
        "role-panel buttons have per-command action cooldown without changing prefix behavior",
        saved
        and followup_contents(inter_first) == ["You now have the **VIP** role."]
        and followup_contents(inter_second) == ["You now have the **Mod Team** role."]
        and roles_ok
        and followup_contents(inter_same1) == ["You now have the **VIP** role."]
        and followup_contents(inter_same2)
        and followup_contents(inter_same2)[0].startswith("Try again in ")
        and any(r.id == R_VIP for r in same_user.roles)
        and prefix_out1 == ["You now have the **VIP** role."]
        and prefix_out2
        and prefix_out2[0].startswith("Try again in ")
        and not any(r.id == R_MOD for r in prefix_user.roles),
        (
            saved,
            followup_contents(inter_first),
            followup_contents(inter_second),
            roles_ok,
            followup_contents(inter_same1),
            followup_contents(inter_same2),
            prefix_out1,
            prefix_out2,
            prefix_user.roles,
        ),
    )


async def test_panels(bot, a1, users):
    action = actions_mod.ACTIONS.get("panel")
    check("panel registered for commands only", action and not action.allow_in_triggers)
    if not action:
        return
    owner = users["owner"]
    ctx = NS(bot=bot, guild=a1.guild)
    for invalid in (
        "radio||Pick|clickrole:X", "select||Pick", "select|||clickrole:X",
        "buttons||Pick|clickrole", "buttons||Pick|clickrole: ",
        "select||Pick|clickrole:X|!ClickRole:Y", "buttons||Pick|bad name:X",
        "buttons||Pick|missing:X", "select||Pick|otherserver:X", "select||Pick|panel:X",
        "buttons||Pick|targetreact:X", "select||Pick|targetdmusers:X",
        "buttons||Pick|clickrole:" + "x" * 81, "select||Pick|clickrole:" + "x" * 101,
        "select|" + "x" * 257 + "|Pick|clickrole:X", "buttons||" + "x" * 2001 + "|clickrole:X",
    ):
        check(f"invalid panel rejected: {invalid[:40]}", await error_of(action.parse(ctx, invalid)))
    check("panels cannot be created in DMs", await error_of(
        action.parse(NS(guild=None), "select||Pick|clickrole:X")))

    for i in range(26):
        await bot.db.execute("INSERT INTO dynamic_commands (name, reply_text) VALUES ($1, $2)", f"opt{i}", str(i))
    for mode, limit in (("buttons", 80), ("select", 100)):
        args = f"{mode}|{'t' * 256}|{'d' * 2000}|" + "|".join(f"opt{i}:{'L' * limit}" for i in range(25))
        check(f"{mode} rejects 26 targets", await error_of(action.parse(ctx, args + "|opt25:last")))
        payload = await action.parse(ctx, args)
        reset_timers(bot)
        await action.run(FakeMessage("", owner, a1), payload, panel_name="p" * 32)
        view = OUT[-1][2]["view"]
        rows = view.to_components()
        check(f"{mode} IDs fit Discord and stay persistent",
              view.is_persistent() and all(len(c.custom_id) <= 100 for c in view.children))
        if mode == "buttons":
            check("25 buttons fill five rows in order",
                  [len(r["components"]) for r in rows] == [5] * 5
                  and [c.custom_id.split(":")[-1] for c in view.children] == list(map(str, range(25))))
        else:
            menu = view.children[0].item
            check("one single-choice menu with 25 decimal indices",
                  len(rows) == len(view.children) == menu.min_values == menu.max_values == 1
                  and [o.value for o in menu.options] == list(map(str, range(25))))

    ids = []
    for name, mode in (("topics", "buttons"), ("choices", "select")):
        reset_timers(bot)
        args = rf"{mode} | A\|B | Pick {{username}} | clickrole:News\|alerts | dogrula:Verify: now | clickdm:DM"
        out, _ = await say(bot, f"!command add {name} panel --server {args}", owner, a1)
        check(f"{mode} saved", out and "saved" in out[0], out)
        out, _ = await say(bot, f"!{name}", users["user"], a1)
        check(f"{mode} prefix post requires admin", not out)
        out, sent = await say(bot, f"!{name}", owner, a1)
        kwargs = sent[0][2]
        children = kwargs["view"].children
        labels = ([c.item.label for c in children] if mode == "buttons"
                  else [o.label for o in children[0].item.options])
        check(f"{mode} escaped fields, first colon and publisher placeholders",
              labels == ["News|alerts", "Verify: now", "DM"] and out[0].title == "A|B"
              and out[0].description == f"Pick {owner.display_name}" and no_mentions(kwargs))
        ids.append(children[0].custom_id)
        reset_cooldowns(bot)
        out, _ = await say(bot, f"!{name}", owner, a1)
        check(f"{mode} post cooldown", out and "Try again" in out[0])

    for target in ("topics", "choices"):
        check("reject nested " + target, await error_of(action.parse(ctx, f"buttons||Pick|{target}:X")))
    out, _ = await say(bot, "!command add clickrole panel buttons||Pick|clickrole:X", owner, a1)
    check("cannot overwrite a target with a self-referencing panel", out and "saved" not in out[0])
    reset_timers(bot)
    denied = discord.Forbidden(NS(status=403, reason="Forbidden"), "missing permissions")
    with patch.object(a1, "send", side_effect=denied), patch.object(botmod.logger, "error") as logged:
        await say(bot, "!topics", owner, a1)
        check("no traceback if prefix channel also rejects the error message", not logged.called)
    return ids


async def test_panel_restart(bot, a1, a2, ids):
    import cogs.dynamic as dynamic

    member = FakeMember(_id(96))
    button, menu = ids
    store = bot._connection._view_store._dynamic_items

    async def press(custom_id, values=None, channel=a1, *, reset=True):
        if reset:
            reset_timers(bot)
        interaction = FakeInteraction(bot, member, channel.guild, channel)
        interaction.data = {"custom_id": custom_id, "values": values}
        cls, match = next((cls, m) for pattern, cls in store.items() if (m := pattern.fullmatch(custom_id)))
        raw = (discord.ui.Select(custom_id=custom_id) if custom_id.startswith("kahya:ps:")
               else discord.ui.Button(custom_id=custom_id))
        item = await cls.from_custom_id(interaction, raw, match)
        start = len(OUT)
        await item.callback(interaction)
        assert deferred_first(interaction) and followups_clean(interaction) and len(OUT) == start
        result, = followup_contents(interaction)
        return result

    check("reconstructed button toggles as presser", "now have" in await press(button)
          and member.roles and "Removed" in await press(button) and not member.roles)
    check("reconstructed menu grants once", "now have" in await press(menu, ["1"])
          and "already have" in await press(menu, ["1"]) and member.roles)
    check("selection logs target and presser", await latest_log(bot) == {
        "level": "INFO", "command": "button:dogrula", "user_id": member.id})
    check("menu and button share target throttle", await press(button, reset=True) == "Removed the **VIP** role."
          and await press(menu, ["0"], reset=False) == "Slow down a little.")
    dynamic._last_button_use.clear()
    check("menu shares target action cooldown", (await press(menu, ["0"], reset=False)).startswith("Try again"))
    check("DM goes only to presser", await press(menu, ["2"]) == "Done."
          and member.dms[0][0] == f"Secret for {member.display_name}")
    for values in (None, [], ["0", "1"], ["clickrole"], ["-1"], ["03"], ["3"], [1], "1"):
        check(f"reject invalid selection {values}", "available" in await press(menu, values))
    for index in ("-1", "abc", "3", "25"):
        check("reject bad button index " + index, "available" in await press(button[:-1] + index))
    check("wrong mode rejected", "available" in await press(button.replace(":pb:", ":ps:")[:-2], ["0"]))
    vip = a1.guild.get_role(R_VIP)
    with patch.object(vip, "permissions", discord.Permissions(administrator=True)):
        check("newly dangerous role refused", "can't assign" in await press(button) and not member.roles)
    with patch.object(vip, "assignable", False):
        check("hierarchy rechecked", "can't assign" in await press(menu, ["1"]) and not member.roles)
    with patch.object(member, "forbidden", True):
        check("missing permission is private", "permission" in await press(button))
    missing = discord.NotFound(NS(status=404, reason="Not Found"), "unknown role")
    with patch.object(member, "add_roles", side_effect=missing):
        check("role deleted during assignment gets a private response", "couldn't" in await press(button))

    await bot.db.execute("UPDATE dynamic_commands SET required_roles=$1 WHERE name='topics'", [R_MOD])
    await bot.db.execute("UPDATE dynamic_commands SET channel_ids=$1 WHERE name='clickrole'", [CH_A1])
    check("fresh panel scope before target scope", "required role" in await press(button, channel=a2))
    member.roles.append(a1.guild.get_role(R_MOD))
    check("target scope checked too", await press(button, channel=a2) == "This isn't available here.")
    await bot.db.execute("UPDATE dynamic_commands SET action_type='dmrole' WHERE name='clickrole'")
    check("target no longer eligible", "available" in await press(button))
    await bot.db.execute("DELETE FROM dynamic_commands WHERE name='clickrole'")
    check("missing target", "available" in await press(menu, ["0"]))
    owner = FakeMember(OWNER)
    await say(bot, "!command add choices panel select||Pick|dogrula:First|clickdm:Second", owner, a1)
    check("old menu cannot run reordered command", "available" in await press(menu, ["1"]) and len(member.dms) == 1)
    payload = await bot.db.fetchval("SELECT reply_text FROM dynamic_commands WHERE name='choices'")
    data = json.loads(payload)
    check("versioned fresh revision", data["version"] == 1 and len(data["revision"]) == 16
          and data["revision"] != menu.split(":")[-1])
    current = f"kahya:ps:choices:{data['revision']}"
    for bad in ("{", "null", json.dumps({**data, "version": 2}), json.dumps({**data, "options": ["ab"]})):
        await bot.db.execute("UPDATE dynamic_commands SET reply_text=$1 WHERE name='choices'", bad)
        check("malformed stored panel fails privately", "available" in await press(current, ["0"]))
    await bot.db.execute("DELETE FROM dynamic_commands WHERE name='choices'")
    check("deleted panel fails privately", "available" in await press(current, ["0"]))
    await bot.remove_cog("Dynamic")
    check("unload unregisters all persistent controls", not store)


async def main():
    with tempfile.TemporaryDirectory() as td:
        path = pathlib.Path(td) / "bot.db"
        bot = await make_bot(path)
        try:
            gA, gB = FakeGuild(G_A, "Alpha"), FakeGuild(G_B, "Beta")
            make_roles(gA)
            gB._roles = {R_VIP: FakeRole(R_VIP, "VIP", position=10)}
            gB.top_role = FakeRole(_id(91), "BotRoleB", position=100)
            gB.me.top_role = gB.top_role
            a1 = FakeChannel(CH_A1, gA)
            a2 = FakeChannel(CH_A2, gA)
            thread = FakeChannel(THREAD_A1, gA, parent_id=CH_A1)
            b1 = FakeChannel(CH_B1, gB)
            gA._channels = {CH_A1: a1, CH_A2: a2, THREAD_A1: thread}
            gB._channels = {CH_B1: b1}

            owner = FakeMember(OWNER)
            admin = FakeMember(ADMIN)
            user = FakeMember(USER)
            mod = FakeMember(MOD, roles=[gA.get_role(R_MOD)])
            other = FakeMember(OTHER)
            users = {"owner": owner, "admin": admin, "user": user, "mod": mod, "other": other}
            gA._members = {m.id: m for m in users.values()}
            users["mod"].roles = [gA.get_role(R_MOD)]

            await test_giverole(bot, gA, a1, users)
            await test_dm_action_disables_mentions(bot, gA, a1, users)
            await test_embedbutton_parse_and_run(bot, gA, gB, a1, users)
            await test_clicks(bot, gA, gB, a1, a2, thread, b1, users)
            await test_button_scope_uses_db_row(bot, gA, gB, a1, a2, b1, users)
            saved_custom_id = await test_panel_scope(bot, a1, a2, thread, b1, users)
            await test_button_db_lookup_failure(bot, gA, a1, users)
            await test_button_cooldown_per_command(bot, gA, a1, users)
            ids = await test_panels(bot, a1, users)

            # Simulated restart: a fresh bot/cog still resolves the same custom_id.
            bot2 = await make_bot(path)
            try:
                from buttons import CommandButton

                reset_timers(bot2)
                restart_member = FakeMember(_id(80))
                interaction, rebuilt = await click(
                    bot2, "dogrula", restart_member, gA, a1, panel_name="panel"
                )
                registered = (
                    CommandButton.__discord_ui_compiled_template__
                    in bot2._connection._view_store._dynamic_items
                )
                check(
                    "panel custom_id works after restart with fresh Dynamic cog",
                    bot2.get_cog("Dynamic") is not None
                    and any(r.id == R_VIP for r in restart_member.roles)
                    and followup_contents(interaction) == ["You now have the **VIP** role."]
                    and followups_clean(interaction)
                    and rebuilt.custom_id == "kahya:eb:dogrula:panel"
                    and registered,
                    (
                        restart_member.roles,
                        followup_contents(interaction),
                        registered,
                    ),
                )
                for member, expected in (
                    (users["mod"], "scope passed"), (users["user"], "You don't have the required role.")
                ):
                    reset_timers(bot2)
                    interaction = FakeInteraction(bot2, member, gA, a1)
                    rebuilt = await rebuild_button(interaction, saved_custom_id)
                    await rebuilt.callback(interaction)
                    check(
                        f"restarted bot enforces panel scope: {expected}",
                        rebuilt.panel_name == "scope-panel"
                        and followup_contents(interaction) == [expected]
                        and followups_clean(interaction),
                        followup_contents(interaction),
                    )
                if ids:
                    await test_panel_restart(bot2, a1, a2, ids)
            finally:
                await bot2.db.close()
        finally:
            await bot.db.close()

    fails = [n for n, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

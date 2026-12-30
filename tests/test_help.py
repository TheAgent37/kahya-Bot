"""Offline tests for the embed-based help command and category dropdown.

Run from the project folder:
    python tests/test_help.py

Uses real discord.py with fake Discord objects. It never contacts Discord.
"""
import asyncio
import pathlib
import sys
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import discord  # noqa: E402
from discord.ext import commands  # noqa: E402

import help as help_module  # noqa: E402
from cogs.dynamic import CommandScope, Dynamic as DynamicCog  # noqa: E402
from help import (  # noqa: E402
    CUSTOM_COMMANDS_NAME,
    EMBED_COLOUR,
    EMBED_FIELD_VALUE_LIMIT,
    EMBED_MAX_FIELDS,
    EMBED_TOTAL_LIMIT,
    HelpView,
    KahyaHelp,
    MAX_SELECT_OPTIONS,
    OTHER_COMMANDS_NAME,
)

OWNER, USER, OTHER = 101, 102, 103


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   <-- {detail}"))


RESULTS = []


class FakeGuild:
    def __init__(self, id=1, name="Test Guild"):
        self.id, self.name = id, name
        self.me = NS(id=999, display_name="Kahya", top_role=NS())


class FakeMember:
    def __init__(self, id, bot=False):
        self.id, self.bot = id, bot
        self.display_name = f"user{id}"
        self.roles = []
        self.mention = f"<@{id}>"

    def __str__(self):
        return self.display_name


class FakeSentMessage:
    def __init__(self, content, kwargs):
        self.content = content
        self.kwargs = kwargs
        self.edits = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self


class FakeChannel(discord.abc.GuildChannel):
    def __init__(self, id, guild, *, embed_links=True, forbidden_on_embed=False):
        self.id, self.guild = id, guild
        self.parent_id = None
        self.category_id = None
        self.sent = []
        self.embed_links = embed_links
        self.forbidden_on_embed = forbidden_on_embed

    def permissions_for(self, member):
        return NS(
            manage_messages=True,
            read_message_history=True,
            embed_links=self.embed_links,
        )

    async def send(self, content=None, **kwargs):
        if self.forbidden_on_embed and kwargs.get("embed") is not None:
            raise discord.Forbidden(
                NS(status=403, reason="Forbidden"), "Missing Permissions"
            )
        message = FakeSentMessage(content, kwargs)
        self.sent.append((content, kwargs, message))
        return message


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
        self.edited_at = None
        self.created_at = datetime.now(timezone.utc)


class FakeResponse:
    def __init__(self):
        self.sent = []
        self.edits = []

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return NS()

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)
        return NS()


class FakeInteraction:
    _n = 0

    def __init__(self, user, data=None):
        FakeInteraction._n += 1
        self.id = 9000 + FakeInteraction._n
        self.user = user
        self.data = data or {}
        self.response = FakeResponse()


class Utils(commands.Cog, description="Built-in utility commands."):
    @commands.command(aliases=["p"])
    async def ping(self, ctx):
        """Show websocket latency."""

    @commands.command()
    async def botinfo(self, ctx):
        """Show uptime and memory usage."""


class Tools(commands.Cog, description="Manage tools."):
    @commands.group(name="tool", invoke_without_command=True)
    async def tool(self, ctx):
        """Manage tools."""

    @tool.command(name="add")
    async def add(self, ctx, name: str):
        """Add a tool."""

    @tool.command(name="remove")
    async def remove(self, ctx, name: str):
        """Remove a tool."""


class Dynamic(commands.Cog):
    def describe_command_scope(self, name):
        if name == "selam":
            return "server 1; roles 123"
        return ""


class Secrets(commands.Cog, description="Admin-only commands."):
    @commands.group(name="secret", invoke_without_command=True)
    @commands.check(lambda ctx: ctx.author.id == OWNER)
    async def secret(self, ctx):
        """Manage secrets."""

    @secret.command(name="do")
    @commands.check(lambda ctx: ctx.author.id == OWNER)
    async def do(self, ctx):
        """Do secret work."""


async def _noop(ctx):
    pass


def make_command(name, *, help_text="", aliases=(), checks=(), dynamic=True):
    return commands.Command(
        _noop,
        name=name,
        help=help_text,
        aliases=list(aliases),
        checks=list(checks),
        extras={"dynamic": True} if dynamic else {},
    )


async def make_bot():
    bot = commands.Bot(
        command_prefix="?",
        help_command=KahyaHelp(),
        intents=discord.Intents.none(),
    )
    await bot._async_setup_hook()
    bot._connection.user = NS(id=999, name="Kahya", display_name="Kahya", mention="<@999>")
    await bot.add_cog(Utils())
    await bot.add_cog(Tools())
    await bot.add_cog(Secrets())
    await bot.add_cog(Dynamic())
    bot.add_command(make_command("selam", help_text="Hidden dynamic summary."))
    bot.add_command(
        make_command(
            "admin_only_dynamic",
            help_text="Hidden dynamic summary.",
            checks=[lambda ctx: ctx.author.id == OWNER],
        )
    )
    bot.add_command(
        make_command("mystery", help_text="Arbitrary dynamic help that must stay hidden.")
    )
    bot.add_command(
        make_command("plain", help_text="Plain command.", dynamic=False)
    )
    return bot


async def invoke(bot, channel, author, content="?help"):
    start = len(channel.sent)
    ctx = await bot.get_context(FakeMessage(content, author, channel))
    await bot.invoke(ctx)
    await asyncio.sleep(0)
    return channel.sent[start:]


def field_map(embed):
    return {field.name: field.value for field in embed.fields}


async def main():
    bot = await make_bot()
    guild = FakeGuild()
    channel = FakeChannel(10, guild)
    owner, user, other = FakeMember(OWNER), FakeMember(USER), FakeMember(OTHER)

    check("Bot uses KahyaHelp", isinstance(bot.help_command, KahyaHelp), type(bot.help_command))

    out = await invoke(bot, channel, user, "?help")
    check("!help sends one embed with a view", len(out) == 1 and "embed" in out[0][1] and "view" in out[0][1], out)
    embed = out[0][1]["embed"]
    view = out[0][1]["view"]
    fields = field_map(embed)

    check("overview uses the consistent embed colour", embed.colour == EMBED_COLOUR, embed.colour)
    check(
        "overview footer uses clean prefix and has help hint",
        embed.footer.text == "Use ?help <command> or ?help <category> for details.",
        embed.footer.text,
    )
    check(
        "overview groups cogs and custom commands, hides forbidden commands",
        "Utils" in fields
        and "Tools" in fields
        and CUSTOM_COMMANDS_NAME in fields
        and "Secrets" not in fields
        and "No Category" not in fields
        and "`ping`" in fields["Utils"]
        and "`ping`" not in fields["Custom Commands"]
        and "`selam`" in fields[CUSTOM_COMMANDS_NAME]
        and "`mystery`" in fields[CUSTOM_COMMANDS_NAME]
        and "admin_only_dynamic" not in fields[CUSTOM_COMMANDS_NAME]
        and OTHER_COMMANDS_NAME in fields
        and "`plain`" in fields[OTHER_COMMANDS_NAME]
        and "`plain`" not in fields[CUSTOM_COMMANDS_NAME]
        and "`help`" not in " ".join(fields.values()),
        fields,
    )
    check(
        "overview view is a HelpView with 120s timeout and a select",
        isinstance(view, HelpView)
        and view.timeout == 120.0
        and len(view.children) == 1
        and isinstance(view.children[0], discord.ui.Select),
        (view, getattr(view, "timeout", None)),
    )
    options = view.category_select.options
    labels = [option.label for option in options]
    check(
        "select lists Overview and visible categories including Custom Commands",
        len(options) <= MAX_SELECT_OPTIONS
        and options[0].label == "Overview"
        and options[0].value == "overview"
        and options[0].default is True
        and sum(option.default for option in options) == 1
        and "Utils" in labels
        and "Tools" in labels
        and CUSTOM_COMMANDS_NAME in labels
        and OTHER_COMMANDS_NAME in labels
        and "Secrets" not in labels,
        labels,
    )
    check(
        "help sends disable mentions",
        isinstance(out[0][1].get("allowed_mentions"), discord.AllowedMentions),
        out[0][1].get("allowed_mentions"),
    )

    out_owner = await invoke(bot, channel, owner, "?help")
    owner_fields = field_map(out_owner[0][1]["embed"])
    check(
        "owner sees admin cog and admin-only dynamic command",
        "Secrets" in owner_fields
        and "`admin_only_dynamic`" in owner_fields[CUSTOM_COMMANDS_NAME],
        owner_fields,
    )

    bot.add_command(make_command("late"))
    out_late = await invoke(bot, channel, user, "?help")
    late_fields = field_map(out_late[0][1]["embed"])
    check(
        "commands added after startup appear at call time",
        "`late`" in late_fields[CUSTOM_COMMANDS_NAME],
        late_fields.get(CUSTOM_COMMANDS_NAME),
    )

    out_cog = await invoke(bot, channel, user, "?help Utils")
    cog_embed = out_cog[0][1]["embed"]
    check(
        "cog help uses description and lists signatures with short docs",
        cog_embed.title == "Utils"
        and "Built-in utility commands." in cog_embed.description
        and "**`?ping`**" in cog_embed.description
        and "Show websocket latency." in cog_embed.description
        and "**`?botinfo`**" in cog_embed.description,
        cog_embed.description,
    )

    out_group = await invoke(bot, channel, user, "?help tool")
    group_embed = out_group[0][1]["embed"]
    group_fields = field_map(group_embed)
    check(
        "group help shows help text and each subcommand",
        group_embed.title == "?tool"
        and "Manage tools." in group_embed.description
        and "**`?tool add <name>`**" in group_embed.description
        and "Add a tool." in group_embed.description
        and "**`?tool remove <name>`**" in group_embed.description
        and "Remove a tool." in group_embed.description
        and group_fields.get("Usage") == "`?tool`",
        (group_embed.description, group_fields),
    )

    out_cmd = await invoke(bot, channel, user, "?help ping")
    cmd_embed = out_cmd[0][1]["embed"]
    cmd_fields = field_map(cmd_embed)
    check(
        "command help shows description, usage and aliases",
        cmd_embed.title == "?ping"
        and cmd_embed.description == "Show websocket latency."
        and cmd_fields.get("Usage") == "`?ping`"
        and cmd_fields.get("Aliases") == "`?p`",
        (cmd_embed.title, cmd_embed.description, cmd_fields),
    )

    out_custom = await invoke(bot, channel, user, "?help Custom Commands")
    custom_embed = out_custom[0][1]["embed"]
    check(
        "custom command category lists runtime commands and hides their help summaries",
        custom_embed.title == CUSTOM_COMMANDS_NAME
        and "Custom commands created at runtime." in custom_embed.description
        and "`?selam`" in custom_embed.description
        and "`?late`" in custom_embed.description
        and "`?mystery`" in custom_embed.description
        and "admin_only_dynamic" not in custom_embed.description
        and "`?plain`" not in custom_embed.description
        and "Hidden dynamic summary." not in custom_embed.description
        and "Arbitrary dynamic help that must stay hidden."
        not in custom_embed.description,
        custom_embed.description,
    )
    check(
        "custom commands page shows the dynamic command scope summary",
        "**`?selam`**\nserver 1; roles 123" in custom_embed.description
        and "**`?mystery`**" in custom_embed.description.split("\n\n"),
        custom_embed.description,
    )

    helper_no_dynamic = bot.help_command.copy()
    helper_no_dynamic.context = NS(
        bot=NS(get_cog=lambda name: None), clean_prefix="?"
    )
    check(
        "custom command scope lookup is guarded when Dynamic cog is absent",
        helper_no_dynamic._command_entry(bot.get_command("selam"))
        == "**`?selam`**",
        helper_no_dynamic._command_entry(bot.get_command("selam")),
    )
    real_dynamic = DynamicCog(NS())
    real_dynamic._scopes["scoped"] = CommandScope(7, {8}, {9})
    check(
        "Dynamic cog exposes command scopes through public helper",
        real_dynamic.describe_command_scope("scoped")
        == "server 7; channels 9; roles 8"
        and real_dynamic.describe_command_scope("missing") == "",
        real_dynamic.describe_command_scope("scoped"),
    )

    out_other = await invoke(bot, channel, user, "?help Other Commands")
    other_embed = out_other[0][1]["embed"]
    check(
        "non-dynamic non-cog commands are listed under Other Commands",
        other_embed.title == OTHER_COMMANDS_NAME
        and "`?plain`" in other_embed.description
        and "Plain command." in other_embed.description
        and "`?selam`" not in other_embed.description,
        other_embed.description,
    )

    out_missing = await invoke(bot, channel, user, "?help nonexistent")
    missing_embed = out_missing[0][1]["embed"]
    check(
        "unknown help topic sends a red error embed",
        missing_embed.colour == discord.Colour.red()
        and "No command called" in missing_embed.description
        and "nonexistent" in missing_embed.description,
        (missing_embed.colour, missing_embed.description),
    )

    normal_cmd = await invoke(bot, channel, user, "?help ping")
    check(
        "normal channel still sends embed help without fallback",
        len(normal_cmd) == 1
        and normal_cmd[0][0] is None
        and normal_cmd[0][1].get("embed") is not None
        and "view" not in normal_cmd[0][1],
        normal_cmd,
    )

    no_embed_channel = FakeChannel(11, guild, embed_links=False)
    with patch.object(help_module.logger, "warning") as warning:
        plain_out = await invoke(bot, no_embed_channel, user, "?help")
    plain_content = plain_out[0][0] if plain_out else ""
    plain_kwargs = plain_out[0][1] if plain_out else {}
    check(
        "missing Embed Links falls back to plain text and drops the view",
        len(plain_out) == 1
        and isinstance(plain_content, str)
        and len(plain_content) <= 2000
        and "Help" in plain_content
        and "Utils" in plain_content
        and "`ping`" in plain_content
        and "Embed Links" in plain_content
        and "embed" not in plain_kwargs
        and "view" not in plain_kwargs
        and warning.call_count == 1
        and 11 in warning.call_args.args
        and 1 in warning.call_args.args,
        (plain_content, plain_kwargs, warning.call_args_list),
    )

    forbidden_channel = FakeChannel(12, guild, forbidden_on_embed=True)
    with patch.object(help_module.logger, "warning") as warning:
        forbidden_out = await invoke(bot, forbidden_channel, user, "?help ping")
    forbidden_content = forbidden_out[0][0] if forbidden_out else ""
    forbidden_kwargs = forbidden_out[0][1] if forbidden_out else {}
    check(
        "Forbidden embed send falls back to plain text",
        len(forbidden_out) == 1
        and "?ping" in forbidden_content
        and "Show websocket latency." in forbidden_content
        and "Usage: `?ping`" in forbidden_content
        and "Embed Links" in forbidden_content
        and len(forbidden_content) <= 2000
        and "embed" not in forbidden_kwargs
        and "view" not in forbidden_kwargs
        and warning.call_count == 1
        and 12 in warning.call_args.args,
        (forbidden_content, forbidden_kwargs, warning.call_args_list),
    )

    utils_value = next(
        option.value for option in view.category_select.options if option.label == "Utils"
    )
    custom_value = next(
        option.value
        for option in view.category_select.options
        if option.label == CUSTOM_COMMANDS_NAME
    )

    denied = FakeInteraction(other, {"values": [utils_value]})
    await view._scheduled_task(view.category_select, denied)
    denied_notice = denied.response.sent[0] if denied.response.sent else None
    check(
        "dropdown rejects other users ephemerally",
        denied_notice is not None
        and "isn't for you" in denied_notice[0]
        and denied_notice[1].get("ephemeral") is True
        and denied.response.edits == [],
        denied.response.sent,
    )

    allowed = FakeInteraction(user, {"values": [utils_value]})
    await view._scheduled_task(view.category_select, allowed)
    edited = allowed.response.edits[-1] if allowed.response.edits else {}
    selected_defaults = [
        option.label for option in view.category_select.options if option.default
    ]
    check(
        "dropdown selection edits the same message to the category embed",
        edited.get("embed") is not None
        and edited["embed"].title == "Utils"
        and "**`?ping`**" in edited["embed"].description
        and edited.get("view") is view
        and selected_defaults == ["Utils"],
        (edited, selected_defaults),
    )

    custom_inter = FakeInteraction(user, {"values": [custom_value]})
    await view._scheduled_task(view.category_select, custom_inter)
    custom_edited = custom_inter.response.edits[-1]["embed"] if custom_inter.response.edits else None
    custom_defaults = [
        option.label for option in view.category_select.options if option.default
    ]
    check(
        "dropdown Custom Commands opens the pseudo-category embed",
        custom_edited is not None
        and custom_edited.title == CUSTOM_COMMANDS_NAME
        and "`?selam`" in custom_edited.description
        and custom_defaults == [CUSTOM_COMMANDS_NAME],
        (custom_edited, custom_defaults),
    )

    overview_inter = FakeInteraction(user, {"values": ["overview"]})
    await view._scheduled_task(view.category_select, overview_inter)
    overview_edited = overview_inter.response.edits[-1]["embed"] if overview_inter.response.edits else None
    overview_defaults = [
        option.label for option in view.category_select.options if option.default
    ]
    check(
        "dropdown Overview returns to the overview embed",
        overview_edited is not None
        and overview_edited.title == "Help"
        and overview_defaults == ["Overview"],
        (overview_edited, overview_defaults),
    )

    sent_message = out[0][2]
    await view.on_timeout()
    check(
        "view timeout disables the select and edits the message",
        view.category_select.disabled is True
        and view.category_select.placeholder == "Help menu expired."
        and sent_message.edits
        and sent_message.edits[-1].get("view") is view,
        (view.category_select.disabled, view.category_select.placeholder, sent_message.edits),
    )

    # Many commands and many categories stay within Discord embed/select limits.
    for index in range(220):
        bot.add_command(make_command(f"bulk_command_{index:03d}"))
    out_bulk = await invoke(bot, channel, user, "?help")
    bulk_embed = out_bulk[0][1]["embed"]
    bulk_fields = field_map(bulk_embed)
    bulk_view = out_bulk[0][1]["view"]
    check(
        "large custom command list is truncated inside embed limits",
        len(bulk_embed.fields) <= EMBED_MAX_FIELDS
        and len(bulk_embed) <= EMBED_TOTAL_LIMIT
        and len(bulk_fields[CUSTOM_COMMANDS_NAME]) <= EMBED_FIELD_VALUE_LIMIT
        and "... and" in bulk_fields[CUSTOM_COMMANDS_NAME],
        (len(bulk_embed.fields), len(bulk_embed), len(bulk_fields[CUSTOM_COMMANDS_NAME])),
    )
    out_bulk_custom = await invoke(bot, channel, user, "?help Custom Commands")
    bulk_custom = out_bulk_custom[0][1]["embed"]
    check(
        "large category page is truncated inside description limits",
        len(bulk_custom.description) <= 4096
        and len(bulk_custom) <= EMBED_TOTAL_LIMIT
        and "... and" in bulk_custom.description,
        (len(bulk_custom.description), len(bulk_custom)),
    )

    class FakeCog:
        def __init__(self, name):
            self.qualified_name = name

    fake_mapping = {}
    for index in range(30):
        fake_mapping[FakeCog(f"Category{index:02d}")] = [
            make_command(f"cat_cmd_{index:02d}", help_text="Category command.")
        ]
    helper = bot.help_command.copy()
    helper.context = await bot.get_context(FakeMessage("?help", user, channel))
    many_embed, many_categories = await helper._overview_payload(fake_mapping)
    many_view = HelpView(helper, many_categories)
    check(
        "overview and select cap categories at embed/select limits",
        len(many_embed.fields) == EMBED_MAX_FIELDS
        and len(many_embed) <= EMBED_TOTAL_LIMIT
        and len(many_categories) == 31
        and len(many_view.category_select.options) == MAX_SELECT_OPTIONS
        and many_view.category_select.options[0].label == "Overview"
        and any(
            option.label == CUSTOM_COMMANDS_NAME
            for option in many_view.category_select.options
        ),
        (
            len(many_embed.fields),
            len(many_embed),
            len(many_categories),
            len(many_view.category_select.options),
        ),
    )
    many_view.stop()

    huge_help = "Very long description. " * 220
    huge_aliases = [f"alias_{index:03d}_" + "x" * 24 for index in range(120)]
    bot.add_command(
        make_command(
            "huge",
            help_text=huge_help,
            aliases=huge_aliases,
            dynamic=False,
        )
    )
    out_huge = await invoke(bot, channel, user, "?help huge")
    huge_embed = out_huge[0][1]["embed"]
    huge_fields = field_map(huge_embed)
    check(
        "command help with huge aliases stays inside total embed limit",
        len(huge_embed) <= EMBED_TOTAL_LIMIT
        and len(huge_embed.description) <= 4096
        and len(huge_fields.get("Aliases", "")) <= EMBED_FIELD_VALUE_LIMIT
        and "Aliases" in huge_fields,
        (len(huge_embed), len(huge_embed.description), len(huge_fields.get("Aliases", ""))),
    )

    fails = [name for name, ok in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(fails)}/{len(RESULTS)} passed")
    if fails:
        print("FAILED:", *fails, sep="\n  ")
        sys.exit(1)


asyncio.run(main())

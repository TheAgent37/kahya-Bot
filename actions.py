"""Action types shared by dynamic commands and message triggers.

Each action validates its arguments once when a command/trigger is created
(`parse`) and executes against a `discord.Message` later (`run`).
"""
import asyncio
import json
import math
import random
import re
import secrets
import time
from dataclasses import asdict, dataclass

import discord
import regex
from discord.ext import commands

NO_MENTIONS = discord.AllowedMentions.none()
MAX_TEXT = 2000
MAX_BULK_USERS = 25
MAX_ROLE_DM_RECIPIENTS = 50
BULK_DM_DELAY = 1.0     # seconds between direct messages in bulk actions
NAME_PATTERN = r"[a-z0-9_-]{1,32}"
NAME_RE = re.compile(rf"^{NAME_PATTERN}$")
_CUSTOM_REACTION_RE = re.compile(r"(?:<a?:\w{2,32}:\d{15,20}>|\w{2,32}:\d{15,20})", re.ASCII)
_UNICODE_REACTION_RE = regex.compile(
    r"(?:\p{Regional_Indicator}{2}|[0-9#*]\ufe0f?\u20e3|(?=\p{Extended_Pictographic}|\p{Emoji_Presentation})\X)"
)
BUTTON_ACTION_ORDER = ("reply", "embed", "dm", "random", "role", "giverole")
BUTTON_ACTIONS = set(BUTTON_ACTION_ORDER)

# Roles with any of these permissions can never be handed out by a custom action.
DANGEROUS_PERMS = discord.Permissions(
    administrator=True,
    manage_guild=True,
    manage_roles=True,
    manage_channels=True,
    manage_messages=True,
    manage_webhooks=True,
    manage_threads=True,
    manage_nicknames=True,
    manage_expressions=True,
    manage_events=True,
    view_audit_log=True,
    kick_members=True,
    ban_members=True,
    moderate_members=True,
    mute_members=True,
    deafen_members=True,
    move_members=True,
    mention_everyone=True,
)

_TOKEN_RE = re.compile(r"\{(user|username|server|channel)\}")

# Per-user limits for actions with visible side effects, in seconds.
ACTION_COOLDOWNS: dict[str, float] = {
    "dm": 30.0,
    "dmusers": 120.0,
    "dmrole": 120.0,
    "role": 10.0,
    "giverole": 10.0,
    "embedbutton": 10.0,
    "panel": 10.0,
}
MAX_COOLDOWN_ENTRIES = 5000
_last_action_run: dict[tuple[int, str, str | None], float] = {}


class ActionError(Exception):
    """Invalid arguments or a failed run; the message is shown to the user."""


def render(text: str, message: discord.Message) -> str:
    """Fill placeholders: {user} {username} {server} {channel}."""
    guild = message.guild
    values = {
        "user": message.author.mention,
        "username": message.author.display_name,
        "server": guild.name if guild else "DM",
        "channel": getattr(message.channel, "mention", "DM"),
    }
    return _TOKEN_RE.sub(lambda m: values[m.group(1)], text)[:MAX_TEXT]


async def _send(message: discord.Message, content: str | None = None, **kwargs) -> None:
    await message.channel.send(content, allowed_mentions=NO_MENTIONS, **kwargs)


class Action:
    name = ""
    usage = ""
    description = ""
    allow_in_triggers = True

    def check_cooldown(self, message: discord.Message) -> None:
        """Enforce the per-user cooldown for this action, if one is configured."""
        seconds = ACTION_COOLDOWNS.get(self.name)
        if not seconds:
            return
        key = (message.author.id, self.name, getattr(message, "cooldown_scope", None))
        now = time.monotonic()
        last = _last_action_run.get(key)
        if last is not None and now - last < seconds:
            remaining = max(1, math.ceil(seconds - (now - last)))
            raise ActionError(f"Try again in {remaining}s.")
        if len(_last_action_run) >= MAX_COOLDOWN_ENTRIES:
            cutoff = now - max(ACTION_COOLDOWNS.values())
            for stale in [k for k, t in _last_action_run.items() if t <= cutoff]:
                del _last_action_run[stale]
            if len(_last_action_run) >= MAX_COOLDOWN_ENTRIES:
                _last_action_run.clear()
        _last_action_run[key] = now

    async def parse(self, ctx: commands.Context, arg: str) -> str:
        """Validate raw arguments and return the payload string to store."""
        arg = arg.strip()
        if not arg:
            raise ActionError(f"Usage: `{self.usage}`")
        if len(arg) > MAX_TEXT:
            raise ActionError(f"Text is limited to {MAX_TEXT} characters.")
        return arg

    async def run(self, message: discord.Message, payload: str) -> None:
        raise NotImplementedError


class ReplyAction(Action):
    name = "reply"
    usage = "reply <text>"
    description = "Send a message."

    async def run(self, message, payload):
        await _send(message, render(payload, message))


def _split_embed(payload: str) -> tuple[str | None, str]:
    title, sep, desc = payload.partition("|")
    if not sep:
        return None, payload.strip()
    return (title.strip() or None), desc.strip()


class EmbedAction(Action):
    name = "embed"
    usage = "embed <title> | <description>"
    description = "Send an embed (title is optional)."

    async def parse(self, ctx, arg):
        arg = await super().parse(ctx, arg)
        title, desc = _split_embed(arg)
        if not desc:
            raise ActionError("The embed needs a description.")
        if title and len(title) > 256:
            raise ActionError("Embed titles are limited to 256 characters.")
        return arg

    async def run(self, message, payload):
        title, desc = _split_embed(payload)
        embed = discord.Embed(
            title=render(title, message)[:256] if title else None,
            description=render(desc, message),
            colour=discord.Colour.blurple(),
        )
        await _send(message, embed=embed)


class DmAction(Action):
    name = "dm"
    usage = "dm <text>"
    description = "Send the text to the user in a DM."

    async def run(self, message, payload):
        self.check_cooldown(message)
        try:
            await message.author.send(render(payload, message), allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            await _send(message, "I couldn't DM you. Check your privacy settings.")


def _split_bulk_args(arg: str, usage: str) -> tuple[str, str]:
    """Split `<targets> | <text>` and validate the common bulk-DM rules."""
    arg = arg.strip()
    if not arg:
        raise ActionError(f"Usage: `{usage}`")
    targets, sep, text = arg.partition("|")
    targets, text = targets.strip(), text.strip()
    if not sep or not targets or not text:
        raise ActionError(f"Usage: `{usage}`")
    if len(text) > MAX_TEXT:
        raise ActionError(f"Text is limited to {MAX_TEXT} characters.")
    return targets, text


def _parse_user_token(token: str) -> int:
    """Accept a mention or numeric user ID and return the integer ID."""
    raw = token.strip()
    if raw.startswith("<@") and raw.endswith(">"):
        raw = raw[2:-1]
        if raw.startswith("!"):
            raw = raw[1:]
    if not raw.isascii() or not raw.isdigit():
        raise ActionError(f"Invalid user ID or mention: `{token}`")
    uid = int(raw)
    if not 0 < uid < 2**63:
        raise ActionError(f"Invalid user ID: `{uid}`")
    return uid


def _is_bot_target(ctx: commands.Context, uid: int) -> bool:
    """Check cached guild members first, then the global user cache."""
    guild = ctx.guild
    if guild is not None:
        member = guild.get_member(uid)
        if member is not None:
            return bool(getattr(member, "bot", False))
    get_user = getattr(ctx.bot, "get_user", None)
    user = get_user(uid) if get_user is not None else None
    return bool(getattr(user, "bot", False))


async def _send_bulk_dm(message, members: list, text: str, failed: int = 0) -> None:
    """Send one rendered message to each member, pausing between sends."""
    content = render(text, message)
    delivered = 0
    for index, member in enumerate(members):
        if index:
            await asyncio.sleep(BULK_DM_DELAY)
        try:
            await member.send(content, allowed_mentions=NO_MENTIONS)
            delivered += 1
        except discord.HTTPException:
            failed += 1  # closed DMs and missing permissions are skipped
    await _send(message, f"Delivered: {delivered}, failed: {failed}")


class DmUsersAction(Action):
    name = "dmusers"
    usage = "dmusers <@user | id ...> | <text>"
    description = "DM up to 25 users (one message each)."
    allow_in_triggers = False

    async def parse(self, ctx, arg):
        targets, text = _split_bulk_args(arg, self.usage)
        tokens = targets.split()
        if len(tokens) > MAX_BULK_USERS:
            raise ActionError(f"`dmusers` takes at most {MAX_BULK_USERS} users.")
        ids = []
        for token in tokens:
            uid = _parse_user_token(token)
            if _is_bot_target(ctx, uid):
                raise ActionError("Bots can't be DM targets.")
            if uid not in ids:
                ids.append(uid)
        return ",".join(str(uid) for uid in ids) + "|" + text

    async def run(self, message, payload):
        self.check_cooldown(message)
        ids_part, sep, text = payload.partition("|")
        if not sep or not ids_part.strip() or not text:
            raise ActionError("Invalid dmusers payload.")
        guild = message.guild
        if guild is None:
            raise ActionError("This only works in a server.")
        members = []
        failed = 0
        seen = set()
        for part in ids_part.split(","):
            part = part.strip()
            if not part.isascii() or not part.isdigit():
                continue
            uid = int(part)
            if uid in seen or uid == message.author.id:
                continue
            seen.add(uid)
            member = guild.get_member(uid)
            if member is None:
                failed += 1
                continue
            if getattr(member, "bot", False):
                continue
            members.append(member)
        await _send_bulk_dm(message, members, text, failed)


class DmRoleAction(Action):
    name = "dmrole"
    usage = "dmrole <@role | role name | role id> | <text>"
    description = "DM up to 50 recipients with a role, excluding bots and the invoker."
    allow_in_triggers = False

    async def parse(self, ctx, arg):
        target, text = _split_bulk_args(arg, self.usage)
        if ctx.guild is None:
            raise ActionError("Role actions only work in a server.")
        target = target.strip().strip('"“”')
        try:
            role = await commands.RoleConverter().convert(ctx, target)
        except commands.BadArgument:
            raise ActionError("I couldn't find that role.") from None
        return f"{role.id}|{text}"

    async def run(self, message, payload):
        role_part, sep, text = payload.partition("|")
        role_part = role_part.strip()
        if not sep or not text or not role_part.isascii() or not role_part.isdigit():
            raise ActionError("Invalid dmrole payload.")
        guild = message.guild
        if guild is None:
            raise ActionError("This only works in a server.")
        role = guild.get_role(int(role_part))
        if role is None:
            raise ActionError("That role no longer exists.")
        targets = [
            member
            for member in role.members
            if member.id != message.author.id and not getattr(member, "bot", False)
        ]
        if len(targets) > MAX_ROLE_DM_RECIPIENTS:
            raise ActionError(
                f"That role has too many recipients ({len(targets)}); "
                f"the limit is {MAX_ROLE_DM_RECIPIENTS}."
            )
        if not targets:
            await _send(message, "No one to message in that role.")
            return
        self.check_cooldown(message)
        await _send_bulk_dm(message, targets, text)


class ReactAction(Action):
    name = "react"
    usage = "react <emoji> [emoji ...]"
    description = "React to the message with up to 5 emojis."

    async def parse(self, ctx, arg):
        tokens = arg.split()
        if not 1 <= len(tokens) <= 5:
            raise ActionError(f"Usage: `{self.usage}` (1-5 emojis)")
        if ctx.interaction is not None:
            # Discord's synthetic slash-command message cannot be reacted to.
            reactions = []
            for tok in tokens:
                if _CUSTOM_REACTION_RE.fullmatch(tok):
                    reactions.append(tok.strip("<>").removeprefix("a:").removeprefix(":"))
                elif _UNICODE_REACTION_RE.fullmatch(tok):
                    reactions.append(tok)
                else:
                    raise ActionError(f"I can't use `{tok}` as a reaction.")
            return " ".join(reactions)
        for tok in tokens:  # verify each emoji actually works
            try:
                await ctx.message.add_reaction(tok)
            except discord.HTTPException:
                raise ActionError(f"I can't use `{tok}` as a reaction.") from None
            try:
                await ctx.message.remove_reaction(tok, ctx.me)
            except discord.HTTPException:
                pass
        return " ".join(tokens)

    async def run(self, message, payload):
        for tok in payload.split():
            try:
                await message.add_reaction(tok)
            except discord.HTTPException:
                pass


class RandomAction(Action):
    name = "random"
    usage = "random <option 1> | <option 2> | ..."
    description = "Reply with one random option."

    async def parse(self, ctx, arg):
        arg = await super().parse(ctx, arg)
        options = [o.strip() for o in arg.split("|") if o.strip()]
        if len(options) < 2:
            raise ActionError(f"Usage: `{self.usage}` (at least 2 options)")
        return "|".join(options)

    async def run(self, message, payload):
        await _send(message, render(random.choice(payload.split("|")), message))


def _is_dangerous(role: discord.Role) -> bool:
    return bool(role.permissions.value & DANGEROUS_PERMS.value)


async def _resolve_assignable_role(ctx, arg: str) -> discord.Role:
    """Resolve and validate a role that the bot is allowed to assign."""
    if ctx.guild is None:
        raise ActionError("Role actions only work in a server.")
    try:
        role = await commands.RoleConverter().convert(ctx, arg.strip())
    except commands.BadArgument:
        raise ActionError("I couldn't find that role.") from None
    if role.is_default() or role.managed:
        raise ActionError("That role can't be assigned.")
    if _is_dangerous(role):
        raise ActionError("Roles with moderation/admin permissions can't be used here.")
    if role >= ctx.guild.me.top_role:
        raise ActionError("That role is above my highest role, so I can't assign it.")
    return role


class RoleAction(Action):
    name = "role"
    usage = "role <@role | role name | role id>"
    description = "Toggle a (non-privileged) role on the user."

    async def parse(self, ctx, arg):
        role = await _resolve_assignable_role(ctx, arg)
        return str(role.id)

    async def run(self, message, payload):
        self.check_cooldown(message)
        guild = message.guild
        if guild is None:
            raise ActionError("This only works in a server.")
        role = guild.get_role(int(payload))
        if role is None:
            raise ActionError("That role no longer exists.")
        if _is_dangerous(role) or not role.is_assignable():
            raise ActionError("I can't assign that role.")
        member = message.author
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Dynamic command/trigger")
                await _send(message, f"Removed the **{role.name}** role.")
            else:
                await member.add_roles(role, reason="Dynamic command/trigger")
                await _send(message, f"You now have the **{role.name}** role.")
        except discord.Forbidden:
            raise ActionError("I don't have permission to change that role.") from None


class GiveRoleAction(Action):
    name = "giverole"
    usage = "giverole <@role | role name | role id>"
    description = "Give a (non-privileged) role to the user; never removes it."
    allow_in_triggers = True

    async def parse(self, ctx, arg):
        role = await _resolve_assignable_role(ctx, arg)
        return str(role.id)

    async def run(self, message, payload):
        self.check_cooldown(message)
        guild = message.guild
        if guild is None:
            raise ActionError("This only works in a server.")
        role = guild.get_role(int(payload))
        if role is None:
            raise ActionError("That role no longer exists.")
        if _is_dangerous(role) or not role.is_assignable():
            raise ActionError("I can't assign that role.")
        member = message.author
        if any(r.id == role.id for r in member.roles):
            await _send(message, f"You already have the **{role.name}** role.")
            return
        try:
            await member.add_roles(role, reason="Dynamic command/trigger")
        except discord.Forbidden:
            raise ActionError("I don't have permission to change that role.") from None
        await _send(message, f"You now have the **{role.name}** role.")


def button_allowed(name: str, payload: str) -> bool:
    return name in BUTTON_ACTIONS and name in ACTIONS


def _check_button_target(row, guild_id: int, action: str) -> None:
    if row is None or row["guild_id"] not in (None, guild_id):
        raise ActionError("I couldn't find a command with that name in this server.")
    if not button_allowed(row["action_type"], row["reply_text"]):
        raise ActionError(
            f"`{action}` can't run `{row['action_type']}` commands. "
            "Allowed actions: " + ", ".join(BUTTON_ACTION_ORDER) + "."
        )


def _check_panel_embed(title: str, desc: str) -> None:
    if len(title) > 256:
        raise ActionError("Embed titles are limited to 256 characters.")
    if not desc.strip():
        raise ActionError("The embed needs a description.")
    if len(desc) > MAX_TEXT:
        raise ActionError(f"Text is limited to {MAX_TEXT} characters.")


def _panel_embed(message, title: str, desc: str) -> discord.Embed:
    return discord.Embed(
        title=render(title, message)[:256] if title else None,
        description=render(desc, message),
        colour=discord.Colour.blurple(),
    )


class EmbedButtonAction(Action):
    name = "embedbutton"
    usage = "embedbutton <command> | <button label> | <title> | <description>"
    description = "Post an embed with a button that runs another custom command for whoever presses it."
    allow_in_triggers = False

    async def parse(self, ctx, arg):
        if ctx.guild is None:
            raise ActionError("Embed buttons only work in a server.")
        parts = [part.strip() for part in arg.split("|", 3)]
        if len(parts) != 4:
            raise ActionError(f"Usage: `{self.usage}`")
        command = parts[0].lstrip("!").lower()
        label, title, desc = parts[1], parts[2], parts[3]
        if not NAME_RE.fullmatch(command):
            raise ActionError(
                "Command names must be 1-32 characters: letters, digits, `_` or `-`."
            )
        row = await ctx.bot.db.fetchrow(
            "SELECT action_type, guild_id, reply_text FROM dynamic_commands WHERE name = $1", command
        )
        _check_button_target(row, ctx.guild.id, self.name)
        if not label:
            raise ActionError("The button needs a label.")
        if len(label) > 80:
            raise ActionError("Button labels are limited to 80 characters.")
        _check_panel_embed(title, desc)
        return f"{command}|{label}|{title}|{desc}"

    async def run(self, message, payload, *, panel_name: str | None = None):
        if panel_name is None:
            raise ActionError("Embed buttons need a panel command.")
        self.check_cooldown(message)
        parts = payload.split("|", 3)
        if len(parts) != 4:
            raise ActionError("Invalid embedbutton payload.")
        command, label, title, desc = parts
        embed = _panel_embed(message, title, desc)
        from buttons import CommandButton

        view = discord.ui.View(timeout=None)
        view.add_item(CommandButton(command, panel_name, label))
        await _send(message, embed=embed, view=view)


@dataclass
class Panel:
    mode: str
    title: str
    description: str
    options: list[list[str]]
    revision: str
    version: int

    def __post_init__(self):
        if (type(self.version) is not int or self.version != 1
                or not isinstance(self.revision, str) or not re.fullmatch("[0-9a-f]{16}", self.revision)
                or not isinstance(self.title, str) or not isinstance(self.description, str)):
            raise ActionError("Invalid panel payload.")
        if self.mode not in ("buttons", "select"):
            raise ActionError("Choose `buttons` or `select` for the panel.")
        _check_panel_embed(self.title, self.description)
        if not isinstance(self.options, list) or not 1 <= len(self.options) <= 25:
            raise ActionError("A panel needs 1-25 targets.")
        limit = 80 if self.mode == "buttons" else 100
        seen = set()
        for pair in self.options:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ActionError("Use `target:label` for each option.")
            name, label = pair
            if not isinstance(name, str) or not NAME_RE.fullmatch(name):
                raise ActionError("Invalid panel target name.")
            if name in seen:
                raise ActionError("Panel targets must be distinct.")
            seen.add(name)
            if not isinstance(label, str) or not label.strip() or len(label) > limit:
                raise ActionError(f"Panel labels must be 1-{limit} characters.")

    @classmethod
    def load(cls, payload: str) -> "Panel":
        try:
            return cls(**json.loads(payload))
        except (TypeError, ValueError, RecursionError):
            raise ActionError("Invalid panel payload.") from None

    def target(self, mode, revision, index) -> str:
        if (mode != self.mode or revision != self.revision or not isinstance(index, str)
                or not re.fullmatch(r"0|[1-9][0-9]?", index) or int(index) >= len(self.options)):
            raise ActionError("Invalid panel choice.")
        return self.options[int(index)][0]


class PanelAction(Action):
    name = "panel"
    usage = "panel <buttons|select> | <title> | <description> | <target>:<label> | ..."
    description = "Post buttons or a single-choice menu."
    allow_in_triggers = False

    async def parse(self, ctx, arg, *, panel_name=None):
        if ctx.guild is None:
            raise ActionError("Panels only work in a server.")
        fields = [s.strip().replace(r"\|", "|") for s in re.split(r"(?<!\\)\|", arg)]
        if len(fields) < 4:
            raise ActionError(f"Usage: `{self.usage}`")
        mode, title, desc, *choices = fields
        options = []
        for choice in choices:
            target, _, label = choice.partition(":")
            options.append([target.strip().lstrip("!").lower(), label.strip()])
        panel = Panel(mode, title, desc, options, secrets.token_hex(8), version=1)
        names = [name for name, _ in options]
        if panel_name in names:
            raise ActionError("A panel can't target itself.")
        params = ", ".join(f"${i}" for i in range(1, len(names) + 1))
        rows = await ctx.bot.db.fetch(
            f"SELECT name, action_type, guild_id, reply_text FROM dynamic_commands WHERE name IN ({params})",
            *names,
        )
        targets = {row["name"]: row for row in rows}
        for name in names:
            _check_button_target(targets.get(name), ctx.guild.id, self.name)
        return json.dumps(asdict(panel), ensure_ascii=False)

    async def run(self, message, payload, *, panel_name=None):
        from buttons import panel_view

        if message.guild is None or not panel_name:
            raise ActionError("Panels need a command in a server.")
        panel = Panel.load(payload)
        view = panel_view(panel_name, panel)
        self.check_cooldown(message)
        try:
            await _send(message, embed=_panel_embed(message, panel.title, panel.description), view=view)
        except discord.Forbidden:
            raise ActionError("I need permission to send messages and embed links here.") from None
        except discord.HTTPException:
            raise ActionError("I couldn't post that panel here.") from None


ACTIONS: dict[str, Action] = {
    a.name: a
    for a in (
        ReplyAction(),
        EmbedAction(),
        DmAction(),
        DmUsersAction(),
        DmRoleAction(),
        ReactAction(),
        RandomAction(),
        RoleAction(),
        GiveRoleAction(),
        EmbedButtonAction(),
        PanelAction(),
    )
}


def describe_actions(*, slash: bool = False) -> str:
    lines = [f"`{a.usage}` - {a.description}" for a in ACTIONS.values()]
    lines.append("Placeholders: `{user}` `{username}` `{server}` `{channel}` (filled for the invoking user).")
    lines.append("`dmusers`, `dmrole`, `embedbutton` and `panel` work only in custom commands, not in triggers.")
    lines.append(
        "`embedbutton` and `panel` targets must be `reply`, `embed`, `dm`, `random`, `role` or `giverole`."
    )
    lines.append(
        r"`panel`: 1-25 distinct targets; buttons (5 per row, labels 1-80) or select (pick one, labels 1-100). "
        r"Optional title up to 256; description 1-2000. Escape pipes with `\|`. "
        "Bot admins: post with `!topics` or `/panel post name:topics`; repost after every edit."
    )
    if slash:
        lines.append(
            "Use the `role`, `channel`, or `server_only` options to restrict a command or trigger. "
            "Any restriction also limits it to the server it was added in."
        )
    else:
        lines.append(
            "Restrictions go right after the action name and can be combined: "
            '`--role "VIP"` (any one role is enough), `--channel "general"`, `--server`. '
            "Any restriction also limits the command to the server it was added in. "
            "Use a mention or numeric ID, or quote every name, even a single word."
        )
    return "\n".join(lines)

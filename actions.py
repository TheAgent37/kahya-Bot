"""Action types shared by dynamic commands and message triggers.

Each action validates its arguments once when a command/trigger is created
(`parse`) and executes against a `discord.Message` later (`run`).
"""
import math
import random
import re
import time

import discord
from discord.ext import commands

NO_MENTIONS = discord.AllowedMentions.none()
MAX_TEXT = 2000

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
    "role": 10.0,
}
MAX_COOLDOWN_ENTRIES = 5000
_last_action_run: dict[tuple[int, str], float] = {}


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
        key = (message.author.id, self.name)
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
            await message.author.send(render(payload, message))
        except discord.HTTPException:
            await _send(message, "I couldn't DM you. Check your privacy settings.")


class ReactAction(Action):
    name = "react"
    usage = "react <emoji> [emoji ...]"
    description = "React to the message with up to 5 emojis."

    async def parse(self, ctx, arg):
        tokens = arg.split()
        if not 1 <= len(tokens) <= 5:
            raise ActionError(f"Usage: `{self.usage}` (1-5 emojis)")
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


class RoleAction(Action):
    name = "role"
    usage = "role <@role | role name | role id>"
    description = "Toggle a (non-privileged) role on the user."

    async def parse(self, ctx, arg):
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


ACTIONS: dict[str, Action] = {
    a.name: a
    for a in (ReplyAction(), EmbedAction(), DmAction(), ReactAction(), RandomAction(), RoleAction())
}


def describe_actions() -> str:
    lines = [f"`{a.usage}` - {a.description}" for a in ACTIONS.values()]
    lines.append("Placeholders: `{user}` `{username}` `{server}` `{channel}`")
    lines.append(
        "Restrictions go right after the action name and can be combined: "
        "`--role @Role` (any one role is enough), `--channel #channel`, `--server`. "
        "Any restriction also limits the command to the server it was added in. "
        "Use a mention or ID, or quotes for names with spaces."
    )
    return "\n".join(lines)

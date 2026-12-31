"""Action types shared by dynamic commands and message triggers.

Each action validates its arguments once when a command/trigger is created
(`parse`) and executes against a `discord.Message` later (`run`).
"""
import asyncio
import json
import logging
import math
import random
import re
import time

import discord
import regex
from discord.ext import commands

logger = logging.getLogger("bot.actions")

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
SEQUENCE_ACTIONS = {"reply", "embed", "dm", "random", "role", "giverole", "react"}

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


async def send_action_error(destination, error: ActionError) -> None:
    """A deleted or unwritable channel may also reject the failure notice."""
    try:
        await destination.send(str(error), allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        logger.warning("Could not deliver action failure notice")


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
        return self.validate_text(arg)

    def validate_text(self, arg: str) -> str:
        """Validate text without contacting Discord, including on sequence load."""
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

    def validate_text(self, arg):
        arg = super().validate_text(arg)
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

    async def run(self, message, payload, *, strict=False):
        self.check_cooldown(message)
        try:
            await message.author.send(render(payload, message), allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            reason = "I couldn't DM you. Check your privacy settings."
            if strict:
                raise ActionError(reason) from None
            await _send(message, reason)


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

    def _tokens(self, arg):
        tokens = arg.split()
        if not 1 <= len(tokens) <= 5:
            raise ActionError(f"Usage: `{self.usage}` (1-5 emojis)")
        return tokens

    def validate_text(self, arg):
        reactions = []
        for tok in self._tokens(arg):
            if _CUSTOM_REACTION_RE.fullmatch(tok):
                reactions.append(tok.strip("<>").removeprefix("a:").removeprefix(":"))
            elif _UNICODE_REACTION_RE.fullmatch(tok):
                reactions.append(tok)
            else:
                raise ActionError(f"I can't use `{tok}` as a reaction.")
        return " ".join(reactions)

    async def parse(self, ctx, arg, *, syntax_only=False):
        if syntax_only or ctx.interaction is not None:
            return self.validate_text(arg)
        tokens = self._tokens(arg)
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

    async def run(self, message, payload, *, strict=False):
        for tok in payload.split():
            try:
                await message.add_reaction(tok)
            except discord.HTTPException:
                if strict:
                    raise ActionError("I couldn't add a reaction.") from None


class RandomAction(Action):
    name = "random"
    usage = "random <option 1> | <option 2> | ..."
    description = "Reply with one random option."

    def validate_text(self, arg):
        arg = super().validate_text(arg)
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


def _split_steps(arg: str) -> list[str]:
    """Only semicolons and backslashes need escaping; leave pipes to the child."""
    steps = [""]
    chars = iter(arg)
    for char in chars:
        if char == ";":
            steps.append("")
        elif char == "\\":
            escaped = next(chars, "")
            steps[-1] += escaped if escaped in (";", "\\") else "\\" + escaped
        else:
            steps[-1] += char
    return steps


def _sequence_steps(payload: str) -> list[tuple[Action, str]]:
    """Decode the entire v1 array before allowing the first side effect."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError, RecursionError):
        raise ActionError("Invalid sequence payload.") from None
    if (not isinstance(data, list) or len(data) != 2 or type(data[0]) is not int
            or data[0] != 1 or not isinstance(data[1], list) or not 2 <= len(data[1]) <= 5):
        raise ActionError("Invalid sequence payload.")
    # Count the shortest possible source, not JSON overhead. A one-character
    # role name may have expanded into a much longer ID during creation.
    minimum_length = len(data[1]) - 1
    steps = []
    for index, step in enumerate(data[1], 1):
        error = ActionError(f"Step {index} is invalid or no longer allowed.")
        if not isinstance(step, list) or len(step) != 2 or not all(isinstance(s, str) for s in step):
            raise error
        name, text = step
        action = ACTIONS.get(name)
        if name not in SEQUENCE_ACTIONS or action is None:
            raise error
        minimum_length += len(name) + 1
        if name in ("role", "giverole"):
            # Role existence and permissions are live checks in the child's run().
            if not re.fullmatch(r"[1-9][0-9]{0,19}", text) or int(text) >= 2**64:
                raise error
            minimum_length += 1
        else:
            minimum_length += len(text) + text.count(";")
            try:
                canonical = action.validate_text(text)
            except ActionError:
                raise error from None
            if canonical != text:
                raise error
        if minimum_length > MAX_TEXT:
            raise error
        steps.append((action, text))
    return steps


def check_action(name: str, payload: str, *, interaction=False, trigger=False) -> None:
    """Apply the caller's policy to every leaf, including after a stored edit."""
    action = ACTIONS.get(name)
    if action is None:
        raise ActionError("Unknown action type.")
    steps = _sequence_steps(payload) if name == "sequence" else [(action, payload)]
    for index, (child, _) in enumerate(steps, 1):
        if interaction and child.name not in BUTTON_ACTIONS:
            raise ActionError(f"Step {index} can't run from an interaction.")
        if trigger and not child.allow_in_triggers:
            raise ActionError(f"Step {index} ({child.name}) can't be used in triggers.")


def button_allowed(name: str, payload: str) -> bool:
    try:
        check_action(name, payload, interaction=True)
    except ActionError:
        return False
    return True


class SequenceAction(Action):
    name = "sequence"
    usage = "sequence <action> <args> ; <action> <args> ..."
    description = "Run 2–5 steps in order (2000 characters total)."

    async def parse(self, ctx, arg):
        if len(arg) > MAX_TEXT:
            raise ActionError(f"Sequences are limited to {MAX_TEXT} characters.")
        parts = _split_steps(arg)
        if not 2 <= len(parts) <= 5:
            raise ActionError("A sequence needs 2–5 steps.")
        steps = []
        for index, part in enumerate(parts, 1):
            fields = part.split(maxsplit=1)
            if not fields:
                raise ActionError(f"Step {index} is empty.")
            name = fields[0].lower()
            action = ACTIONS.get(name)
            if name not in SEQUENCE_ACTIONS or action is None:
                raise ActionError(f"Step {index}: this action isn't allowed in a sequence.")
            args = fields[1].strip() if len(fields) > 1 else ""
            try:
                if isinstance(action, ReactAction):
                    # Never probe a reaction while validating a multi-step edit.
                    text = await action.parse(ctx, args, syntax_only=True)
                else:
                    text = await action.parse(ctx, args)
            except ActionError as exc:
                raise ActionError(f"Step {index} ({name}): {exc}"[:MAX_TEXT]) from None
            steps.append([name, text])
        return json.dumps([1, steps], ensure_ascii=False)

    async def run(self, message, payload):
        for index, (action, text) in enumerate(_sequence_steps(payload), 1):
            try:
                if isinstance(action, (DmAction, ReactAction)):
                    await action.run(message, text, strict=True)
                else:
                    await action.run(message, text)
            except Exception as exc:
                logger.warning("Sequence step %d (%s) failed: %s", index, action.name, type(exc).__name__)
                reason = str(exc) if isinstance(exc, ActionError) else "I couldn't complete this action."
                completed = ""
                if index == 2:
                    completed = " Step 1 completed."
                elif index > 2:
                    completed = f" Steps 1–{index - 1} completed."
                raise ActionError(f"Step {index} ({action.name}) failed: {reason}{completed}") from None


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
            "SELECT action_type, reply_text, guild_id FROM dynamic_commands WHERE name = $1", command
        )
        if row is None or (
            row["guild_id"] is not None and row["guild_id"] != ctx.guild.id
        ):
            raise ActionError("I couldn't find a command with that name in this server.")
        if not button_allowed(row["action_type"], row["reply_text"]):
            raise ActionError(
                f"`embedbutton` can't run `{row['action_type']}` commands. "
                "Allowed actions: " + ", ".join(BUTTON_ACTION_ORDER) + ", or a sequence of them."
            )
        if not label:
            raise ActionError("The button needs a label.")
        if len(label) > 80:
            raise ActionError("Button labels are limited to 80 characters.")
        if len(title) > 256:
            raise ActionError("Embed titles are limited to 256 characters.")
        if not desc:
            raise ActionError("The embed needs a description.")
        if len(desc) > MAX_TEXT:
            raise ActionError(f"Text is limited to {MAX_TEXT} characters.")
        return f"{command}|{label}|{title}|{desc}"

    async def run(self, message, payload, *, panel_name: str | None = None):
        if panel_name is None:
            raise ActionError("Embed buttons need a panel command.")
        self.check_cooldown(message)
        parts = payload.split("|", 3)
        if len(parts) != 4:
            raise ActionError("Invalid embedbutton payload.")
        command, label, title, desc = parts
        embed = discord.Embed(
            title=render(title, message)[:256] if title else None,
            description=render(desc, message),
            colour=discord.Colour.blurple(),
        )
        from buttons import CommandButton

        view = discord.ui.View(timeout=None)
        view.add_item(CommandButton(command, panel_name, label))
        await _send(message, embed=embed, view=view)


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
        SequenceAction(),
    )
}


def describe_actions(*, slash: bool = False) -> str:
    lines = [f"`{a.usage}` - {a.description}" for a in ACTIONS.values()]
    lines.append("Placeholders: `{user}` `{username}` `{server}` `{channel}` (filled for the invoking user).")
    lines.append("`dmusers`, `dmrole` and `embedbutton` work only in custom commands, not in triggers.")
    lines.append(
        "`embedbutton` and `/run` allow `reply`, `embed`, `dm`, `random`, `role`, `giverole` "
        "or a sequence of those actions. Prefix and trigger sequences also allow `react`."
    )
    lines.append(
        r"`sequence dm Welcome\; enjoy! ; reply Done` — use `\;` for a literal semicolon. "
        "Keep `|` inside embeds or random choices. Put restrictions before step 1. "
        "An error or cooldown stops the sequence; completed effects stay. No retries."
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

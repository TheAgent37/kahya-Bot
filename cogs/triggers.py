from __future__ import annotations  # field `regex` shadows the module inside the class body

import asyncio
import logging
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Optional

import discord
import regex
from discord import app_commands
from discord.ext import commands

from actions import ACTIONS, NO_MENTIONS, ActionError, check_action, send_action_error
from checks import admin_only, is_admin
from scope import (
    channel_allowed,
    clip_lines,
    describe_scope,
    matches_filter,
    parse_filter,
    scope_from_args,
)

logger = logging.getLogger("bot.triggers")

MATCH_TYPES = ("contains", "word", "exact", "starts", "regex")
COOLDOWN = 5.0          # seconds, per trigger per channel
MAX_PATTERN = 100
MAX_SCAN = 500          # only the first N characters of a message are matched
MAX_PER_GUILD = 50
REGEX_TIMEOUT = 0.05    # seconds; bounds regex backtracking on every match
REGEX_PROBES = ("a" * 30 + "!", "ab" * 30)


def _compile(match_type: str, pattern: str) -> regex.Pattern | None:
    if match_type == "regex":
        compiled = regex.compile(pattern, regex.IGNORECASE)
        _check_regex_speed(compiled)
        return compiled
    if match_type == "word":
        return regex.compile(r"(?<!\w)" + regex.escape(pattern) + r"(?!\w)", regex.IGNORECASE)
    return None


def _check_regex_speed(compiled: regex.Pattern) -> None:
    """Reject patterns that take too long on simple adversarial inputs."""
    for sample in REGEX_PROBES:
        try:
            compiled.search(sample, timeout=REGEX_TIMEOUT)
        except TimeoutError:
            raise ActionError("Invalid or too slow regex") from None


@dataclass(slots=True)
class Trigger:
    id: int
    guild_id: int
    match_type: str
    pattern: str
    action_type: str
    payload: str
    regex: regex.Pattern | None = None
    required_roles: list[int] = field(default_factory=list)
    channel_ids: list[int] = field(default_factory=list)

    def matches(self, content: str) -> bool:
        text = content[:MAX_SCAN]
        if self.regex is not None:
            try:
                return self.regex.search(text, timeout=REGEX_TIMEOUT) is not None
            except TimeoutError:
                logger.warning("Trigger %s regex timed out", self.id)
                return False
        text, pat = text.casefold(), self.pattern.casefold()
        if self.match_type == "exact":
            return text.strip() == pat
        if self.match_type == "starts":
            return text.startswith(pat)
        return pat in text


class Triggers(commands.Cog, description="Manage automatic message triggers."):
    """Auto-responses fired by message content (no prefix needed).

    Triggers always belong to the server they were added in.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._cache: dict[int, list[Trigger]] = {}
        self._add_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_fired: dict[tuple[int, int], float] = {}

    # -------------------------------------------------------------- lifecycle
    async def cog_load(self) -> None:
        rows = await self.bot.db.fetch(
            "SELECT id, guild_id, match_type, pattern, action_type, payload, "
            "required_roles, channel_ids FROM dynamic_triggers ORDER BY id"
        )
        for guild_id, count in Counter(row["guild_id"] for row in rows).items():
            if count > MAX_PER_GUILD:
                logger.warning("Guild %s has %d stored triggers (limit %d)", guild_id, count, MAX_PER_GUILD)
        for row in rows:
            try:
                check_action(row["action_type"], row["payload"], trigger=True)
            except ActionError:
                logger.warning("Skipped trigger %s (invalid or disallowed action)", row["id"])
                continue
            try:
                trig = Trigger(**dict(row), regex=_compile(row["match_type"], row["pattern"]))
            except regex.error:
                logger.warning("Skipped trigger %s (invalid regex)", row["id"])
                continue
            except ActionError:
                logger.warning("Skipped trigger %s (regex too slow)", row["id"])
                continue
            self._cache.setdefault(trig.guild_id, []).append(trig)
        logger.info("Loaded %d triggers", sum(len(v) for v in self._cache.values()))

    # --------------------------------------------------------------- listener
    @commands.Cog.listener()
    async def on_message(self, message) -> None:
        if message.author.bot or message.guild is None or not message.content:
            return
        triggers = self._cache.get(message.guild.id)  # only this server's triggers
        if not triggers:
            return
        ctx = await self.bot.get_context(message)
        if ctx.valid:  # it's a real command, don't also trigger
            return

        for trig in triggers:
            if not trig.matches(message.content):
                continue
            if not channel_allowed(message.channel, trig.channel_ids):
                continue
            if trig.required_roles and not any(
                r.id in trig.required_roles for r in message.author.roles
            ):
                continue
            now = time.monotonic()
            key = (trig.id, message.channel.id)
            if now - self._last_fired.get(key, 0.0) < COOLDOWN:
                return
            if len(self._last_fired) > 2000:
                self._last_fired.clear()
            self._last_fired[key] = now

            try:
                check_action(trig.action_type, trig.payload, trigger=True)
            except ActionError:
                return
            try:
                await ACTIONS[trig.action_type].run(message, trig.payload)
            except ActionError as exc:
                await send_action_error(message.channel, exc)
            except Exception:
                logger.exception("Trigger %s failed", trig.id)
                await self.bot.write_log("ERROR", f"trigger:{trig.id}", message.author.id)
                return
            await self.bot.write_log("INFO", f"trigger:{trig.id}", message.author.id)
            return  # first match wins

    # --------------------------------------------------------------- commands
    @commands.hybrid_group(name="trigger")
    async def trigger_group(self, ctx: commands.Context) -> None:
        """Manage message triggers."""
        p = ctx.clean_prefix
        await ctx.send(
            f'Usage: `{p}trigger add <match> <pattern> <action> [--role "VIP"] [--channel "general"] <args>` | '
            f"`{p}trigger remove <id>` | `{p}trigger list [server/role/channel id]`\n"
            f"Match types: {', '.join(f'`{m}`' for m in MATCH_TYPES)}. "
            f'Quote patterns with spaces: `{p}trigger add word "good morning" reply Hi {{user}}!`\n'
            f"Actions and restrictions: see `{p}command actions`. Triggers only work in the server they were added in."
        )

    @trigger_group.command(name="add", usage="<match> <pattern> <action> <args>", description="Add a message trigger.")
    @app_commands.guild_only()
    @app_commands.describe(args="Arguments for the selected action", role="Required role",
                           channel="Allowed channel", server_only="Triggers are always server-specific")
    @app_commands.choices(
        match=[app_commands.Choice(name=name, value=name) for name in MATCH_TYPES],
        action=[app_commands.Choice(name=a.name, value=a.name) for a in ACTIONS.values() if a.allow_in_triggers],
    )
    @admin_only(guild_only=True)
    async def add(
        self, ctx: commands.Context, match: str, pattern: str, action: str, *, args: str,
        role: Optional[discord.Role] = None,
        channel: Optional[discord.abc.GuildChannel] = None,
        server_only: bool = False,
    ) -> None:
        """Add a trigger: trigger add <match> <pattern> <action> [--role ..] [--channel ..] <args>"""
        match = match.lower()
        if match not in MATCH_TYPES:
            await ctx.send("Match type must be one of: " + ", ".join(f"`{m}`" for m in MATCH_TYPES))
            return
        pattern = pattern.strip()
        if not pattern or len(pattern) > MAX_PATTERN:
            await ctx.send(f"Pattern must be 1-{MAX_PATTERN} characters.")
            return
        try:
            compiled = _compile(match, pattern)
        except regex.error as exc:
            await ctx.send(f"Invalid regex: {exc}", allowed_mentions=NO_MENTIONS)
            return
        except ActionError as exc:
            await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)
            return
        action_obj = ACTIONS.get(action.lower())
        if action_obj is None:
            await ctx.send(
                f"Unknown action `{action}`. Available: " + ", ".join(f"`{n}`" for n in ACTIONS)
            )
            return
        if not action_obj.allow_in_triggers:
            await ctx.send(
                f"The `{action_obj.name}` action can't be used in triggers.",
                allowed_mentions=NO_MENTIONS,
            )
            return
        try:
            async with self._add_locks[ctx.guild.id]:
                if len(self._cache.get(ctx.guild.id, [])) >= MAX_PER_GUILD:
                    raise ActionError(f"This server already has {MAX_PER_GUILD} triggers.")
                scope, args = await scope_from_args(ctx, args, role, channel, server_only)
                payload = await action_obj.parse(ctx, args)
                check_action(action_obj.name, payload, trigger=True)
                trig_id = await self.bot.db.fetchval(
                    """
                    INSERT INTO dynamic_triggers
                        (guild_id, match_type, pattern, action_type, payload, created_by,
                         required_roles, channel_ids)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id
                    """,
                    ctx.guild.id, match, pattern, action_obj.name, payload, ctx.author.id,
                    scope.role_ids, scope.channel_ids,
                )
                self._cache.setdefault(ctx.guild.id, []).append(
                    Trigger(
                        trig_id, ctx.guild.id, match, pattern, action_obj.name, payload,
                        compiled, scope.role_ids, scope.channel_ids,
                    )
                )
        except ActionError as exc:
            await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)
            return

        extra = f" ({scope.summary()})" if scope.summary() else ""
        await ctx.send(f"Trigger `#{trig_id}` added{extra}.")

    @trigger_group.command(name="remove")
    @admin_only()
    async def remove(self, ctx: commands.Context, trigger_id: int) -> None:
        """Remove a trigger by id (admins: own server; bot owner: any server)."""
        if await ctx.bot.is_owner(ctx.author):
            result = await self.bot.db.execute(
                "DELETE FROM dynamic_triggers WHERE id = $1", trigger_id
            )
        else:
            result = 0
            if ctx.guild is not None:
                # Guard server ownership in the DELETE itself so the check is atomic.
                result = await self.bot.db.execute(
                    "DELETE FROM dynamic_triggers WHERE id = $1 AND guild_id = $2",
                    trigger_id,
                    ctx.guild.id,
                )
            if result == 0:
                existing = await self.bot.db.fetchrow(
                    "SELECT guild_id FROM dynamic_triggers WHERE id = $1", trigger_id
                )
                if existing is not None:
                    await ctx.send("Only the bot owner can remove a trigger from another server.")
                    return
        if result == 0:
            await ctx.send(f"No trigger `#{trigger_id}`.")
            return
        # The deleted trigger may belong to any guild when the owner removed it.
        for trigs in self._cache.values():
            trigs[:] = [t for t in trigs if t.id != trigger_id]
        await ctx.send(f"Trigger `#{trigger_id}` removed.")

    @trigger_group.command(name="list")
    async def list_(self, ctx: commands.Context, target: Optional[str] = None) -> None:
        """List triggers, optionally only those using a server/role/channel ID."""
        try:
            filter_id = parse_filter(target)
        except ActionError as exc:
            await ctx.send(str(exc))
            return

        admin = await is_admin(ctx)
        lines = []
        for gid, trigs in sorted(self._cache.items()):
            # Non-admins only see the triggers of the server they're in.
            if not admin and (ctx.guild is None or gid != ctx.guild.id):
                continue
            for t in trigs:
                if filter_id is not None and not matches_filter(
                    filter_id, gid, t.required_roles, t.channel_ids
                ):
                    continue
                scope_txt = describe_scope(gid, t.required_roles, t.channel_ids)
                lines.append(
                    f"`#{t.id}` {t.match_type} `{t.pattern}` -> {t.action_type} - {scope_txt}"
                )
        if not lines:
            await ctx.send("No triggers found.")
            return
        await ctx.send(clip_lines(lines, "Triggers:"), allowed_mentions=NO_MENTIONS)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Triggers(bot))

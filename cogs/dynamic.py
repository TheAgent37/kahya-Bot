import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from discord.ext import commands

from actions import ACTIONS, NO_MENTIONS, ActionError, describe_actions
from checks import admin_only, is_admin
from errors import OutOfScope
from scope import (
    channel_allowed,
    clip_lines,
    describe_scope,
    extract_flags,
    matches_filter,
    parse_filter,
)

logger = logging.getLogger("bot.dynamic")

NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


@dataclass(slots=True)
class CommandScope:
    guild_id: int | None = None
    role_ids: set[int] = field(default_factory=set)
    channel_ids: set[int] = field(default_factory=set)


class Dynamic(commands.Cog):
    """Database-backed commands registered at runtime."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._registered: set[str] = set()
        self._scopes: dict[str, CommandScope] = {}

    # -------------------------------------------------------------- lifecycle
    async def cog_load(self) -> None:
        rows = await self.bot.db.fetch(
            "SELECT name, guild_id, required_roles, channel_ids FROM dynamic_commands"
        )
        for row in rows:
            if not self._register(
                row["name"], row["guild_id"], row["required_roles"], row["channel_ids"]
            ):
                logger.warning("Skipped dynamic command %r (name conflict)", row["name"])
        logger.info("Registered %d dynamic commands", len(self._registered))

    async def cog_unload(self) -> None:
        for name in list(self._registered):
            self._unregister(name)

    # ---------------------------------------------------------------- helpers
    def _is_free(self, name: str) -> bool:
        return name in self._registered or self.bot.get_command(name) is None

    def _make_callback(self, name: str):
        db = self.bot.db

        async def callback(ctx: commands.Context) -> None:
            row = await db.fetchrow(
                "SELECT action_type, reply_text FROM dynamic_commands WHERE name = $1", name
            )
            if row is None:
                await ctx.send("That command no longer exists.")
                return
            action = ACTIONS.get(row["action_type"])
            if action is None:
                await ctx.send("This command uses an unknown action type.")
                return
            try:
                await action.run(ctx.message, row["reply_text"])
            except ActionError as exc:
                await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)

        return callback

    def _make_check(self, name: str):
        def predicate(ctx: commands.Context) -> bool:
            scope = self._scopes.get(name)
            if scope is None:
                return True
            # Wrong server/channel: pretend the command doesn't exist here.
            if scope.guild_id is not None and (ctx.guild is None or ctx.guild.id != scope.guild_id):
                raise OutOfScope()
            if not channel_allowed(ctx.channel, scope.channel_ids):
                raise OutOfScope()
            if scope.role_ids:
                held = {r.id for r in getattr(ctx.author, "roles", [])}
                if not held & scope.role_ids:
                    raise commands.MissingAnyRole(sorted(scope.role_ids))
            return True

        return predicate

    def _register(self, name: str, guild_id=None, role_ids=(), channel_ids=()) -> bool:
        if not self._is_free(name):
            return False
        if name in self._registered:
            self.bot.remove_command(name)
        self._scopes[name] = CommandScope(guild_id, set(role_ids), set(channel_ids))
        callback = commands.cooldown(1, 3.0, commands.BucketType.user)(
            self._make_callback(name)
        )
        cmd = commands.Command(
            callback,
            name=name,
            help="Custom command.",
            extras={"dynamic": True},
            checks=[self._make_check(name)],
        )
        self.bot.add_command(cmd)
        self._registered.add(name)
        return True

    def _unregister(self, name: str) -> None:
        if name in self._registered:
            self.bot.remove_command(name)
            self._registered.discard(name)
            self._scopes.pop(name, None)

    # --------------------------------------------------------------- commands
    @commands.group(name="command", invoke_without_command=True)
    async def command_group(self, ctx: commands.Context) -> None:
        """Manage custom commands."""
        p = ctx.clean_prefix
        await ctx.send(
            f"Usage: `{p}command add <name> <action> [--role @Role] [--channel #chan] [--server] <args>` | "
            f"`{p}command remove <name>` | `{p}command list [server/role/channel id]` | "
            f"`{p}command actions`"
        )

    @command_group.command(name="add")
    @admin_only(guild_only=True)
    async def add(self, ctx: commands.Context, name: str, action: str, *, args: str) -> None:
        """Add or update: command add <name> <action> [--role ..] [--channel ..] [--server] <args>"""
        name = name.lower().lstrip("!")
        action_obj = ACTIONS.get(action.lower())
        if action_obj is None:
            await ctx.send(
                f"Unknown action `{action}`. Available: " + ", ".join(f"`{n}`" for n in ACTIONS)
            )
            return
        if not NAME_RE.fullmatch(name):
            await ctx.send("Names must be 1-32 characters: letters, digits, `_` or `-`.")
            return
        if not self._is_free(name):
            await ctx.send(f"`{ctx.clean_prefix}{name}` conflicts with a built-in command.")
            return
        is_owner = await ctx.bot.is_owner(ctx.author)
        existing = await self.bot.db.fetchrow(
            "SELECT guild_id FROM dynamic_commands WHERE name = $1", name
        )
        if existing is not None and existing["guild_id"] != ctx.guild.id and not is_owner:
            await ctx.send("That name is already used by another server.")
            return
        try:
            scope, args = await extract_flags(ctx, args)
            payload = await action_obj.parse(ctx, args)
        except ActionError as exc:
            await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)
            return

        # Only the bot owner may create global commands. Other admins' commands are
        # always pinned to their server, so they can still edit or remove them later
        # (ownership is decided by guild_id).
        guild_id = ctx.guild.id if (scope.guild_bound or not is_owner) else None
        await self.bot.db.execute(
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
            name,
            action_obj.name,
            payload,
            scope.role_ids,
            guild_id,
            scope.channel_ids,
        )
        self._register(name, guild_id, scope.role_ids, scope.channel_ids)
        extra = f", {scope.summary()}" if scope.summary() else ""
        await ctx.send(f"Command `{ctx.clean_prefix}{name}` saved ({action_obj.name}{extra}).")

    @command_group.command(name="remove")
    @admin_only(guild_only=True)
    async def remove(self, ctx: commands.Context, name: str) -> None:
        """Remove a custom command."""
        name = name.lower().lstrip("!")
        if await ctx.bot.is_owner(ctx.author):
            result = await self.bot.db.execute(
                "DELETE FROM dynamic_commands WHERE name = $1", name
            )
        else:
            # Guard ownership in the DELETE itself so the check is atomic.
            result = await self.bot.db.execute(
                "DELETE FROM dynamic_commands WHERE name = $1 AND guild_id = $2",
                name,
                ctx.guild.id,
            )
            if result == 0:
                existing = await self.bot.db.fetchrow(
                    "SELECT guild_id FROM dynamic_commands WHERE name = $1", name
                )
                if existing is not None:
                    await ctx.send(
                        "Only the bot owner can remove a global command or "
                        "another server's command."
                    )
                    return
        if result == 0:
            await ctx.send(f"No custom command named `{ctx.clean_prefix}{name}`.")
            return
        self._unregister(name)
        await ctx.send(f"Command `{ctx.clean_prefix}{name}` removed.")

    @command_group.command(name="list")
    async def list_(self, ctx: commands.Context, target: Optional[str] = None) -> None:
        """List custom commands, optionally only those using a server/role/channel ID."""
        try:
            filter_id = parse_filter(target)
        except ActionError as exc:
            await ctx.send(str(exc))
            return

        rows = await self.bot.db.fetch(
            "SELECT name, action_type, guild_id, required_roles, channel_ids "
            "FROM dynamic_commands ORDER BY name"
        )
        admin = await is_admin(ctx)
        p = ctx.clean_prefix
        lines = []
        for r in rows:
            gid = r["guild_id"]
            # Non-admins only see global commands and the ones of the current server.
            if not admin and gid is not None and (ctx.guild is None or gid != ctx.guild.id):
                continue
            if filter_id is not None and not matches_filter(
                filter_id, gid, r["required_roles"], r["channel_ids"]
            ):
                continue
            scope_txt = describe_scope(gid, r["required_roles"], r["channel_ids"])
            lines.append(
                f"`{p}{r['name']}` ({r['action_type']})" + (f" - {scope_txt}" if scope_txt else "")
            )
        if not lines:
            await ctx.send("No custom commands found.")
            return
        await ctx.send(clip_lines(lines, "Custom commands:"), allowed_mentions=NO_MENTIONS)

    @command_group.command(name="actions")
    async def show_actions(self, ctx: commands.Context) -> None:
        """Show the available action types."""
        await ctx.send(describe_actions(), allowed_mentions=NO_MENTIONS)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Dynamic(bot))

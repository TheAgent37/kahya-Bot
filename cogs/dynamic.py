import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from actions import (
    ACTIONS,
    NAME_RE,
    NO_MENTIONS,
    ActionError,
    EmbedButtonAction,
    Panel,
    PanelAction,
    button_allowed,
    describe_actions,
)
from buttons import CommandButton, InteractionMessage, PanelButton, PanelSelect
from checks import admin_only, is_admin
from db import save_command
from errors import NotAuthorized, OutOfScope
from scope import (
    channel_allowed,
    clip_lines,
    describe_scope,
    matches_filter,
    parse_filter,
    scope_from_args,
)

logger = logging.getLogger("bot.dynamic")

BUTTON_THROTTLE = 3.0
MAX_BUTTON_THROTTLE_ENTRIES = 5000
_last_button_use: dict[tuple[int, str], float] = {}


@dataclass(slots=True)
class CommandScope:
    guild_id: int | None = None
    role_ids: set[int] = field(default_factory=set)
    channel_ids: set[int] = field(default_factory=set)

    @classmethod
    def from_row(cls, row: dict) -> "CommandScope":
        return cls(row["guild_id"], set(row["required_roles"] or ()), set(row["channel_ids"] or ()))


def _check_scope(scope, guild, channel, member) -> None:
    """Raise the same check failures for prefix commands and interactions."""
    if scope is None:
        return
    if scope.guild_id is not None and (guild is None or guild.id != scope.guild_id):
        raise OutOfScope()
    if not channel_allowed(channel, scope.channel_ids):
        raise OutOfScope()
    if scope.role_ids:
        held = {r.id for r in getattr(member, "roles", [])}
        if not held & scope.role_ids:
            raise commands.MissingAnyRole(sorted(scope.role_ids))


class Dynamic(commands.Cog, description="Manage custom commands created at runtime."):
    """Database-backed commands registered at runtime."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._registered: set[str] = set()
        self._scopes: dict[str, CommandScope] = {}

    # -------------------------------------------------------------- lifecycle
    async def cog_load(self) -> None:
        rows = await self.bot.db.fetch(
            "SELECT name, action_type, guild_id, required_roles, channel_ids FROM dynamic_commands"
        )
        for row in rows:
            if not self._register(
                row["name"], row["guild_id"], row["required_roles"], row["channel_ids"], row["action_type"]
            ):
                logger.warning("Skipped dynamic command %r (name conflict)", row["name"])
        self.bot.add_dynamic_items(CommandButton, PanelButton, PanelSelect)
        logger.info("Registered %d dynamic commands", len(self._registered))

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(CommandButton, PanelButton, PanelSelect)
        for name in list(self._registered):
            self._unregister(name)

    # ---------------------------------------------------------------- helpers
    def describe_command_scope(self, name: str) -> str:
        scope = self._scopes.get(name)
        if scope is None:
            return ""
        return describe_scope(scope.guild_id, scope.role_ids, scope.channel_ids)

    def _is_free(self, name: str) -> bool:
        return name in self._registered or self.bot.get_command(name) is None

    async def _load_command(self, name: str):
        return await self.bot.db.fetchrow(
            "SELECT action_type, reply_text, guild_id, required_roles, channel_ids "
            "FROM dynamic_commands WHERE name = $1", name,
        )

    async def _post_panel(self, ctx, name, row=None):
        if not await is_admin(ctx):
            raise NotAuthorized()
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        if row is None:
            row = await self._load_command(name)
        if row is None or row["action_type"] != "panel" or ctx.channel is None:
            raise OutOfScope()
        _check_scope(CommandScope.from_row(row), ctx.guild, ctx.channel, ctx.author)
        if not hasattr(ctx.channel, "permissions_for") or ctx.me is None:
            raise OutOfScope()
        perms = ctx.channel.permissions_for(ctx.me)
        can_send = perms.send_messages_in_threads if isinstance(ctx.channel, discord.Thread) else perms.send_messages
        if not can_send or not perms.embed_links:
            raise ActionError("I need permission to send messages and embed links here.")
        await ACTIONS["panel"].run(ctx.message, row["reply_text"], panel_name=name)

    def _make_callback(self, name: str):
        async def callback(ctx: commands.Context) -> None:
            row = await self._load_command(name)
            if row is None:
                await ctx.send("That command no longer exists.")
                return
            action = ACTIONS.get(row["action_type"])
            if action is None:
                await ctx.send("This command uses an unknown action type.")
                return
            try:
                if isinstance(action, PanelAction):
                    await self._post_panel(ctx, name, row)
                elif isinstance(action, EmbedButtonAction):
                    await action.run(ctx.message, row["reply_text"], panel_name=name)
                else:
                    await action.run(ctx.message, row["reply_text"])
            except ActionError as exc:
                try:
                    await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)
                except discord.HTTPException:
                    # A channel that rejected a panel may also reject the explanation.
                    logger.info("Could not send error reply for %s in channel %s", name, ctx.channel.id)

        return callback

    def _make_check(self, name: str):
        def predicate(ctx: commands.Context) -> bool:
            _check_scope(self._scopes.get(name), ctx.guild, ctx.channel, ctx.author)
            return True

        return predicate

    async def _interaction_reply(self, interaction: discord.Interaction, content: str) -> None:
        try:
            await interaction.followup.send(content, ephemeral=True, allowed_mentions=NO_MENTIONS)
        except discord.NotFound:
            logger.info("Interaction %s expired", interaction.id)
        except discord.HTTPException:
            logger.exception("Failed to send interaction response")

    async def _defer_button(self, interaction: discord.Interaction) -> bool:
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            return True
        except discord.NotFound:
            logger.info("Button interaction expired for %s", interaction.id)
        except discord.HTTPException:
            logger.exception("Failed to defer button interaction")
        return False

    async def handle_button(
        self, interaction: discord.Interaction, name: str, panel_name: str
    ) -> None:
        """Run the target command as the presser of a persistent button."""
        if not await self._defer_button(interaction):
            return
        await self._run_interaction(
            interaction, name, source="button", panel_name=panel_name
        )

    async def handle_panel(self, interaction, panel_name, revision, mode, index):
        if not await self._defer_button(interaction):
            return
        if interaction.guild is None or interaction.channel is None:
            await self._interaction_reply(interaction, "This only works in a server.")
            return
        try:
            row = await self._load_command(panel_name)
            if row is None or row["action_type"] != "panel":
                raise ActionError("Missing panel.")
            _check_scope(CommandScope.from_row(row), interaction.guild, interaction.channel, interaction.user)
            name = Panel.load(row["reply_text"]).target(mode, revision, index)
        except ActionError:
            await self._interaction_reply(interaction, "This panel is no longer available.")
        except OutOfScope:
            await self._interaction_reply(interaction, "This isn't available here.")
        except commands.MissingAnyRole:
            await self._interaction_reply(interaction, "You don't have the required role.")
        except Exception:
            logger.exception("Failed to load panel %s", panel_name)
            await self._interaction_reply(interaction, "Something went wrong while running that command.")
            await self.bot.write_log("ERROR", f"panel:{panel_name}", interaction.user.id)
        else:
            await self._run_interaction(interaction, name, source="button")

    async def _run_interaction(
        self,
        interaction: discord.Interaction,
        name: str,
        *,
        source: str,
        panel_name: str | None = None,
    ) -> None:
        slash = source == "run"
        log_name = f"{source}:{name}"
        guild = interaction.guild
        if guild is None:
            if slash:
                raise commands.NoPrivateMessage()
            await self._interaction_reply(interaction, "This only works in a server.")
            return

        user = interaction.user
        now = time.monotonic()
        key = (user.id, name)
        last = _last_button_use.get(key)
        if last is not None and now - last < BUTTON_THROTTLE:
            await self._interaction_reply(interaction, "Slow down a little.")
            return
        if len(_last_button_use) >= MAX_BUTTON_THROTTLE_ENTRIES:
            cutoff = now - BUTTON_THROTTLE
            for stale in [k for k, t in _last_button_use.items() if t <= cutoff]:
                del _last_button_use[stale]
            if len(_last_button_use) >= MAX_BUTTON_THROTTLE_ENTRIES:
                _last_button_use.clear()
        _last_button_use[key] = now

        panel = None
        try:
            if panel_name is None:
                # New panels already checked their revision and scope to resolve the target.
                target = await self._load_command(name)
            else:
                rows = await self.bot.db.fetch(
                    "SELECT name, action_type, reply_text, guild_id, required_roles, channel_ids "
                    "FROM dynamic_commands WHERE name IN ($1, $2)",
                    panel_name,
                    name,
                )
                commands_by_name = {row["name"]: row for row in rows}
                panel = commands_by_name.get(panel_name)
                target = commands_by_name.get(name)
        except Exception:
            if slash:
                raise
            logger.exception("Failed to load panel %s or button target %s", panel_name, name)
            await self._interaction_reply(
                interaction, "Something went wrong while running that command."
            )
            await self.bot.write_log("ERROR", log_name, user.id)
            return

        if slash:
            if target is None:
                raise OutOfScope()
        elif target is None or (
            panel_name is not None and (panel is None or panel["action_type"] != "embedbutton")
        ):
            await self._interaction_reply(interaction, "This button is no longer available.")
            return

        try:
            if panel is not None:
                _check_scope(CommandScope.from_row(panel), guild, interaction.channel, user)
            _check_scope(CommandScope.from_row(target), guild, interaction.channel, user)
        except OutOfScope:
            if slash:
                raise
            await self._interaction_reply(interaction, "This isn't available here.")
            return
        except commands.MissingAnyRole:
            if slash:
                raise
            await self._interaction_reply(interaction, "You don't have the required role.")
            return

        action_type = target["action_type"]
        if not button_allowed(action_type, target["reply_text"]):
            msg = "This command is prefix-only." if slash else "This button is no longer available."
            if slash and action_type == "panel":
                msg = "Bot admins can publish panels with `/panel post`."
            await self._interaction_reply(interaction, msg)
            return

        message = InteractionMessage(interaction, name)
        try:
            await ACTIONS[action_type].run(message, target["reply_text"])
        except ActionError as exc:
            await self._interaction_reply(interaction, str(exc))
            await self.bot.write_log("WARNING", log_name, user.id)
            return
        except discord.HTTPException as exc:
            # NotFound can also mean a role disappeared between lookup and assignment.
            if message.channel.sent and isinstance(exc, discord.NotFound):
                logger.info("Interaction expired while running %s", log_name)
                return
            await self._interaction_reply(interaction, "I couldn't complete that action.")
            await self.bot.write_log("WARNING", log_name, user.id)
            return
        except Exception:
            if slash:
                raise
            logger.exception("Button command %s failed", name)
            await self.bot.write_log("ERROR", log_name, user.id)
            await self._interaction_reply(
                interaction, "Something went wrong while running that command."
            )
            return

        if not message.channel.sent:
            await self._interaction_reply(interaction, "Done.")
        await self.bot.write_log("INFO", log_name, user.id)

    panel = app_commands.Group(name="panel", description="Publish custom panels.", guild_only=True)

    @panel.command(name="post")
    @app_commands.describe(name="Name of the panel command")
    async def panel_post(self, interaction: discord.Interaction, name: str) -> None:
        """Post a panel publicly in this channel (bot admins only)."""
        await interaction.response.defer(ephemeral=True)
        name = name.strip().lower()
        if interaction.channel is None or not NAME_RE.fullmatch(name):
            raise OutOfScope()
        ctx = await self.bot.get_context(interaction)
        try:
            await self._post_panel(ctx, name)
        except ActionError as exc:
            await self._interaction_reply(interaction, str(exc))
            await self.bot.write_log("WARNING", "panel post", interaction.user.id)
            return
        await self._interaction_reply(interaction, "Panel posted.")
        await self.bot.write_log("INFO", "panel post", interaction.user.id)

    @app_commands.command(name="run")
    @app_commands.guild_only()
    @app_commands.describe(name="Name of the custom command")
    async def run(self, interaction: discord.Interaction, name: str) -> None:
        """Run a custom command."""
        await interaction.response.defer(ephemeral=True)
        name = name.strip().lower()
        if not NAME_RE.fullmatch(name):
            raise OutOfScope()
        await self._run_interaction(interaction, name, source="run")

    @run.autocomplete("name")
    async def run_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        guild = interaction.guild
        current = current.strip().lower()
        if guild is None or (current and not NAME_RE.fullmatch(current)):
            return []
        pattern = current.replace("_", "!_") + "%"
        try:
            async with asyncio.timeout(1.5):
                rows = await self.bot.db.fetch(
                    "SELECT name, action_type, reply_text, guild_id, required_roles, channel_ids "
                    "FROM dynamic_commands WHERE (guild_id IS NULL OR guild_id = $1) "
                    "AND name LIKE $2 ESCAPE '!' ORDER BY name",
                    guild.id, pattern,
                )
        except TimeoutError:
            logger.warning("Timed out fetching /run autocomplete")
            return []

        choices = []
        for row in rows:
            if not button_allowed(row["action_type"], row["reply_text"]):
                continue
            try:
                _check_scope(CommandScope.from_row(row), guild, interaction.channel, interaction.user)
            except (OutOfScope, commands.MissingAnyRole):
                continue
            choices.append(app_commands.Choice(name=row["name"], value=row["name"]))
            if len(choices) == 25:
                break
        return choices

    def _register(self, name: str, guild_id=None, role_ids=(), channel_ids=(), action_type=None) -> bool:
        if not self._is_free(name):
            return False
        if name in self._registered:
            self.bot.remove_command(name)
        self._scopes[name] = CommandScope(guild_id, set(role_ids), set(channel_ids))
        callback = commands.cooldown(1, 3.0, commands.BucketType.user)(
            self._make_callback(name)
        )
        checks = [self._make_check(name)]
        if action_type == "panel":
            checks.insert(0, admin_only(guild_only=True).predicate)
        cmd = commands.Command(
            callback,
            name=name,
            help="Custom command.",
            extras={"dynamic": True},
            checks=checks,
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
    @commands.hybrid_group(name="command")
    async def command_group(self, ctx: commands.Context) -> None:
        """Manage custom commands."""
        p = ctx.clean_prefix
        await ctx.send(
            f'Usage: `{p}command add <name> <action> [--role "VIP"] [--channel "general"] [--server] <args>` | '
            f"`{p}command remove <name>` | `{p}command list [server/role/channel id]` | "
            f"`{p}command actions`"
        )

    @command_group.command(name="add", usage="<name> <action> <args>", description="Add or update a custom command.")
    @app_commands.guild_only()
    @app_commands.describe(args="Arguments for the selected action", role="Required role",
                           channel="Allowed channel", server_only="Restrict this command to this server")
    @app_commands.choices(action=[app_commands.Choice(name=name, value=name) for name in ACTIONS])
    @admin_only(guild_only=True)
    async def add(
        self, ctx: commands.Context, name: str, action: str, *, args: str,
        role: Optional[discord.Role] = None,
        channel: Optional[discord.abc.GuildChannel] = None,
        server_only: bool = False,
    ) -> None:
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
            await ctx.send(f"`{self._display_name(ctx, name)}` conflicts with a built-in command.")
            return
        is_owner = await ctx.bot.is_owner(ctx.author)
        existing = await self.bot.db.fetchrow(
            "SELECT guild_id FROM dynamic_commands WHERE name = $1", name
        )
        if existing is not None and existing["guild_id"] != ctx.guild.id and not is_owner:
            await ctx.send("That name is already used by another server.")
            return
        try:
            scope, args = await scope_from_args(ctx, args, role, channel, server_only)
            if isinstance(action_obj, PanelAction):
                payload = await action_obj.parse(ctx, args, panel_name=name)
            else:
                payload = await action_obj.parse(ctx, args)
        except ActionError as exc:
            await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)
            return

        # Only the bot owner may create global commands. Other admins' commands are
        # always pinned to their server, so they can still edit or remove them later
        # (ownership is decided by guild_id).
        guild_id = ctx.guild.id if (scope.guild_bound or not is_owner) else None
        saved = await save_command(
            self.bot.db, name, action_obj.name, payload, scope.role_ids, guild_id,
            scope.channel_ids, is_owner=is_owner,
        )
        if not saved:
            await ctx.send("That name is already used by another server.")
            return
        self._register(name, guild_id, scope.role_ids, scope.channel_ids, action_obj.name)
        extra = f", {scope.summary()}" if scope.summary() else ""
        await ctx.send(f"Command `{self._display_name(ctx, name)}` saved ({action_obj.name}{extra}).")

    @command_group.command(name="remove")
    @app_commands.guild_only()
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
            await ctx.send(f"No custom command named `{self._display_name(ctx, name)}`.")
            return
        self._unregister(name)
        await ctx.send(f"Command `{self._display_name(ctx, name)}` removed.")

    @staticmethod
    def _display_name(ctx: commands.Context, name: str) -> str:
        return name if ctx.interaction is not None else f"{ctx.clean_prefix}{name}"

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
                f"`{self._display_name(ctx, r['name'])}` ({r['action_type']})"
                + (f" - {scope_txt}" if scope_txt else "")
            )
        if not lines:
            await ctx.send("No custom commands found.")
            return
        await ctx.send(clip_lines(lines, "Custom commands:"), allowed_mentions=NO_MENTIONS)

    @command_group.command(name="actions")
    async def show_actions(self, ctx: commands.Context) -> None:
        """Show the available action types."""
        await ctx.send(describe_actions(slash=ctx.interaction is not None), allowed_mentions=NO_MENTIONS)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Dynamic(bot))

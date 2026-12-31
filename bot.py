import asyncio
import logging
import os
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from db import Database, create_database
from errors import NotAuthorized, OutOfScope
from help import KahyaHelp

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bot")

EXTENSIONS = ("cogs.admin", "cogs.schedules", "cogs.dynamic", "cogs.triggers", "cogs.utils")

PREFIX = os.getenv("BOT_PREFIX", "").strip() or "!"
DEFAULT_LOG_RETENTION_DAYS = 30


@commands.hybrid_command(name="sync", usage="[guild|clear]", ignore_extra=False)
@app_commands.describe(mode="Publish or clear commands in this server (omit for global sync)")
@app_commands.choices(mode=[
    app_commands.Choice(name="guild", value="guild"),
    app_commands.Choice(name="clear", value="clear"),
])
@commands.is_owner()
async def sync_command(ctx: commands.Context, mode: str | None = None) -> None:
    """Publish slash commands globally or publish/clear them in this server (owner only)."""
    guild = None
    if mode is not None:
        mode = mode.lower()
        if mode not in ("guild", "clear"):
            raise commands.BadArgument()
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        guild = ctx.guild

    clear = mode == "clear" or ctx.bot.command_mode == "prefix"
    count = await ctx.bot.sync_application_commands(guild=guild, clear=clear)
    if clear:
        scope = "this server's" if guild is not None else "global"
        await ctx.send(f"Cleared {scope} slash commands ({count} remaining).")
    elif guild is not None:
        await ctx.send(f"Synced {count} slash commands to this server.")
    else:
        await ctx.send(f"Synced {count} slash commands globally.")


def _owner_ids() -> set[int]:
    raw = os.getenv("OWNER_IDS", "")
    return {int(x) for x in raw.replace(",", " ").split() if x.isdigit()}


def _log_retention_days() -> int:
    raw = os.getenv("LOG_RETENTION_DAYS", "").strip()
    if not raw:
        return DEFAULT_LOG_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        logger.warning(
            "Invalid LOG_RETENTION_DAYS %r; using %d", raw, DEFAULT_LOG_RETENTION_DAYS
        )
        return DEFAULT_LOG_RETENTION_DAYS
    return max(days, 0)

# Errors caused by the user rather than by the bot; logged as WARNING.
USER_ERRORS = (
    commands.UserInputError,
    commands.CheckFailure,
    commands.CommandOnCooldown,
    commands.DisabledCommand,
)


class KahyaContext(commands.Context):
    async def send(self, content: str | None = None, **kwargs):
        if self.interaction is not None:
            # Context.send otherwise falls back to a regular channel message on expiry.
            if self.interaction.is_expired():
                return
            kwargs["ephemeral"] = True
            kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
        return await super().send(content, **kwargs)


class Bot(commands.Bot):
    db: Database

    def __init__(self) -> None:
        self.command_mode = os.getenv("COMMAND_MODE", "both").strip().lower() or "both"
        if self.command_mode not in ("both", "slash", "prefix"):
            raise ValueError("COMMAND_MODE must be one of: both, slash, prefix")

        prefix_enabled = self.command_mode != "slash"
        intents = discord.Intents.default()
        intents.message_content = True
        # Needed so role.members is populated for the dmrole action.
        intents.members = True
        super().__init__(
            command_prefix=PREFIX if prefix_enabled else (),
            help_command=KahyaHelp() if prefix_enabled else None,
            owner_ids=_owner_ids(),
            intents=intents,
            proxy=os.getenv("DISCORD_PROXY") or None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.start_time = datetime.now(timezone.utc)
        self.log_retention_days = _log_retention_days()
        self.tree.on_error = self.on_app_command_error
        self._sync_lock = asyncio.Lock()
        self.add_command(sync_command.copy())

    async def get_context(self, origin, /, *, cls=KahyaContext) -> commands.Context:
        ctx = await super().get_context(origin, cls=cls)
        # Hybrid commands dispatch on_command (which writes to the DB) before their checks.
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            try:
                await ctx.defer(ephemeral=True)
            except discord.HTTPException as exc:
                raise app_commands.CommandInvokeError(ctx.interaction.command, exc) from exc
        return ctx

    async def setup_hook(self) -> None:
        self.db = await create_database()
        await self.db.apply_schema()
        for ext in EXTENSIONS:
            await self.load_extension(ext)
            logger.info("Loaded extension %s", ext)
        if self.command_mode == "prefix":
            self.tree.clear_commands(guild=None)
        else:
            await self._sync_on_start()
        if not self._purge_logs_loop.is_running():
            self._purge_logs_loop.start()

    async def _sync_on_start(self) -> None:
        dev_guild = os.getenv("DEV_GUILD_ID", "").strip()
        guild = None
        if dev_guild:
            try:
                guild_id = int(dev_guild)
                if not 0 < guild_id < 2**64:
                    raise ValueError
            except ValueError:
                logger.warning("Invalid DEV_GUILD_ID; skipped startup slash command sync")
                return
            guild = discord.Object(id=guild_id)
        elif os.getenv("SYNC_ON_START", "false").strip().lower() != "true":
            return

        try:
            await self.sync_application_commands(guild=guild)
        except (discord.HTTPException, app_commands.AppCommandError):
            logger.exception("Could not sync slash commands on startup")

    async def sync_application_commands(
        self, *, guild: discord.abc.Snowflake | None = None, clear: bool = False,
    ) -> int:
        async with self._sync_lock:
            if clear:
                self.tree.clear_commands(guild=guild)
            elif guild is not None:
                self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
        destination = f"to guild {guild.id}" if guild is not None else "globally"
        logger.info("Synced %d slash commands %s", len(synced), destination)
        return len(synced)

    async def close(self) -> None:
        if self._purge_logs_loop.is_running():
            self._purge_logs_loop.cancel()
        await super().close()
        db = getattr(self, "db", None)
        if db is not None:
            await db.close()

    @tasks.loop(hours=24)
    async def _purge_logs_loop(self) -> None:
        days = self.log_retention_days
        if days <= 0:
            return
        try:
            deleted = await self.db.purge_logs(days)
            logger.info("Purged %d bot_logs rows older than %d days", deleted, days)
        except Exception:
            logger.exception("Failed to purge old bot_logs rows")

    # ---------------------------------------------------------------- logging
    async def write_log(self, level: str, command: str | None, user_id: int | None) -> None:
        try:
            await self.db.execute(
                "INSERT INTO bot_logs (level, command, user_id) VALUES ($1, $2, $3)",
                level,
                command,
                user_id,
            )
        except Exception:
            logger.exception("Failed to write bot_logs row")

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (%s)", self.user, getattr(self.user, "id", "?"))

    async def on_command(self, ctx: commands.Context) -> None:
        await self.write_log("INFO", ctx.command.qualified_name, ctx.author.id)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if ctx.command is None:
            return
        await self._handle_command_error(
            error, ctx.command.qualified_name, ctx.author.id, ctx=ctx, interaction=ctx.interaction,
        )

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError,
    ) -> None:
        command = interaction.command
        name = command.qualified_name if command is not None else (interaction.data or {}).get("name")
        await self._handle_command_error(error, name, interaction.user.id, interaction=interaction)

    async def _handle_command_error(
        self, error: Exception, name: str | None, user_id: int, *,
        ctx: commands.Context | None = None, interaction: discord.Interaction | None = None,
    ) -> None:
        while isinstance(error, (commands.HybridCommandError, app_commands.CommandInvokeError)):
            error = error.original
        unknown = isinstance(error, (commands.CommandNotFound, app_commands.CommandNotFound, OutOfScope))
        if interaction is None and unknown:
            return

        is_user_error = unknown or isinstance(
            error, (*USER_ERRORS, app_commands.CheckFailure, app_commands.TransformerError),
        )
        level = "WARNING" if is_user_error else "ERROR"
        if interaction is None:
            await self.write_log(level, name, user_id)
            if isinstance(error, NotAuthorized):
                return

        if unknown:
            msg = "Unknown command."
        elif isinstance(error, NotAuthorized):
            msg = "You can't use this command."
        elif isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument,
                                commands.BadUnionArgument, commands.TooManyArguments,
                                app_commands.TransformerError)):
            if interaction is not None:
                parameters = getattr(interaction.command, "parameters", ())
                options = " ".join(f"{p.display_name}:<{p.name}>" for p in parameters if p.required)
                msg = f"Usage: `/{name} {options}`" if options else f"Usage: `/{name}`"
            else:
                msg = f"Usage: `{ctx.prefix}{name} {ctx.command.signature}`".replace("  ", " ")
        elif isinstance(error, commands.NotOwner):
            msg = "Only the bot owner can use this command."
        elif isinstance(error, commands.MissingAnyRole):
            msg = "You don't have a role that's allowed to use this command."
        elif isinstance(error, commands.MissingPermissions):
            msg = "You don't have permission to use this command."
        elif isinstance(error, commands.BotMissingPermissions):
            msg = "I'm missing permissions needed to do that."
        elif isinstance(error, commands.NoPrivateMessage):
            msg = "This command can only be used in a server."
        elif isinstance(error, commands.CommandOnCooldown):
            msg = f"Slow down. Try again in {error.retry_after:.1f}s."
        elif is_user_error:
            msg = "You can't use this command here."
        else:
            prefix = "/" if interaction is not None else "!"
            logger.error("Unhandled error in %s%s", prefix, name, exc_info=getattr(error, "original", error))
            msg = "Something went wrong while running that command."

        mentions = discord.AllowedMentions.none()
        try:
            if interaction is None:
                await ctx.send(msg, allowed_mentions=mentions)
            else:
                send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
                await send(msg, ephemeral=True, allowed_mentions=mentions)
        except discord.HTTPException:
            pass
        finally:
            if interaction is not None:
                await self.write_log(level, name, user_id)


async def main() -> None:
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set")
    async with Bot() as bot:
        await bot.start(token)


if __name__ == "__main__":
    asyncio.run(main())

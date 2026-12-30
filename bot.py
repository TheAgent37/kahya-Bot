import asyncio
import logging
import os
from datetime import datetime, timezone

import discord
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

EXTENSIONS = ("cogs.admin", "cogs.dynamic", "cogs.triggers", "cogs.utils")

PREFIX = os.getenv("BOT_PREFIX", "").strip() or "!"
DEFAULT_LOG_RETENTION_DAYS = 30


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
        intents = discord.Intents.default()
        intents.message_content = True
        # Needed so role.members is populated for the dmrole action.
        intents.members = True
        super().__init__(
            command_prefix=PREFIX,
            help_command=KahyaHelp(),
            owner_ids=_owner_ids(),
            intents=intents,
            proxy=os.getenv("DISCORD_PROXY") or None,
        )
        self.start_time = datetime.now(timezone.utc)
        self.log_retention_days = _log_retention_days()

    async def get_context(self, origin, /, *, cls=KahyaContext) -> commands.Context:
        ctx = await super().get_context(origin, cls=cls)
        # Hybrid commands dispatch on_command (which writes to the DB) before their checks.
        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)
        return ctx

    async def setup_hook(self) -> None:
        self.db = await create_database()
        await self.db.apply_schema()
        for ext in EXTENSIONS:
            await self.load_extension(ext)
            logger.info("Loaded extension %s", ext)
        if not self._purge_logs_loop.is_running():
            self._purge_logs_loop.start()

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
        if isinstance(error, commands.CommandNotFound) or ctx.command is None:
            return
        if isinstance(error, OutOfScope):  # wrong server/channel: behave as if it doesn't exist
            return
        if isinstance(error, NotAuthorized):  # unauthorized users are ignored silently
            await self.write_log("WARNING", ctx.command.qualified_name, ctx.author.id)
            return

        original = getattr(error, "original", error)
        name = ctx.command.qualified_name
        is_user_error = isinstance(error, USER_ERRORS)
        await self.write_log("WARNING" if is_user_error else "ERROR", name, ctx.author.id)

        if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument,
                              commands.BadUnionArgument, commands.TooManyArguments)):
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
            logger.error("Unhandled error in !%s", name, exc_info=original)
            msg = "Something went wrong while running that command."

        try:
            await ctx.send(msg, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass


async def main() -> None:
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set")
    async with Bot() as bot:
        await bot.start(token)


if __name__ == "__main__":
    asyncio.run(main())

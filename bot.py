import asyncio
import logging
import os
import pathlib
from datetime import datetime, timezone

import asyncpg
import discord
from discord.ext import commands
from dotenv import load_dotenv

from errors import NotAuthorized, OutOfScope

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("bot")

BASE_DIR = pathlib.Path(__file__).parent
EXTENSIONS = ("cogs.admin", "cogs.dynamic", "cogs.triggers", "cogs.utils")

PREFIX = os.getenv("BOT_PREFIX", "").strip() or "!"


def _owner_ids() -> set[int]:
    raw = os.getenv("OWNER_IDS", "")
    return {int(x) for x in raw.replace(",", " ").split() if x.isdigit()}

# Errors caused by the user rather than by the bot; logged as WARNING.
USER_ERRORS = (
    commands.UserInputError,
    commands.CheckFailure,
    commands.CommandOnCooldown,
    commands.DisabledCommand,
)


class Bot(commands.Bot):
    pool: asyncpg.Pool

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix=PREFIX,
            owner_ids=_owner_ids(),
            intents=intents,
            proxy=os.getenv("DISCORD_PROXY") or None,
        )
        self.start_time = datetime.now(timezone.utc)

    # ------------------------------------------------------------------ setup
    async def _create_pool(self) -> asyncpg.Pool:
        kwargs = dict(
            host=os.getenv("DB_HOST", "db"),
            port=int(os.getenv("DB_PORT", "5432")),
            user=os.getenv("POSTGRES_USER", "botuser"),
            password=os.environ["POSTGRES_PASSWORD"],
            database=os.getenv("POSTGRES_DB", "botdb"),
            min_size=1,
            max_size=int(os.getenv("DB_POOL_MAX", "2")),
        )
        for attempt in range(1, 11):
            try:
                return await asyncpg.create_pool(**kwargs)
            except (OSError, asyncpg.PostgresError) as exc:
                logger.warning("DB connect attempt %d/10 failed: %s", attempt, exc)
                await asyncio.sleep(3)
        raise RuntimeError("Could not connect to PostgreSQL")

    async def setup_hook(self) -> None:
        self.pool = await self._create_pool()
        async with self.pool.acquire() as conn:
            await conn.execute((BASE_DIR / "schema.sql").read_text())
        for ext in EXTENSIONS:
            await self.load_extension(ext)
            logger.info("Loaded extension %s", ext)

    async def close(self) -> None:
        await super().close()
        pool = getattr(self, "pool", None)
        if pool is not None:
            await pool.close()

    # ---------------------------------------------------------------- logging
    async def write_log(self, level: str, command: str | None, user_id: int | None) -> None:
        try:
            await self.pool.execute(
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

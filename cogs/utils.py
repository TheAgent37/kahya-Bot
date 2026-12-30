import platform
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from checks import admin_only


def _rss_mb() -> float:
    """Resident memory of this process in MiB."""
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except ImportError:
        return 0.0


def _fmt_uptime(delta) -> str:
    seconds = int(delta.total_seconds())
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or parts:
        parts.append(f"{hours}h")
    if minutes or parts:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


class Utils(commands.Cog, description="Built-in utility commands."):
    """Built-in utility commands."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command()
    async def ping(self, ctx: commands.Context) -> None:
        """Show websocket latency."""
        await ctx.send(f"Pong! {round(self.bot.latency * 1000)} ms")

    @commands.hybrid_command()
    async def botinfo(self, ctx: commands.Context) -> None:
        """Show uptime and memory usage."""
        uptime = datetime.now(timezone.utc) - self.bot.start_time
        embed = discord.Embed(title="Bot info", colour=discord.Colour.blurple())
        embed.add_field(name="Uptime", value=_fmt_uptime(uptime))
        embed.add_field(name="Memory", value=f"{_rss_mb():.1f} MiB")
        embed.add_field(name="Latency", value=f"{round(self.bot.latency * 1000)} ms")
        embed.add_field(name="Servers", value=str(len(self.bot.guilds)))
        embed.add_field(name="Python", value=platform.python_version())
        embed.add_field(name="discord.py", value=discord.__version__)
        await ctx.send(embed=embed)

    @commands.hybrid_command()
    @app_commands.guild_only()
    @admin_only(guild_only=True, bot_permissions=("manage_messages", "read_message_history"))
    async def clear(self, ctx: commands.Context, amount: commands.Range[int, 1, 100]) -> None:
        """Delete the last <amount> messages (1-100). Admin only."""
        invocation_messages = 1 if ctx.interaction is None else 0
        deleted = await ctx.channel.purge(limit=amount + invocation_messages)
        await ctx.send(
            f"Deleted {max(len(deleted) - invocation_messages, 0)} messages.",
            delete_after=5 if invocation_messages else None,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Utils(bot))

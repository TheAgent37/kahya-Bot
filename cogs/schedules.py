"""Guild-local recurring channel messages."""
import asyncio
import re
from collections import defaultdict
from time import time

import discord
from discord import app_commands
from discord.ext import commands

from actions import ACTIONS, NO_MENTIONS, ActionError
from checks import admin_only
from db import MAX_SCHEDULES, add_schedule

SCHEDULE_ACTIONS = ("reply", "embed", "random")
UNITS = {"d": 86400, "h": 3600, "m": 60}
ADD_USAGE = "<channel> <daily|every> <when> [--offset ±HH:MM] <action> <args>"


def _timing(cadence: str, when: str, offset: str | None, now: int):
    """Return local minute, UTC offset in minutes, interval and first future UTC epoch."""
    if cadence == "every":
        if offset is not None:
            raise ActionError("Offsets apply only to daily schedules.")
        match = re.fullmatch(r"([0-9]{1,5})([mhd])", when.lower())
        seconds = int(match[1]) * UNITS[match[2]] if match else 0
        if not 900 <= seconds <= 30 * 86400:
            raise ActionError("Use an interval from 15 minutes to 30 days, e.g. `15m`, `6h`, `2d`.")
        return None, 0, seconds, now + seconds

    if cadence != "daily" or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", when):
        raise ActionError("Use `daily HH:MM` (24-hour clock) or `every 6h`.")
    minute = int(when[:2]) * 60 + int(when[3:])
    zone = 0
    if offset is not None:
        match = re.fullmatch(r"([+-])([0-9]{2}):([0-5][0-9])", offset)
        if not match or int(match[2]) * 60 + int(match[3]) > 14 * 60:
            raise ActionError("Use a fixed offset from `-14:00` to `+14:00`, e.g. `+02:00`.")
        zone = (int(match[2]) * 60 + int(match[3])) * (-1 if match[1] == "-" else 1)
    delta = ((minute - zone) * 60 - now) % 86400
    return minute, zone, None, now + (delta or 86400)


def _describe(minute, zone, seconds, due):
    if seconds is None:
        cadence = f"daily {minute // 60:02}:{minute % 60:02}"
    else:
        unit = next(u for u, size in UNITS.items() if seconds % size == 0)
        cadence = f"every {seconds // UNITS[unit]}{unit}"
    sign = "-" if zone < 0 else "+"
    return f"{cadence} UTC{sign}{abs(zone) // 60:02}:{abs(zone) % 60:02} · next <t:{due}:F>"


def _destination_error(guild, channel, action: str) -> str | None:
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
        return "Choose a text channel in this server."
    perms = channel.permissions_for(guild.me)
    if not perms.view_channel:
        return "Missing View Channel."
    if not perms.send_messages:
        return "Missing Send Messages."
    if action == "embed" and not perms.embed_links:
        return "Missing Embed Links."
    return None


def _validate_action(action: str, args: str) -> None:
    if action not in SCHEDULE_ACTIONS:
        raise ActionError("Only `reply`, `embed` and `random` can be scheduled.")
    if "{user}" in args or "{username}" in args:
        raise ActionError("Schedules have no member. Use `{server}` or `{channel}`.")


class Schedules(commands.Cog):
    """Schedule recurring messages in this server."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._add_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    @commands.hybrid_group(name="schedule")
    @app_commands.guild_only()
    @admin_only(guild_only=True)
    async def schedule_group(self, ctx: commands.Context) -> None:
        """Manage recurring messages in this server."""
        p = ctx.clean_prefix
        await ctx.send(f"Usage: `{p}schedule add {ADD_USAGE}` | `{p}schedule list` | "
                       f"`{p}schedule remove <id>`", allowed_mentions=NO_MENTIONS)

    @schedule_group.command(name="add", usage=ADD_USAGE)
    @app_commands.describe(when="Daily HH:MM or interval (15m to 30d)", offset="Fixed UTC offset, e.g. +02:00",
                           args="Action arguments; supports {server} and {channel}")
    @app_commands.choices(
        cadence=[app_commands.Choice(name=c, value=c) for c in ("daily", "every")],
        action=[app_commands.Choice(name=a, value=a) for a in SCHEDULE_ACTIONS],
    )
    @admin_only(guild_only=True)
    async def add(
        self, ctx: commands.Context, channel: discord.TextChannel, cadence: str,
        when: str, action: str, *, args: str, offset: str | None = None,
    ) -> None:
        """Schedule a daily or fixed-interval message."""
        try:
            if ctx.interaction is None and action == "--offset":
                parts = args.split(maxsplit=2)
                if len(parts) != 3:
                    raise ActionError("Use `--offset +02:00` before the action and its arguments.")
                offset, action, args = parts
            action, cadence = action.lower(), cadence.lower()
            _validate_action(action, args)
            error = _destination_error(ctx.guild, channel, action)
            if error:
                raise ActionError(error)
            payload = await ACTIONS[action].parse(ctx, args)
            async with self._add_locks[ctx.guild.id]:
                timing = _timing(cadence, when, offset, int(time()))
                sid = await add_schedule(self.bot.db, ctx.guild.id, channel.id, ctx.author.id,
                                         action, payload, cadence, *timing)
                if sid is None:
                    raise ActionError(f"This server already has {MAX_SCHEDULES} schedules.")
        except ActionError as exc:
            await ctx.send(str(exc), allowed_mentions=NO_MENTIONS)
            return
        await ctx.send(f"Schedule `#{sid}` added: {channel.mention} · {action} · {_describe(*timing)}",
                       allowed_mentions=NO_MENTIONS)

    @schedule_group.command(name="list")
    @admin_only(guild_only=True)
    async def list_(self, ctx: commands.Context) -> None:
        """List this server's schedules and delivery status."""
        rows = await self.bot.db.fetch(
            "SELECT * FROM schedules WHERE guild_id = $1 ORDER BY id", ctx.guild.id,
        )
        page = ""
        for row in rows:
            timing = _describe(row["daily_minute"], row["offset_minutes"],
                               row["interval_seconds"], row["next_due"])
            status = "enabled" if row["enabled"] else "disabled"
            line = (f"`#{row['id']}` <#{row['channel_id']}> · {row['action_type']} · {timing} · "
                    f"{status} · {row['outcome']} · missed: {row['missed_count']}")
            if row["last_unknown"] is not None and row["outcome"] != "delivery unknown":
                line += f" · delivery unknown for <t:{row['last_unknown']}:F>"
            if len(page) + len(line) + 1 > 2000:
                await ctx.send(page, allowed_mentions=NO_MENTIONS)
                page = ""
            page += line + "\n"
        await ctx.send(page or "No schedules found.", allowed_mentions=NO_MENTIONS)

    @schedule_group.command(name="remove", ignore_extra=False)
    @admin_only(guild_only=True)
    async def remove(self, ctx: commands.Context, id: int) -> None:
        """Remove one schedule from this server."""
        if not 0 < id < 2**63:
            raise commands.BadArgument()
        changed = await self.bot.db.execute(
            "DELETE FROM schedules WHERE guild_id = $1 AND id = $2", ctx.guild.id, id,
        )
        await ctx.send(f"Schedule `#{id}` removed." if changed else f"No schedule `#{id}`.",
                       allowed_mentions=NO_MENTIONS)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Schedules(bot))

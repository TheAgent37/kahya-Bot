"""Guild-local recurring channel messages."""
import asyncio
import logging
import re
from collections import defaultdict
from time import time
from types import SimpleNamespace

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from actions import ACTIONS, NO_MENTIONS, ActionError
from checks import admin_only
from db import MAX_SCHEDULES, add_schedule, claim_schedule

logger = logging.getLogger("bot.schedules")
PENDING_TIMEOUT = 300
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
        self._workers = asyncio.Semaphore(4)

    async def cog_load(self) -> None:
        self.scheduler.start()

    async def cog_unload(self) -> None:
        self.scheduler.cancel()

    @tasks.loop(seconds=30)
    async def scheduler(self) -> None:
        try:
            await self.tick()
        except Exception:
            logger.exception("Failed to poll schedules")

    @scheduler.before_loop
    async def wait_for_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def tick(self) -> None:
        # Only poll guilds available to this worker. Bound the parameter count
        # for SQLite and leave unavailable guilds due for catch-up.
        guilds = {g.id: g for g in self.bot.guilds if not getattr(g, "unavailable", False)}
        ids = list(guilds)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            params = ", ".join(f"${i}" for i in range(3, 3 + len(batch)))
            now = int(time())
            rows = await self.bot.db.fetch(
                f"""
                SELECT * FROM schedules WHERE enabled = 1 AND guild_id IN ({params})
                  AND (next_due <= $1 OR (outcome = 'pending' AND claimed_at <= $2))
                ORDER BY next_due, id
                """,
                now, now - PENDING_TIMEOUT, *batch,
            )
            await asyncio.gather(*(self._process(guilds[row["guild_id"]], row) for row in rows))

    async def _process(self, guild, row: dict) -> None:
        async with self._workers:
            try:
                now = int(time())
                if row["outcome"] == "pending" and not await self._recover(row, now):
                    return
                occurrence = await claim_schedule(self.bot.db, row, now)
                if occurrence is not None:
                    await self._run_claim(guild, row, occurrence)
            except Exception:
                # A failed result write leaves the claim pending, never eligible for replay.
                logger.exception("Failed to process schedule %s", row["id"])

    async def _recover(self, row: dict, now: int) -> bool:
        """Keep the advanced next_due and remember the last uncertain delivery."""
        changed = await self.bot.db.execute(
            """
            UPDATE schedules SET outcome = 'delivery unknown', last_unknown = last_claimed
            WHERE guild_id = $1 AND id = $2 AND enabled = 1 AND outcome = 'pending'
              AND last_claimed = $3 AND claimed_at <= $4
            """,
            row["guild_id"], row["id"], row["last_claimed"], now - PENDING_TIMEOUT,
        )
        if changed:
            logger.warning("Schedule %s occurrence %s: delivery unknown", row["id"], row["last_claimed"])
        return bool(changed)

    async def _run_claim(self, guild, row: dict, occurrence: int) -> None:
        try:
            await self._deliver(guild, row)
        except ActionError as exc:
            await self._finish(row, occurrence, str(exc), disable=True)
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError) as exc:
            reason = f"HTTP {exc.status}" if isinstance(exc, discord.HTTPException) else type(exc).__name__
            await self._finish(row, occurrence, f"temporary failure: {reason}")
        except Exception:
            logger.exception("Schedule %s delivery failed", row["id"])
            await self._finish(row, occurrence, "temporary failure: internal error")
        else:
            await self._finish(row, occurrence, "sent")

    async def _finish(self, row, occurrence, outcome, *, disable=False) -> None:
        changed = await self.bot.db.execute(
            """
            UPDATE schedules SET outcome = $1, enabled = $2
            WHERE guild_id = $3 AND id = $4 AND last_claimed = $5 AND outcome = 'pending'
            """,
            outcome, int(not disable), row["guild_id"], row["id"], occurrence,
        )
        if changed and outcome != "sent":
            logger.warning("Schedule %s occurrence %s: %s%s", row["id"], occurrence,
                           "disabled: " if disable else "", outcome)

    async def _confirm_channel(self, guild, row):
        """Only disable on an authoritative lookup or confirmed permission loss."""
        try:
            channel = await guild.fetch_channel(row["channel_id"])
        except discord.NotFound:
            raise ActionError("Channel deleted.") from None
        except discord.Forbidden:
            raise ActionError("Missing channel access.") from None
        except discord.InvalidData:
            raise ActionError("Invalid channel for this server.") from None
        error = _destination_error(guild, channel, row["action_type"])
        if error:
            raise ActionError(error)
        return channel

    async def _deliver(self, guild, row: dict) -> None:
        action = row["action_type"]
        _validate_action(action, row["payload"])
        channel = guild.get_channel(row["channel_id"])
        if _destination_error(guild, channel, action):
            channel = await self._confirm_channel(guild, row)
        message = SimpleNamespace(guild=guild, channel=channel)
        try:
            await ACTIONS[action].run(message, row["payload"])
        except (discord.NotFound, discord.Forbidden):
            # If a fresh lookup still permits delivery, treat this as temporary.
            # Never send a second time for this occurrence.
            await self._confirm_channel(guild, row)
            raise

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

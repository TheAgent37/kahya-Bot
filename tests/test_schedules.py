"""Offline hybrid schedule commands and delivery against SQLite and a controlled clock."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord
import test_slash as fixtures
from test_slash import ADMIN, CHANNEL, GUILD, OWNER, USER

from db import SQLiteDatabase, add_schedule, claim_schedule


def http_error(status):
    cls = {404: discord.NotFound, 403: discord.Forbidden}.get(status, discord.HTTPException)
    return cls(NS(status=status, reason="offline"), "offline")


class ScheduleTests(fixtures.DiscordTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cog = self.bot.get_cog("Schedules")
        self.assertIsNotNone(self.cog)
        self.db = self.bot.db = await SQLiteDatabase.connect(":memory:")
        await self.db.apply_schema()
        # Prefix error handlers run in a separate task and log before replying.
        self.bot.write_log = AsyncMock()
        self.clock = self.enterContext(patch("cogs.schedules.time", return_value=0))
        self.perms = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
        self.enterContext(patch.object(discord.TextChannel, "permissions_for", return_value=self.perms))
        self.send = self.enterContext(patch.object(discord.TextChannel, "send", new=AsyncMock()))
        self.fetch = self.enterContext(patch.object(discord.Guild, "fetch_channel", new=AsyncMock()))
        self.fetch.return_value = self.channel

    async def row(self, sid=1):
        return await self.db.fetchrow("SELECT * FROM schedules WHERE id = $1", sid)

    async def prefix(self, args, user=ADMIN):
        send = await self.invoke_prefix("!schedule " + args, user)
        return "\n".join(call.args[0] for call in send.await_args_list)

    async def slash(self, sub, user=ADMIN, **kwargs):
        options = [
            {"name": name, "type": {"channel": 7, "id": 4}.get(name, 3), "value": value}
            for name, value in kwargs.items()
        ]
        interaction = self.make_interaction(
            "schedule", [{"name": sub, "type": 1, "options": options}], user_id=user,
            resolved={"channels": {str(CHANNEL): {**fixtures.channel_data(), "permissions": "0"}}},
        )
        await self.bot.tree._call(interaction)
        await asyncio.sleep(0)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        replies = []
        for call in interaction.followup.send.await_args_list:
            self.assertTrue(call.kwargs["ephemeral"])
            self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), {"parse": []})
            text = call.args[0] if call.args else call.kwargs["content"]
            self.assertLessEqual(len(text), 2000)
            replies.append(text)
        self.assertTrue(replies)
        return "\n".join(replies)

    async def slash_add(self, cadence="every", when="6h", action="reply", args="news", **kwargs):
        return await self.slash("add", channel=str(CHANNEL), cadence=cadence, when=when,
                                action=action, args=args, **kwargs)

    async def test_daily_offsets_rollover_and_first_interval(self):
        self.clock.return_value = 7 * 3600
        reply = await self.prefix(f"add <#{CHANNEL}> daily 09:00 --offset +02:00 embed News | Hello")
        self.assertIn("UTC+02:00", reply)
        self.assertIn("<t:111600:", reply)  # Already 09:00 local; tomorrow at 07:00 UTC.
        row = await self.row()
        self.assertEqual((row["daily_minute"], row["offset_minutes"], row["created_by"]), (540, 120, ADMIN))
        reply = await self.slash_add("daily", "23:45", offset="-07:30")
        self.assertIn("UTC-07:30", reply)
        self.assertEqual((await self.row(2))["next_due"], 26100)
        await self.slash_add("daily", "08:00")
        self.assertEqual((await self.row(3))["next_due"], 28800)
        reply = await self.slash_add(action="random", args="  Tip A | Tip B ")
        self.assertIn("<t:46800:", reply)
        self.assertEqual((await self.row(4))["payload"], "Tip A|Tip B")
        listing = await self.slash("list")
        for part in ("#1", f"<#{CHANNEL}>", "daily 09:00", "UTC+02:00", "UTC-07:30", "every 6h",
                     "enabled", "never run", "missed: 0", "<t:46800:"):
            self.assertIn(part, listing)

    async def test_every_subcommand_requires_bot_admin_and_guild(self):
        await self.slash_add()
        for args in (f"add <#{CHANNEL}> every 1h reply hi", "list", "remove 1"):
            self.assertEqual(await self.prefix(args, USER), "")
            dm = await self.invoke_prefix("!schedule " + args, OWNER, in_guild=False)
            self.assertIn("only be used in a server", dm.await_args.args[0])
        for reply in (await self.slash_add(user=USER), await self.slash("list", USER),
                      await self.slash("remove", USER, id=1)):
            self.assertIn("can't use", reply)
        self.assertIsNotNone(await self.row())
        self.assertIsNone(await self.row(2))

    async def test_rejects_invalid_times_actions_and_member_placeholders(self):
        for cadence, when in (("every", "14m"), ("every", "31d"), ("every", "0h"),
                              ("daily", "24:00"), ("daily", "10:60"), ("cron", "*")):
            self.assertNotIn("added", await self.slash_add(cadence, when))
        for offset in ("02:00", "+14:01", "-06:60"):
            self.assertNotIn("added", await self.slash_add("daily", "09:00", offset=offset))
        self.assertNotIn("added", await self.slash_add(offset="+01:00"))
        for name in ("dm", "dmusers", "dmrole", "role", "giverole", "embedbutton", "react", "run"):
            self.assertIn("Only", await self.prefix(f"add <#{CHANNEL}> every 1h {name} hi"))
            self.assertIn("Only", await self.slash_add(action=name))
        for action, args in (("random", "x | {user}"), ("embed", "{username} | text"),
                             ("reply", "{user}"), ("embed", "title | "), ("random", "only")):
            self.assertNotIn("added", await self.slash_add(action=action, args=args))
        self.assertIsNone(await self.row())
        for when in ("15m", "30d"):
            self.assertIn("added", await self.prefix(f"add <#{CHANNEL}> every {when} reply OK"))

    async def test_destination_permissions_and_guild_scoped_removal(self):
        for perm in ("view_channel", "send_messages", "embed_links"):
            setattr(self.perms, perm, False)
            self.assertNotIn("added", await self.slash_add(action="embed"))
            self.assertNotIn("added", await self.prefix(f"add <#{CHANNEL}> daily 00:00 embed News"))
            setattr(self.perms, perm, True)
        self.assertIsNone(await self.row())
        self.perms.embed_links = False
        await add_schedule(self.db, GUILD + 1, CHANNEL, ADMIN, "reply", "other", "every", None, 0, 900, 900)
        self.assertNotIn("#1", await self.slash("list"))
        self.assertNotIn("#1", await self.prefix("list"))
        await self.slash("remove", OWNER, id=1)
        await self.prefix("remove 1", OWNER)
        self.assertIsNotNone(await self.row())
        self.assertIn("added", await self.slash_add())
        await self.slash("remove", id=2)
        self.assertIsNone(await self.row(2))
        await self.slash_add()
        await self.prefix("remove 3")
        self.assertIsNone(await self.row(3))

    async def test_concurrent_adds_include_disabled_rows_and_paginate(self):
        ctx = NS(guild=self.guild, author=NS(id=ADMIN), interaction=None, send=AsyncMock())
        await self.slash_add()
        await self.db.execute("UPDATE schedules SET enabled = 0")
        await asyncio.gather(*(self.cog.add.callback(
            self.cog, ctx, self.channel, "every", "6h", "reply", args="hi"
        ) for _ in range(23)))
        self.assertEqual(await self.db.fetchval("SELECT COUNT(*) FROM schedules"), 20)
        self.assertIn("20 schedules", await self.slash_add())
        self.assertIn("20 schedules", await self.prefix(f"add <#{CHANNEL}> every 1h reply hi"))
        listing = await self.slash("list")
        self.assertIn("disabled", listing)
        self.assertIn("#20", listing)
        await self.prefix("remove 1")
        self.assertIn("added", await self.slash_add())

    async def tick(self, now):
        self.clock.return_value = now
        await self.cog.tick()

    async def test_competing_workers_claim_once_and_render_without_a_member(self):
        await self.slash_add("daily", "02:15", "embed", "{server} | {channel} @everyone", offset="+02:00")
        await self.tick(899)
        self.send.assert_not_awaited()
        other = type(self.cog)(self.bot)
        self.clock.return_value = 900 + 2 * 86400 + 7
        await asyncio.gather(self.cog.tick(), other.tick())
        self.send.assert_awaited_once()
        kwargs = self.send.await_args.kwargs
        self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertEqual(kwargs["embed"].title, "Test guild")
        self.assertEqual(kwargs["embed"].description, f"<#{CHANNEL}> @everyone")
        row = await self.row()
        self.assertEqual((row["next_due"], row["last_claimed"], row["missed_count"], row["outcome"]),
                         (260100, 173700, 2, "sent"))
        self.assertIn("missed: 2", await self.slash("list"))

    async def test_pending_claim_expires_without_replay_and_late_result_is_guarded(self):
        await self.slash_add(when="15m")
        # A worker crashes after claiming a catch-up. Staleness is measured from
        # the actual claim time, even when the occurrence was already old.
        self.assertEqual(await claim_schedule(self.db, await self.row(), 1400), 900)
        await self.tick(1401)
        self.assertEqual((await self.row())["outcome"], "pending")
        with self.assertLogs("bot.schedules", "WARNING") as logs:
            await self.tick(1700)
        self.assertIn("delivery unknown", str(logs.output))
        self.assertIn("delivery unknown", await self.prefix("list"))
        self.send.assert_not_awaited()
        await self.tick(1800)
        self.send.assert_awaited_once()
        self.assertIn("delivery unknown", await self.slash("list"))
        self.assertEqual((await self.row())["outcome"], "sent")
        self.assertEqual(await claim_schedule(self.db, await self.row(), 2700), 2700)
        await self.cog._finish(await self.row(), 900, "late failure", disable=True)
        row = await self.row()
        self.assertEqual((row["enabled"], row["outcome"]), (1, "pending"))

    async def test_failed_result_write_leaves_a_durable_claim_and_no_replay(self):
        await self.slash_add(when="15m")
        with patch.object(self.cog, "_finish", side_effect=OSError("offline")), \
             self.assertLogs("bot.schedules", "ERROR"):
            await self.tick(900)
        self.send.assert_awaited_once()
        self.assertEqual((await self.row())["outcome"], "pending")
        self.cog = type(self.cog)(self.bot)
        with self.assertLogs("bot.schedules", "WARNING"):
            await self.tick(1201)
        await self.tick(1799)
        self.send.assert_awaited_once()
        self.assertIn("delivery unknown", await self.slash("list"))
        await self.tick(1800)
        self.assertEqual(self.send.await_count, 2)

    async def test_foreign_or_non_text_destinations_are_rejected_at_creation(self):
        ctx = NS(guild=self.guild, author=NS(id=ADMIN), interaction=None, send=AsyncMock())
        foreign = discord.TextChannel(state=self.bot._connection, guild=NS(id=GUILD + 1),
                                      data=fixtures.channel_data())
        for channel in (foreign, NS(guild=self.guild, id=CHANNEL)):
            await self.cog.add.callback(self.cog, ctx, channel, "every", "1h", "reply", args="ok")
            self.assertIn("text channel", ctx.send.await_args.args[0])
        self.assertIsNone(await self.row())

    async def test_transient_failures_and_unconfirmed_denial_keep_future_runs(self):
        await self.slash_add(when="15m", action="random", args="A | B")
        for i, exc in enumerate((OSError(), http_error(503), http_error(429),
                                 discord.RateLimited(10), http_error(403)), 1):
            self.send.side_effect = exc
            await self.tick(i * 900)
            row = await self.row()
            self.assertEqual(row["enabled"], 1)
            self.assertIn("temporary", row["outcome"])
            self.assertEqual(row["next_due"], (i + 1) * 900)
        self.fetch.assert_awaited_once_with(CHANNEL)
        self.send.side_effect = None
        await self.tick(5400)
        self.assertIn(self.send.await_args.args[0], ("A", "B"))
        self.assertEqual((await self.row())["outcome"], "sent")

    async def test_cache_miss_is_confirmed_and_only_permanent_loss_disables(self):
        await self.slash_add(when="15m")
        with patch.object(discord.Guild, "get_channel", return_value=None):
            self.fetch.side_effect = http_error(502)
            await self.tick(900)
            self.assertEqual((await self.row())["enabled"], 1)
            self.fetch.side_effect = None
            await self.tick(1800)
            self.send.assert_awaited_once()
            self.fetch.side_effect = http_error(404)
            with self.assertLogs("bot.schedules", "WARNING") as logs:
                await self.tick(2700)
            self.assertIn("deleted", str(logs.output))
            await self.tick(3600)
            self.assertEqual(self.fetch.await_count, 3)
        listing = await self.prefix("list")
        self.assertIn("disabled", listing)
        self.assertIn("deleted", listing)

    async def test_lost_permissions_are_rechecked_before_disable(self):
        for sid, perm in enumerate(("embed_links", "view_channel", "send_messages"), 1):
            self.assertIn("added", await self.slash_add(when="15m", action="embed"))
            setattr(self.perms, perm, False)
            with self.assertLogs("bot.schedules", "WARNING"):
                await self.tick(900 * sid)
            row = await self.row(sid)
            self.assertEqual(row["enabled"], 0)
            self.assertIn(perm.replace("_", " ").title(), row["outcome"])
            setattr(self.perms, perm, True)
        self.assertEqual(self.fetch.await_count, 3)
        self.send.assert_not_awaited()

    async def test_disallowed_stored_action_and_foreign_channel_never_send(self):
        await self.slash_add(when="15m")
        await self.slash_add(when="15m")
        await self.db.execute("UPDATE schedules SET action_type = 'embedbutton' WHERE id = 1")
        foreign = discord.TextChannel(state=self.bot._connection, guild=NS(id=GUILD + 1),
                                      data=fixtures.channel_data())
        self.fetch.return_value = foreign
        with patch.object(discord.Guild, "get_channel", return_value=foreign):
            await self.tick(900)
        self.send.assert_not_awaited()
        self.assertEqual((await self.row(1))["enabled"], 0)
        self.assertEqual((await self.row(2))["enabled"], 0)

    async def test_send_concurrency_is_bounded(self):
        for _ in range(10):
            await self.slash_add(when="15m")
        active = peak = 0

        async def send(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

        self.send.side_effect = send
        await self.tick(900)
        self.assertEqual(self.send.await_count, 10)
        self.assertLessEqual(peak, 4)

    async def test_loop_waits_for_ready_and_cancels_on_unload(self):
        loop = self.cog.scheduler
        self.assertTrue(loop.is_running())
        self.assertEqual(loop.seconds, 30)
        ticked = asyncio.Event()
        with patch.object(self.cog, "tick", new=AsyncMock(side_effect=ticked.set)):
            await asyncio.sleep(0)
            self.assertFalse(ticked.is_set())
            self.bot._ready.set()
            await asyncio.wait_for(ticked.wait(), 1)
            await self.bot.unload_extension("cogs.schedules")
            await asyncio.sleep(0)
            self.assertFalse(loop.is_running())


if __name__ == "__main__":
    unittest.main()

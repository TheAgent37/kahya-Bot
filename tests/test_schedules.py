"""Offline hybrid schedule commands and delivery against SQLite and a controlled clock."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord
import test_slash as fixtures
from test_slash import ADMIN, CHANNEL, GUILD, OWNER, USER

from db import SQLiteDatabase, add_schedule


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


if __name__ == "__main__":
    unittest.main()

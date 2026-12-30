"""Offline coverage of Discord slash interactions with mocked network and database."""
import asyncio
import pathlib
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import discord
from discord import app_commands
from discord.ext import commands

with patch("dotenv.load_dotenv"):
    import bot as botmod

from errors import OutOfScope


GUILD, CHANNEL, ROLE = (10**15 + n for n in (1, 2, 3))
OWNER, ADMIN, USER, BOT = (10**15 + n for n in (4, 5, 6, 7))


def user_data(user_id):
    return {"id": str(user_id), "username": "tester", "discriminator": "0", "avatar": None}


def channel_data():
    return {"id": str(CHANNEL), "type": 0, "name": "test", "position": 0, "permission_overwrites": []}


def role_data(role_id):
    return {"id": str(role_id), "name": "Test role", "permissions": "0", "position": 0}


class SlashTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = botmod.Bot()
        await self.bot._async_setup_hook()
        self.addAsyncCleanup(self.bot.close)
        self.bot.owner_ids = {OWNER}
        self.bot.db = NS(
            execute=AsyncMock(return_value=1), fetch=AsyncMock(return_value=[]),
            fetchrow=AsyncMock(return_value=None), fetchval=AsyncMock(return_value=123),
            close=AsyncMock(), apply_schema=AsyncMock(),
        )
        state = self.bot._connection
        state.user = discord.ClientUser(state=state, data=user_data(BOT))
        self.guild = discord.Guild(
            data={
                "id": str(GUILD), "name": "Test guild",
                "channels": [channel_data()],
                "roles": [role_data(GUILD), role_data(ROLE)],
            },
            state=state,
        )
        state._add_guild(self.guild)
        self.channel = self.guild.get_channel(CHANNEL)
        for extension in botmod.EXTENSIONS:
            await self.bot.load_extension(extension)
        self.bot.get_cog("Admin")._admin_ids.add(ADMIN)

    def make_interaction(self, name, options=(), *, user_id=OWNER, resolved=None, autocomplete=False):
        interaction = discord.Interaction(
            data={
                "id": str(discord.utils.time_snowflake(discord.utils.utcnow())),
                "type": 4 if autocomplete else 2,
                "application_id": str(BOT),
                "attachment_size_limit": 1000,
                "token": "mock",
                "version": 1,
                "guild_id": str(GUILD),
                "channel": channel_data(),
                "member": {"user": user_data(user_id), "roles": [str(ROLE)], "permissions": "0", "flags": 0},
                "data": {"name": name, "type": 1, "options": list(options), "resolved": resolved or {}},
            },
            state=self.bot._connection,
        )
        response = NS(defer=AsyncMock(), send_message=AsyncMock(), autocomplete=AsyncMock())
        response.is_done = lambda: bool(response.defer.await_count or response.send_message.await_count)
        interaction._cs_response = response
        interaction._cs_followup = NS(send=AsyncMock())
        return interaction

    async def test_slash_and_prefix_add_store_the_same_scope_and_payload(self):
        resolved = {
            "roles": {str(ROLE): role_data(ROLE)},
            "channels": {str(CHANNEL): {**channel_data(), "permissions": "0"}},
        }
        for group, fields, flag_args, query, positions in (
            ("command", [("name", 3, "scopecheck")], "scopecheck", "execute", (3, 4, 5)),
            ("trigger", [("match", 3, "word"), ("pattern", 3, "test")], 'word "test"', "fetchval", (6, 0, 7)),
        ):
            with self.subTest(group=group):
                options = [
                    {"name": name, "type": kind, "value": value}
                    for name, kind, value in [
                        *fields, ("action", 3, "reply"), ("args", 3, "scope payload"),
                        ("role", 8, str(ROLE)), ("channel", 7, str(CHANNEL)), ("server_only", 5, True),
                    ]
                ]
                db_call = getattr(self.bot.db, query)
                interaction = self.make_interaction(
                    group, [{"name": "add", "type": 1, "options": options}], resolved=resolved,
                )
                self.assertIsNotNone(self.bot.tree.get_command(group))
                with patch.object(self.bot, "write_log", new=AsyncMock()) as log:
                    def assert_deferred(*args):
                        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
                    log.side_effect = assert_deferred
                    await self.bot.tree._call(interaction)
                    await asyncio.sleep(0)
                slash_params = db_call.await_args.args[1:]
                self.assertEqual(tuple(slash_params[i] for i in positions), ([ROLE], GUILD, [CHANNEL]))
                self.assertIn("scope payload", slash_params)
                self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

                prefix_message = NS(
                    content=f"!{group} add {flag_args} reply --role <@&{ROLE}> --channel <#{CHANNEL}> --server scope payload",
                    author=interaction.user, guild=self.guild, channel=self.channel,
                    _state=self.bot._connection, attachments=[], mentions=[],
                )
                ctx = await self.bot.get_context(prefix_message)
                with patch.object(commands.Context, "send", new=AsyncMock()), \
                     patch.object(self.bot, "write_log", new=AsyncMock()):
                    await self.bot.invoke(ctx)
                    await asyncio.sleep(0)
                self.assertFalse(ctx.command_failed)
                self.assertEqual(db_call.await_args.args[1:], slash_params)
                self.assertNotIn("server_only", ctx.command.signature)

    async def test_clear_deletes_only_the_requested_amount_and_replies_privately(self):
        self.assertIsNotNone(self.bot.tree.get_command("clear"))
        interaction = self.make_interaction(
            "clear", [{"name": "amount", "type": 4, "value": 5}], user_id=ADMIN,
        )
        perms = discord.Permissions(manage_messages=True, read_message_history=True)
        with patch.object(discord.TextChannel, "permissions_for", return_value=perms), \
             patch.object(discord.TextChannel, "purge", new=AsyncMock(return_value=[None] * 5)) as purge:
            await self.bot.tree._call(interaction)
        purge.assert_awaited_once_with(limit=5)
        self.assertEqual(interaction.followup.send.await_args.kwargs["content"], "Deleted 5 messages.")
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

    async def test_slash_can_create_reaction_trigger_without_a_source_message(self):
        for args, result in ((f"✅ <:party:{ROLE}>", f"✅ party:{ROLE}"),
                             ("not_an_emoji", None)):
            with self.subTest(args=args):
                self.bot.db.fetchval.reset_mock()
                options = [
                    {"name": name, "type": 3, "value": value}
                    for name, value in [("match", "word"), ("pattern", "test"), ("action", "react"), ("args", args)]
                ]
                interaction = self.make_interaction("trigger", [{"name": "add", "type": 1, "options": options}])
                await self.bot.tree._call(interaction)
                if result is None:
                    self.bot.db.fetchval.assert_not_awaited()
                    self.assertIn("can't use", interaction.followup.send.await_args.kwargs["content"])
                else:
                    self.assertEqual(self.bot.db.fetchval.await_args.args[5], result)

    async def test_unauthorized_hybrid_command_replies_privately_even_when_deferred(self):
        interaction = self.make_interaction("admin", [{"name": "list", "type": 1}], user_id=USER)
        await self.bot.tree._call(interaction)
        await asyncio.sleep(0)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.response.send_message.assert_not_awaited()
        reply = interaction.followup.send.await_args
        self.assertEqual(reply.args[0], "You can't use this command.")
        self.assertTrue(reply.kwargs["ephemeral"])
        self.assertIn(("WARNING", "admin list", USER), [c.args[1:] for c in self.bot.db.execute.await_args_list])

    async def test_wrapped_scope_error_responds_before_logging(self):
        interaction = self.make_interaction("clear", user_id=USER)
        error = commands.HybridCommandError(
            app_commands.CommandInvokeError(self.bot.tree.get_command("clear"), OutOfScope())
        )
        ctx = await commands.Context.from_interaction(interaction)

        async def assert_replied(*args):
            interaction.response.send_message.assert_awaited_once()

        with patch.object(self.bot, "write_log", new=AsyncMock(side_effect=assert_replied)) as log:
            await self.bot.on_command_error(ctx, error)
        reply = interaction.response.send_message.await_args
        self.assertEqual(reply.args[0], "Unknown command.")
        self.assertTrue(reply.kwargs["ephemeral"])
        log.assert_awaited_once_with("WARNING", "clear", USER)

    async def test_unhandled_slash_error_logs_original_traceback_and_replies_privately(self):
        interaction = self.make_interaction("command", [{"name": "list", "type": 1}])
        failure = RuntimeError("database unavailable")
        self.bot.db.fetch.side_effect = failure
        with patch.object(botmod.logger, "error") as error_log:
            await self.bot.tree._call(interaction)
            await asyncio.sleep(0)
        reply = interaction.followup.send.await_args
        self.assertEqual(reply.args[0], "Something went wrong while running that command.")
        self.assertTrue(reply.kwargs["ephemeral"])
        self.assertIs(error_log.call_args.kwargs["exc_info"], failure)
        self.assertIsNotNone(failure.__traceback__)
        self.assertIn(("ERROR", "command list", OWNER), [c.args[1:] for c in self.bot.db.execute.await_args_list])

    async def test_stale_application_command_gets_private_unknown_command_reply(self):
        interaction = self.make_interaction("stale", user_id=USER)
        await self.bot.tree._dispatch_error(interaction, app_commands.CommandNotFound("stale", []))
        reply = interaction.response.send_message.await_args
        self.assertEqual(reply.args[0], "Unknown command.")
        self.assertTrue(reply.kwargs["ephemeral"])


if __name__ == "__main__":
    unittest.main()

"""Offline coverage of Discord slash interactions with mocked network and database."""
import asyncio
import json
import os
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

import actions
from errors import OutOfScope


GUILD, CHANNEL, ROLE = (10**15 + n for n in (1, 2, 3))
OWNER, ADMIN, USER, BOT = (10**15 + n for n in (4, 5, 6, 7))


def user_data(user_id):
    return {"id": str(user_id), "username": "tester", "discriminator": "0", "avatar": None}


def channel_data():
    return {"id": str(CHANNEL), "type": 0, "name": "test", "position": 0, "permission_overwrites": []}


def role_data(role_id):
    return {"id": str(role_id), "name": "Test role", "permissions": "0", "position": 0}


def command_row(name="sample", *, guild_id=None, roles=(), channels=(), action="reply"):
    return {
        "name": name, "guild_id": guild_id, "required_roles": list(roles),
        "channel_ids": list(channels), "action_type": action, "reply_text": "Hi {username}",
    }


class SlashTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = botmod.Bot()
        await self.bot._async_setup_hook()
        self.addAsyncCleanup(self.bot.close)
        self.bot.command_prefix = "!"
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
        self.guild._add_member(discord.Member._from_client_user(user=state.user, guild=self.guild, state=state))
        self.channel = self.guild.get_channel(CHANNEL)
        for extension in botmod.EXTENSIONS:
            await self.bot.load_extension(extension)
        self.bot.get_cog("Admin")._admin_ids.add(ADMIN)

    def make_interaction(
        self, name, options=(), *, user_id=OWNER, resolved=None, autocomplete=False, bot=None
    ):
        bot = self.bot if bot is None else bot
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
            state=bot._connection,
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
        clear = self.bot.tree.get_command("clear")
        self.assertIsNotNone(clear)
        amount, = clear.parameters
        self.assertEqual((amount.min_value, amount.max_value), (1, 100))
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

    async def create_panel(self, mode):
        args = f"{mode} | Topics | Pick, {{username}} | news:News | verified:Verify"
        options = [{"name": k, "type": 3, "value": v}
                   for k, v in (("name", "topics"), ("action", "panel"), ("args", args))]
        options.append({"name": "server_only", "type": 5, "value": True})
        self.bot.db.fetch.return_value = [command_row("news", action="role"), command_row("verified", action="giverole")]
        interaction = self.make_interaction("command", [{"name": "add", "type": 1, "options": options}])
        with patch.object(self.bot, "write_log", new=AsyncMock()):
            await self.bot.tree._call(interaction)
            await asyncio.sleep(0)
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn("saved", interaction.followup.send.await_args.kwargs["content"])
        _, name, action, payload, roles, guild, channels = self.bot.db.execute.await_args.args
        self.assertEqual((name, action, roles, guild, channels), ("topics", "panel", [], GUILD, []))
        self.assertEqual(json.loads(payload)["mode"], mode)
        return {**command_row("topics", guild_id=GUILD, action="panel"), "reply_text": payload}

    async def post_panel(self, user_id=ADMIN, name="topics"):
        options = [{"name": "name", "type": 3, "value": name}]
        interaction = self.make_interaction("panel", [{"name": "post", "type": 1, "options": options}], user_id=user_id)
        await self.bot.tree._call(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        reply = interaction.followup.send.await_args
        self.assertTrue(reply.kwargs["ephemeral"])
        self.assertEqual(reply.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        return reply.args[0]

    async def test_panel_creation_and_public_post_with_private_ack(self):
        self.assertIsNotNone(self.bot.tree.get_command("panel"))
        self.assertIsNone(self.bot.get_command("panel"))  # legacy !panel is still free
        for group in ("command", "trigger"):
            params = self.bot.tree.get_command(group).get_command("add").parameters
            choices = next(param.choices for param in params if param.name == "action")
            self.assertEqual("panel" in {c.value for c in choices}, group == "command")
        for mode in ("buttons", "select"):
            row = await self.create_panel(mode)
            self.bot.db.fetchrow.return_value = row
            perms = discord.Permissions(send_messages=True, embed_links=True)
            with patch.dict(actions._last_action_run, clear=True), \
                 patch.object(discord.TextChannel, "permissions_for", return_value=perms), \
                 patch.object(discord.TextChannel, "send", new=AsyncMock()) as public:
                self.assertIn("posted", await self.post_panel())
                sent = public.await_args.kwargs
                self.assertEqual(sent["embed"].description, "Pick, tester")
                self.assertEqual(sent["allowed_mentions"].to_dict(), {"parse": []})
                self.assertEqual(len(sent["view"].children), 2 if mode == "buttons" else 1)
                self.assertIn("Try again", await self.post_panel())
                public.assert_awaited_once()
            self.bot.db.fetchrow.return_value = None

    async def test_panel_post_fails_privately_without_publishing(self):
        self.assertIsNotNone(self.bot.tree.get_command("panel"))
        row = await self.create_panel("select")
        with patch.object(discord.TextChannel, "send", new=AsyncMock()) as public:
            self.bot.db.fetchrow.return_value = row
            self.assertIn("can't use", await self.post_panel(USER))
            self.assertEqual(await self.post_panel(name="bad name"), "Unknown command.")
            for invalid in (None, command_row(), {**row, "guild_id": GUILD + 1}, {**row, "channel_ids": [CHANNEL + 1]}):
                self.bot.db.fetchrow.return_value = invalid
                self.assertEqual(await self.post_panel(), "Unknown command.")
            self.bot.db.fetchrow.return_value = {**row, "required_roles": [ROLE + 1]}
            self.assertIn("role", await self.post_panel())
            self.bot.db.fetchrow.return_value = row
            self.assertIn("permission", await self.post_panel())
            run = self.make_interaction("run", [{"name": "name", "type": 3, "value": "topics"}])
            await self.bot.tree._call(run)
            self.assertIn("/panel post", run.followup.send.await_args.args[0])
            self.assertTrue(run.followup.send.await_args.kwargs["ephemeral"])
            public.assert_not_awaited()
            public.side_effect = discord.Forbidden(NS(status=403, reason="Forbidden"), "missing permission")
            perms = discord.Permissions(send_messages=True, embed_links=True)
            with patch.dict(actions._last_action_run, clear=True), \
                 patch.object(discord.TextChannel, "permissions_for", return_value=perms):
                self.assertIn("permission", await self.post_panel())
                public.assert_awaited_once()

    def test_action_help_fits_one_message_and_explains_reposting(self):
        for slash in (True, False):
            help_text = actions.describe_actions(slash=slash)
            self.assertLessEqual(len(help_text), 2000)
            for term in ("buttons", "select", "1-25", "repost", "/panel post"):
                self.assertIn(term, help_text.lower())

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

    async def test_run_autocomplete_only_suggests_commands_the_caller_can_run(self):
        self.assertIsNotNone(self.bot.tree.get_command("run"))
        self.bot.db.fetch.reset_mock()
        self.bot.db.fetch.return_value = [
            command_row("test-global"),
            command_row("test-guild", guild_id=GUILD, roles=[ROLE], channels=[CHANNEL]),
            command_row("test-other-guild", guild_id=GUILD + 50),
            command_row("test-other-channel", guild_id=GUILD, channels=[CHANNEL + 50]),
            command_row("test-other-role", guild_id=GUILD, roles=[ROLE + 50]),
            command_row("test-prefix-only", action="embedbutton"),
            command_row("test-panel", action="panel"),
            *[command_row(f"test-visible-{i:02}") for i in range(30)],
        ]
        interaction = self.make_interaction(
            "run", [{"name": "name", "type": 3, "value": "TEST", "focused": True}],
            user_id=USER, autocomplete=True,
        )
        await self.bot.tree._call(interaction)
        interaction.response.defer.assert_not_awaited()
        choices = interaction.response.autocomplete.await_args.args[0]
        self.assertEqual(
            [choice.value for choice in choices],
            ["test-global", "test-guild", *[f"test-visible-{i:02}" for i in range(23)]],
        )
        self.bot.db.fetch.assert_awaited_once()
        query, guild_id, search = self.bot.db.fetch.await_args.args
        self.assertIn("guild_id = $1", query)
        self.assertEqual((guild_id, search), (GUILD, "test%"))

    async def test_run_rejects_non_whitelisted_actions(self):
        self.assertIsNotNone(self.bot.tree.get_command("run"))
        for action in ("dmusers", "dmrole", "embedbutton", "react"):
            with self.subTest(action=action):
                self.bot.db.fetchrow.return_value = command_row(action, action=action)
                interaction = self.make_interaction("run", [{"name": "name", "type": 3, "value": action}])
                await self.bot.tree._call(interaction)
                interaction.response.defer.assert_awaited_once_with(ephemeral=True)
                reply = interaction.followup.send.await_args
                self.assertEqual(reply.args[0], "This command is prefix-only.")
                self.assertTrue(reply.kwargs["ephemeral"])
                self.assertEqual(reply.kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_run_rechecks_scope_before_reporting_the_whitelist(self):
        self.assertIsNotNone(self.bot.tree.get_command("run"))
        self.bot.db.fetchrow.return_value = command_row("moved", channels=[CHANNEL + 50], action="dmrole")
        interaction = self.make_interaction("run", [{"name": "name", "type": 3, "value": "moved"}])
        await self.bot.tree._call(interaction)
        self.assertEqual(interaction.followup.send.await_args.args[0], "Unknown command.")
        self.assertIn(("WARNING", "run", OWNER), [c.args[1:] for c in self.bot.db.execute.await_args_list])

    async def test_run_shares_button_throttle_and_uses_the_invoker_for_placeholders(self):
        self.assertIsNotNone(self.bot.tree.get_command("run"))
        self.bot.db.fetchrow.return_value = command_row("shared")
        interaction = self.make_interaction("run", [{"name": "name", "type": 3, "value": "shared"}], user_id=USER)
        await self.bot.tree._call(interaction)
        self.assertEqual(interaction.followup.send.await_args.args[0], "Hi tester")
        self.assertIn(("INFO", "run:shared", USER), [c.args[1:] for c in self.bot.db.execute.await_args_list])

        button = self.make_interaction("run", user_id=USER)
        button.type = discord.InteractionType.component
        await self.bot.get_cog("Dynamic").handle_button(button, "shared", "shared-panel")
        button.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(button.followup.send.await_args.args[0], "Slow down a little.")
        self.bot.db.fetchrow.assert_awaited_once()

    async def prefix_context(self, content, user_id, *, in_guild=True):
        channel = self.channel if in_guild else NS()
        guild = self.guild if in_guild else None
        message = NS(
            content=content, author=NS(id=user_id, bot=False), guild=guild, channel=channel,
            _state=self.bot._connection, attachments=[], mentions=[],
        )
        return await self.bot.get_context(message)

    async def invoke_prefix(self, content, user_id, *, in_guild=True):
        ctx = await self.prefix_context(content, user_id, in_guild=in_guild)
        with patch.object(commands.Context, "send", new=AsyncMock()) as send:
            await self.bot.invoke(ctx)
            await asyncio.sleep(0)
        return send

    async def test_prefix_help_keeps_hybrid_categories_dropdown_and_signatures(self):
        ctx = await self.prefix_context("!help", OWNER)
        perms = discord.Permissions(embed_links=True, manage_messages=True, read_message_history=True)
        with patch.object(discord.TextChannel, "permissions_for", return_value=perms), \
             patch.object(discord.TextChannel, "send", new=AsyncMock()) as send:
            await self.bot.invoke(ctx)
            overview = send.await_args.kwargs
            self.assertIn("`ping`", {f.name: f.value for f in overview["embed"].fields}["Utils"])
            view = overview["view"]
            dynamic = next(option for option in view.category_select.options if option.label == "Dynamic")
            interaction = NS(
                user=ctx.author, data={"values": [dynamic.value]},
                response=NS(edit_message=AsyncMock()),
            )
            await view._scheduled_task(view.category_select, interaction)
            selected = interaction.response.edit_message.await_args.kwargs["embed"]
            self.assertIn("`!command`", selected.description)
            view.stop()

            ctx = await self.prefix_context("!help command add", OWNER)
            await self.bot.invoke(ctx)
            usage = {f.name: f.value for f in send.await_args.kwargs["embed"].fields}["Usage"]
            self.assertEqual(usage, "`!command add <name> <action> <args>`")

    async def test_only_owner_can_sync_and_guild_modes_require_a_server(self):
        self.assertIsNotNone(self.bot.get_command("sync"))
        with patch.object(self.bot.tree, "sync", new=AsyncMock(return_value=[])) as sync:
            for user_id in (ADMIN, USER):
                send = await self.invoke_prefix("!sync", user_id)
                self.assertIn("Only the bot owner", send.await_args.args[0])
            for mode in ("guild", "clear"):
                send = await self.invoke_prefix(f"!sync {mode}", OWNER, in_guild=False)
                self.assertIn("only be used in a server", send.await_args.args[0])
            sync.assert_not_awaited()
            send = await self.invoke_prefix("!sync", OWNER, in_guild=False)
            self.assertIn("globally", send.await_args.args[0])
            self.assertIsNone(sync.await_args.kwargs.get("guild"))

    async def test_slash_sync_is_owner_only_and_private(self):
        self.assertIsNotNone(self.bot.tree.get_command("sync"))
        options = [{"name": "mode", "type": 3, "value": "guild"}]
        with patch.object(self.bot.tree, "sync", new=AsyncMock(return_value=[])) as sync:
            denied = self.make_interaction("sync", options, user_id=ADMIN)
            await self.bot.tree._call(denied)
            await asyncio.sleep(0)
            self.assertIn("Only the bot owner", denied.followup.send.await_args.args[0])
            self.assertTrue(denied.followup.send.await_args.kwargs["ephemeral"])
            sync.assert_not_awaited()

            allowed = self.make_interaction("sync", options)
            await self.bot.tree._call(allowed)
            self.assertIn("to this server", allowed.followup.send.await_args.kwargs["content"])
            self.assertTrue(allowed.followup.send.await_args.kwargs["ephemeral"])
            sync.assert_awaited_once_with(guild=self.guild)

    async def test_sync_guild_and_clear_publish_only_the_current_guild(self):
        self.assertIsNotNone(self.bot.get_command("sync"))
        global_names = {cmd.name for cmd in self.bot.tree.get_commands()}

        async def capture_names(*, guild):
            self.assertEqual(guild.id, GUILD)
            return self.bot.tree.get_commands(guild=guild)

        with patch.object(self.bot.tree, "sync", new=AsyncMock(side_effect=capture_names)) as sync:
            await self.invoke_prefix("!sync guild", OWNER)
            self.assertEqual({cmd.name for cmd in self.bot.tree.get_commands(guild=self.guild)}, global_names)
            await self.invoke_prefix("!sync clear", OWNER)
            self.assertEqual(self.bot.tree.get_commands(guild=self.guild), [])
            self.assertEqual({cmd.name for cmd in self.bot.tree.get_commands()}, global_names)
            self.assertEqual(sync.await_count, 2)

    async def test_command_mode_controls_dispatch_and_preserves_opt_in_sync(self):
        cases = (
            ("", True, True, True),
            ("both", True, True, False),
            ("prefix", True, False, True),
            (" SLASH ", False, True, True),
            ("slash", False, True, False),
        )
        for mode, prefix, slash, startup_sync in cases:
            with self.subTest(mode=mode, startup_sync=startup_sync), patch.dict(
                os.environ, COMMAND_MODE=mode, DEV_GUILD_ID=str(GUILD) if startup_sync else "",
                SYNC_ON_START="true" if startup_sync else "false",
            ):
                async with botmod.Bot() as bot:
                    bot._connection.user = discord.ClientUser(state=bot._connection, data=user_data(BOT))
                    with patch.object(botmod, "create_database", new=AsyncMock(return_value=self.bot.db)), \
                         patch.object(bot.tree, "sync", new=AsyncMock(return_value=[])) as sync:
                        await bot.setup_hook()

                    message = NS(content="!ping", author=NS(id=USER, bot=False), _state=bot._connection)
                    self.assertEqual((await bot.get_context(message)).valid, prefix)
                    self.assertEqual(bot.help_command is not None, prefix)
                    for name in ("ping", "run", "sync", "panel"):
                        self.assertEqual(bot.tree.get_command(name) is not None, slash, name)
                    self.assertEqual(sync.await_count, int(slash and startup_sync))

                    if slash and not prefix:
                        interaction = self.make_interaction("ping", user_id=USER, bot=bot)
                        with patch.object(type(bot), "latency", 0.042):
                            await bot.tree._call(interaction)
                        self.assertIn("Pong", interaction.followup.send.await_args.kwargs["content"])
                        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])

    async def test_invalid_command_mode_fails_with_a_configuration_error(self):
        with patch.dict(os.environ, COMMAND_MODE="invalid"):
            with self.assertRaisesRegex(ValueError, "COMMAND_MODE"):
                botmod.Bot()

    async def test_prefix_mode_clears_only_the_requested_scope(self):
        other_guild = discord.Object(id=GUILD + 1)
        for guild in (self.guild, other_guild):
            self.bot.tree.copy_global_to(guild=guild)

        async def capture_commands(*, guild):
            return self.bot.tree.get_commands(guild=guild)

        with patch.object(self.bot, "command_mode", "prefix", create=True), \
             patch.object(self.bot.tree, "sync", new=AsyncMock(side_effect=capture_commands)) as sync:
            reply = await self.invoke_prefix("!sync clear", OWNER)
            self.assertIn("Cleared this server's slash commands", reply.await_args.args[0])
            self.assertEqual(self.bot.tree.get_commands(guild=self.guild), [])
            self.assertTrue(self.bot.tree.get_commands())
            self.assertTrue(self.bot.tree.get_commands(guild=other_guild))

            reply = await self.invoke_prefix("!sync", OWNER)
            self.assertIn("Cleared global slash commands", reply.await_args.args[0])
            self.assertEqual(self.bot.tree.get_commands(), [])
            self.assertTrue(self.bot.tree.get_commands(guild=other_guild))
            self.assertEqual([call.kwargs["guild"] for call in sync.await_args_list], [self.guild, None])

    async def test_startup_sync_opt_in_and_extension_load_smoke(self):
        scenarios = (
            ("", "false", False, None),
            ("", "true", True, None),
            (str(GUILD), "true", True, GUILD),
            ("invalid", "true", False, None),
        )
        for dev_guild, sync_on_start, should_sync, guild_id in scenarios:
            with self.subTest(dev_guild=dev_guild, sync_on_start=sync_on_start):
                async with botmod.Bot() as bot:
                    async def capture_names(*, guild=None):
                        self.assertEqual(getattr(guild, "id", None), guild_id)
                        commands = bot.tree.get_commands(guild=guild)
                        self.assertEqual(
                            {cmd.name for cmd in commands},
                            {"ping", "botinfo", "clear", "admin", "command", "trigger", "run", "sync", "panel"},
                        )
                        return commands

                    with patch.dict(os.environ, DEV_GUILD_ID=dev_guild, SYNC_ON_START=sync_on_start), \
                         patch.object(botmod, "create_database", new=AsyncMock(return_value=self.bot.db)), \
                         patch.object(bot.tree, "sync", new=AsyncMock(side_effect=capture_names)) as sync:
                        await bot.setup_hook()
                        self.assertEqual(set(bot.extensions), set(botmod.EXTENSIONS))
                        self.assertEqual(sync.await_count, int(should_sync))


if __name__ == "__main__":
    unittest.main()

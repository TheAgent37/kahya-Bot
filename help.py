"""Embed-based help command and category dropdown for Kahya."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import discord
from discord.ext import commands

logger = logging.getLogger("bot.help")

# ------------------------------------------------------------------ appearance
EMBED_COLOUR = discord.Colour.blurple()
ERROR_EMBED_COLOUR = discord.Colour.red()

EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELD_NAME_LIMIT = 256
EMBED_FIELD_VALUE_LIMIT = 1024
EMBED_MAX_FIELDS = 25
EMBED_TOTAL_LIMIT = 6000
TEXT_MESSAGE_LIMIT = 2000

HELP_VIEW_TIMEOUT = 120.0
MAX_SELECT_OPTIONS = 25
MAX_SELECT_CATEGORIES = MAX_SELECT_OPTIONS - 1  # one option is reserved for Overview

OVERVIEW_OPTION_LABEL = "Overview"
OVERVIEW_OPTION_VALUE = "overview"
CATEGORY_OPTION_PREFIX = "category:"

# --------------------------------------------------------------- user-facing text
OVERVIEW_TITLE = "Help"
OVERVIEW_DESCRIPTION = "Browse the commands below, or pick a category from the menu."
ERROR_TITLE = "Help error"
CUSTOM_COMMANDS_NAME = "Custom Commands"
CUSTOM_COMMANDS_DESCRIPTION = "Custom commands created at runtime."
OTHER_COMMANDS_NAME = "Other Commands"
OTHER_COMMANDS_DESCRIPTION = "Commands registered directly on the bot."
NO_COMMANDS = "No commands available."
NO_SUBCOMMANDS = "No subcommands available."
NO_DESCRIPTION = "No description available."
USAGE_FIELD = "Usage"
ALIASES_FIELD = "Aliases"
SELECT_PLACEHOLDER = "Choose a category..."
SELECT_EXPIRED_PLACEHOLDER = "Help menu expired."
MENU_NOT_FOR_YOU = "This help menu isn't for you."
FOOTER_HINT = "Use {prefix}help <command> or {prefix}help <category> for details."
HELP_COMMAND_DESCRIPTION = "Show available commands and categories."
MORE_COMMANDS_FORMAT = "... and {count} more {label}."
MORE_CATEGORIES_FIELD = "More"
MORE_CATEGORIES_NOTE = "{count} more categories are not shown; use the menu."
CATEGORY_NOT_FOUND = "Category `{name}` is no longer available."
EMBED_FALLBACK_NOTE = 'The bot needs the "Embed Links" permission for the full help.'


@dataclass(frozen=True)
class HelpCategory:
    """A category shown in the overview and the dropdown."""

    kind: str
    label: str
    cog_name: str | None = None


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def _join_inline_code(names: list[str], limit: int) -> str:
    if not names:
        return NO_COMMANDS
    parts = [f"`{name}`" for name in names]
    full = " ".join(parts)
    if len(full) <= limit:
        return full

    kept: list[str] = []
    for index, part in enumerate(parts):
        remaining = len(parts) - index - 1
        suffix = f" ... and {remaining} more" if remaining else ""
        candidate = " ".join([*kept, part]) + suffix
        if len(candidate) > limit:
            break
        kept.append(part)
    remaining = len(parts) - len(kept)
    if not kept:
        return _clip(full, limit)
    suffix = f" ... and {remaining} more" if remaining else ""
    return _clip(" ".join(kept) + suffix, limit)


def _build_description(
    header: str,
    entries: list[str],
    empty_text: str,
    *,
    limit: int,
    more_label: str,
) -> str:
    header = _clip(header or "", limit)
    if not entries:
        text = f"{header}\n\n{empty_text}" if header else empty_text
        return _clip(text, limit)

    kept: list[str] = []
    current_len = len(header)
    for entry in entries:
        separator_len = 2 if (header or kept) else 0
        if current_len + separator_len + len(entry) > limit:
            break
        kept.append(entry)
        current_len += separator_len + len(entry)

    remaining = len(entries) - len(kept)
    while True:
        suffix = MORE_COMMANDS_FORMAT.format(count=remaining, label=more_label) if remaining else ""
        text = header
        if kept:
            text += ("\n\n" if text else "") + "\n\n".join(kept)
        if suffix:
            text += ("\n\n" if text else "") + suffix
        if len(text) <= limit:
            return text
        if kept:
            kept.pop()
            remaining = len(entries) - len(kept)
            continue
        return _clip(text, limit)


def _embed_to_text(embed: discord.Embed) -> str:
    parts: list[str] = []
    if embed.title:
        parts.append(embed.title)
    if embed.description:
        parts.append(embed.description)
    for field in embed.fields:
        parts.append(f"{field.name}: {field.value}")
    if embed.footer and embed.footer.text:
        parts.append(embed.footer.text)
    note = EMBED_FALLBACK_NOTE
    budget = max(TEXT_MESSAGE_LIMIT - len(note) - 2, 0)
    body = _clip("\n\n".join(parts), budget)
    if body:
        return _clip(f"{body}\n\n{note}", TEXT_MESSAGE_LIMIT)
    return note


def _command_summary(command: commands.Command) -> str:
    if command.extras.get("dynamic"):
        return ""
    if command.brief:
        return command.brief.strip()
    return command.short_doc.strip()


class KahyaHelp(commands.HelpCommand):
    """Send embed-based help pages with a category dropdown."""

    def __init__(self) -> None:
        super().__init__(
            verify_checks=True,
            command_attrs={"help": HELP_COMMAND_DESCRIPTION},
        )

    # --------------------------------------------------------------- helpers
    @property
    def prefix(self) -> str:
        return self.context.clean_prefix

    def _footer_text(self) -> str:
        return FOOTER_HINT.format(prefix=self.prefix)

    def _usage(self, command: commands.Command) -> str:
        base = f"{self.prefix}{command.qualified_name}"
        return f"{base} {command.signature}".strip()

    def _is_help_command(self, command: commands.Command) -> bool:
        help_command = getattr(self.context.bot, "help_command", None)
        if help_command is not None and command is help_command:
            return True
        return (
            command.name == "help"
            and command.cog is None
            and not command.extras.get("dynamic")
        )

    def _command_entry(self, command: commands.Command) -> str:
        usage = self._usage(command)
        summary = _command_summary(command)
        if not summary and command.extras.get("dynamic"):
            dynamic_cog = self.context.bot.get_cog("Dynamic")
            describe = getattr(dynamic_cog, "describe_command_scope", None)
            if describe is not None:
                summary = describe(command.name) or ""
        if summary:
            return f"**`{usage}`**\n{_clip(summary, 500)}"
        return f"**`{usage}`**"

    def _base_embed(self, title: str, description: str) -> discord.Embed:
        embed = discord.Embed(
            title=_clip(title, EMBED_TITLE_LIMIT),
            description=_clip(description, EMBED_DESCRIPTION_LIMIT),
            colour=EMBED_COLOUR,
        )
        embed.set_footer(text=self._footer_text())
        return embed

    def _can_send_embeds(self, channel) -> bool:
        guild = getattr(channel, "guild", None)
        if guild is None:
            return True
        me = getattr(guild, "me", None)
        if me is None or not hasattr(channel, "permissions_for"):
            return True
        try:
            permissions = channel.permissions_for(me)
        except (AttributeError, TypeError):
            return True
        return bool(getattr(permissions, "embed_links", True))

    async def _send_embed(self, embed: discord.Embed, *, view: discord.ui.View | None = None):
        channel = self.get_destination()
        if self._can_send_embeds(channel):
            kwargs = {"embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
            if view is not None:
                kwargs["view"] = view
            try:
                message = await channel.send(**kwargs)
                return message, view
            except discord.Forbidden:
                pass
        guild = getattr(channel, "guild", None)
        logger.warning(
            "Falling back to plain-text help in guild %s channel %s (embed links unavailable)",
            getattr(guild, "id", None),
            getattr(channel, "id", None),
        )
        message = await channel.send(
            content=_embed_to_text(embed),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return message, None

    async def _overview_payload(
        self, mapping: dict[commands.Cog | None, list[commands.Command]]
    ) -> tuple[discord.Embed, list[HelpCategory]]:
        categories: list[HelpCategory] = []
        fields: list[tuple[str, str]] = []

        for cog, cog_commands in mapping.items():
            if cog is None:
                continue
            visible = await self.filter_commands(cog_commands, sort=True)
            visible = [c for c in visible if not self._is_help_command(c)]
            if not visible:
                continue
            label = cog.qualified_name
            categories.append(HelpCategory("cog", label, label))
            fields.append(
                (
                    label,
                    _join_inline_code([c.name for c in visible], EMBED_FIELD_VALUE_LIMIT),
                )
            )

        cogless = [
            c for c in mapping.get(None, []) if not self._is_help_command(c)
        ]
        custom_commands = [c for c in cogless if c.extras.get("dynamic")]
        other_commands = [c for c in cogless if not c.extras.get("dynamic")]
        visible_custom = await self.filter_commands(custom_commands, sort=True)
        categories.append(HelpCategory("custom", CUSTOM_COMMANDS_NAME))
        fields.append(
            (
                CUSTOM_COMMANDS_NAME,
                _join_inline_code(
                    [c.name for c in visible_custom], EMBED_FIELD_VALUE_LIMIT
                ),
            )
        )
        visible_other = await self.filter_commands(other_commands, sort=True)
        if visible_other:
            categories.append(HelpCategory("other", OTHER_COMMANDS_NAME))
            fields.append(
                (
                    OTHER_COMMANDS_NAME,
                    _join_inline_code(
                        [c.name for c in visible_other], EMBED_FIELD_VALUE_LIMIT
                    ),
                )
            )

        embed = discord.Embed(
            title=OVERVIEW_TITLE,
            description=OVERVIEW_DESCRIPTION,
            colour=EMBED_COLOUR,
        )
        embed.set_footer(text=self._footer_text())

        added = 0
        for name, value in fields:
            if added >= EMBED_MAX_FIELDS - 1:
                break
            clipped_name = _clip(name, EMBED_FIELD_NAME_LIMIT)
            clipped_value = _clip(value, EMBED_FIELD_VALUE_LIMIT)
            reserve = 128 if len(fields) > added + 1 else 0
            if len(embed) + len(clipped_name) + len(clipped_value) > EMBED_TOTAL_LIMIT - reserve:
                break
            embed.add_field(name=clipped_name, value=clipped_value, inline=False)
            added += 1

        omitted = len(fields) - added
        if omitted:
            note = _clip(
                MORE_CATEGORIES_NOTE.format(count=omitted), EMBED_FIELD_VALUE_LIMIT
            )
            if (
                len(embed.fields) < EMBED_MAX_FIELDS
                and len(embed) + len(MORE_CATEGORIES_FIELD) + len(note)
                <= EMBED_TOTAL_LIMIT
            ):
                embed.add_field(name=MORE_CATEGORIES_FIELD, value=note, inline=False)

        return embed, categories

    # -------------------------------------------------------- embed builders
    async def build_overview_embed(self) -> discord.Embed:
        embed, _ = await self._overview_payload(self.get_bot_mapping())
        return embed

    async def build_cog_embed(self, cog: commands.Cog) -> discord.Embed:
        visible = await self.filter_commands(cog.get_commands(), sort=True)
        visible = [c for c in visible if not self._is_help_command(c)]
        description = _build_description(
            cog.description or NO_DESCRIPTION,
            [self._command_entry(c) for c in visible],
            NO_COMMANDS,
            limit=EMBED_DESCRIPTION_LIMIT,
            more_label="commands",
        )
        return self._base_embed(cog.qualified_name, description)

    async def build_custom_commands_embed(self) -> discord.Embed:
        commands_list = [
            c
            for c in self.context.bot.commands
            if c.cog is None
            and not self._is_help_command(c)
            and c.extras.get("dynamic")
        ]
        visible = await self.filter_commands(commands_list, sort=True)
        description = _build_description(
            CUSTOM_COMMANDS_DESCRIPTION,
            [self._command_entry(c) for c in visible],
            NO_COMMANDS,
            limit=EMBED_DESCRIPTION_LIMIT,
            more_label="commands",
        )
        return self._base_embed(CUSTOM_COMMANDS_NAME, description)

    async def build_other_commands_embed(self) -> discord.Embed:
        commands_list = [
            c
            for c in self.context.bot.commands
            if c.cog is None
            and not self._is_help_command(c)
            and not c.extras.get("dynamic")
        ]
        visible = await self.filter_commands(commands_list, sort=True)
        description = _build_description(
            OTHER_COMMANDS_DESCRIPTION,
            [self._command_entry(c) for c in visible],
            NO_COMMANDS,
            limit=EMBED_DESCRIPTION_LIMIT,
            more_label="commands",
        )
        return self._base_embed(OTHER_COMMANDS_NAME, description)

    async def build_group_embed(self, group: commands.Group) -> discord.Embed:
        visible = await self.filter_commands(group.commands, sort=True)
        description = _build_description(
            _command_summary(group) or NO_DESCRIPTION,
            [self._command_entry(c) for c in visible],
            NO_SUBCOMMANDS,
            limit=EMBED_DESCRIPTION_LIMIT,
            more_label="subcommands",
        )
        embed = self._base_embed(f"{self.prefix}{group.qualified_name}", description)
        usage = self._usage(group)
        embed.add_field(
            name=USAGE_FIELD,
            value=_clip(f"`{usage}`", EMBED_FIELD_VALUE_LIMIT),
            inline=False,
        )
        return embed

    async def build_command_embed(self, command: commands.Command) -> discord.Embed:
        usage = self._usage(command)
        embed = self._base_embed(
            f"{self.prefix}{command.qualified_name}",
            _command_summary(command) or NO_DESCRIPTION,
        )
        embed.add_field(
            name=USAGE_FIELD,
            value=_clip(f"`{usage}`", EMBED_FIELD_VALUE_LIMIT),
            inline=False,
        )
        if command.aliases:
            aliases = ", ".join(f"`{self.prefix}{alias}`" for alias in command.aliases)
            budget = EMBED_TOTAL_LIMIT - len(embed) - len(ALIASES_FIELD)
            if budget > 0:
                embed.add_field(
                    name=ALIASES_FIELD,
                    value=_clip(aliases, min(EMBED_FIELD_VALUE_LIMIT, budget)),
                    inline=False,
                )
        return embed

    def build_error_embed(self, error: str) -> discord.Embed:
        return discord.Embed(
            title=ERROR_TITLE,
            description=_clip(str(error), EMBED_DESCRIPTION_LIMIT),
            colour=ERROR_EMBED_COLOUR,
        )

    async def build_category_embed(self, category: HelpCategory) -> discord.Embed:
        if category.kind == "custom":
            return await self.build_custom_commands_embed()
        if category.kind == "other":
            return await self.build_other_commands_embed()
        cog = self.context.bot.get_cog(category.cog_name or category.label)
        if cog is None:
            return self.build_error_embed(
                CATEGORY_NOT_FOUND.format(name=category.label)
            )
        return await self.build_cog_embed(cog)

    # ------------------------------------------------------------- dispatch
    async def send_bot_help(
        self, mapping: dict[commands.Cog | None, list[commands.Command]]
    ) -> None:
        embed, categories = await self._overview_payload(mapping)
        view = HelpView(self, categories)
        message, sent_view = await self._send_embed(embed, view=view)
        if sent_view is not None and message is not None:
            view.message = message

    async def send_cog_help(self, cog: commands.Cog) -> None:
        embed = await self.build_cog_embed(cog)
        await self._send_embed(embed)

    async def send_group_help(self, group: commands.Group) -> None:
        await self._send_command_path(group.qualified_name)

    async def send_command_help(self, command: commands.Command) -> None:
        await self._send_command_path(command.qualified_name)

    async def send_custom_commands_help(self) -> None:
        embed = await self.build_custom_commands_embed()
        await self._send_embed(embed)

    async def send_other_commands_help(self) -> None:
        embed = await self.build_other_commands_embed()
        await self._send_embed(embed)

    async def send_error_message(self, error: str) -> None:
        await self._send_embed(self.build_error_embed(error))

    async def _send_command_path(self, path: str) -> None:
        # Keep hidden-but-runnable commands accessible by name without listing them.
        direct_help = self.copy()
        direct_help.context = self.context
        direct_help.show_hidden = True

        parent = None
        registry = self.context.bot.all_commands
        for key in path.split(" "):
            # Run the same checks for denied and unknown names. Aliases share a check.
            visible = set(await direct_help.filter_commands(dict.fromkeys(registry.values())))
            target = registry.get(key)
            if target not in visible or target is None:
                name = self.remove_mentions(key)
                if parent is None:
                    error = await discord.utils.maybe_coroutine(self.command_not_found, name)
                elif registry and not visible:
                    # The default formatter counts even inaccessible subcommands.
                    error = f'Command "{parent.qualified_name}" has no subcommands.'
                else:
                    error = await discord.utils.maybe_coroutine(self.subcommand_not_found, parent, name)
                await self.send_error_message(error)
                return
            parent = target
            registry = target.all_commands if isinstance(target, commands.Group) else {}

        if isinstance(parent, commands.Group):
            embed = await self.build_group_embed(parent)
        else:
            embed = await self.build_command_embed(parent)
        await self._send_embed(embed)

    async def command_callback(
        self, ctx: commands.Context, /, *, command: str | None = None
    ) -> None:
        await self.prepare_help_command(ctx, command)
        if command is None:
            await self.send_bot_help(self.get_bot_mapping())
            return

        topic = command.strip().casefold()
        if topic == CUSTOM_COMMANDS_NAME.casefold():
            await self.send_custom_commands_help()
        elif topic == OTHER_COMMANDS_NAME.casefold():
            await self.send_other_commands_help()
        else:
            cog = ctx.bot.get_cog(command)
            if cog is not None:
                await self.send_cog_help(cog)
            else:
                await self._send_command_path(command)


class HelpView(discord.ui.View):
    """Per-message category dropdown for the help overview."""

    def __init__(
        self,
        help_command: KahyaHelp,
        categories: list[HelpCategory],
        *,
        timeout: float = HELP_VIEW_TIMEOUT,
    ) -> None:
        super().__init__(timeout=timeout)
        self.help_command = help_command
        self.owner_id = help_command.context.author.id
        self.message: discord.Message | None = None
        self._categories = self._select_categories(categories)

        options = [
            discord.SelectOption(
                label=OVERVIEW_OPTION_LABEL,
                value=OVERVIEW_OPTION_VALUE,
                default=True,
            )
        ]
        for index, category in enumerate(self._categories):
            options.append(
                discord.SelectOption(
                    label=_clip(category.label, 100),
                    value=f"{CATEGORY_OPTION_PREFIX}{index}",
                )
            )

        self.category_select = discord.ui.Select(
            placeholder=SELECT_PLACEHOLDER,
            min_values=1,
            max_values=1,
            options=options,
        )
        self.category_select.callback = self._select_callback
        self.add_item(self.category_select)

    @staticmethod
    def _select_categories(categories: list[HelpCategory]) -> list[HelpCategory]:
        if len(categories) <= MAX_SELECT_CATEGORIES:
            return list(categories)
        custom = [c for c in categories if c.kind == "custom"]
        other = [c for c in categories if c.kind != "custom"]
        room = MAX_SELECT_CATEGORIES - len(custom)
        return other[:room] + custom[:MAX_SELECT_CATEGORIES - room]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        try:
            await interaction.response.send_message(
                MENU_NOT_FOR_YOU,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.exception("Failed to reject help menu interaction")
        return False

    def _set_default_option(self, selected: str) -> None:
        matched = False
        for option in self.category_select.options:
            option.default = option.value == selected
            matched = matched or option.default
        if not matched and self.category_select.options:
            self.category_select.options[0].default = True

    async def _select_callback(self, interaction: discord.Interaction) -> None:
        values = self.category_select.values
        selected = values[0] if values else OVERVIEW_OPTION_VALUE
        if selected == OVERVIEW_OPTION_VALUE:
            embed = await self.help_command.build_overview_embed()
        else:
            try:
                index = int(selected.removeprefix(CATEGORY_OPTION_PREFIX))
                category = self._categories[index]
            except (ValueError, IndexError):
                embed = self.help_command.build_error_embed(
                    CATEGORY_NOT_FOUND.format(name=selected)
                )
            else:
                embed = await self.help_command.build_category_embed(category)

        self._set_default_option(selected)
        try:
            await interaction.response.edit_message(embed=embed, view=self)
        except discord.NotFound:
            logger.info(
                "Help menu message no longer exists for interaction %s",
                getattr(interaction, "id", "?"),
            )
        except discord.HTTPException:
            logger.exception("Failed to edit help menu message")

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        self.category_select.placeholder = SELECT_EXPIRED_PLACEHOLDER
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception("Failed to disable expired help menu")

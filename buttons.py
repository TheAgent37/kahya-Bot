"""Persistent button items and interaction adapters for custom commands."""
import discord

from actions import NAME_PATTERN, NO_MENTIONS, ActionError, Panel


class InteractionChannel:
    """Channel stand-in that sends every reply as an ephemeral followup."""

    def __init__(self, interaction) -> None:
        self._interaction = interaction
        self.sent = False
        channel = interaction.channel
        self.id = getattr(channel, "id", None)
        mention = getattr(channel, "mention", None)
        if not mention and self.id is not None:
            mention = f"<#{self.id}>"
        self.mention = mention or "#unknown"

    async def send(self, content=None, **kwargs):
        self.sent = True
        kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
        return await self._interaction.followup.send(
            content, ephemeral=True, **kwargs
        )


class InteractionMessage:
    """Minimal message-like object for running a custom action from an interaction."""

    def __init__(self, interaction, name=None) -> None:
        self.author = interaction.user
        self.guild = interaction.guild
        self.id = getattr(interaction, "id", None)
        self.channel = InteractionChannel(interaction)
        self.cooldown_scope = name

    async def add_reaction(self, *args, **kwargs):
        raise ActionError("This action can't be used with a button.")


class CommandButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=rf"\Akahya:eb:(?P<name>{NAME_PATTERN}):(?P<panel>{NAME_PATTERN})\Z",
):
    """A persistent button whose custom_id stores the target and panel command names."""

    def __init__(self, name: str, panel_name: str, label: str = "Run") -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.primary,
                custom_id=f"kahya:eb:{name}:{panel_name}",
            )
        )
        self.name = name
        self.panel_name = panel_name

    @property
    def label(self):
        return self.item.label

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(match["name"], match["panel"], getattr(item, "label", None) or "Run")

    async def callback(self, interaction):
        cog = interaction.client.get_cog("Dynamic")
        if cog is None:
            await interaction.response.send_message(
                "This button is unavailable right now.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await cog.handle_button(interaction, self.name, self.panel_name)


class _PanelItem:
    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):
        return cls(item)

    async def callback(self, interaction):
        cog = interaction.client.get_cog("Dynamic")
        if cog is None:
            await interaction.response.send_message(
                "This panel is unavailable right now.", ephemeral=True, allowed_mentions=NO_MENTIONS
            )
            return
        fields = self.template.fullmatch(self.custom_id)
        if isinstance(self, PanelButton):
            mode, index = "buttons", fields["index"]
        else:
            values = (interaction.data or {}).get("values")
            mode = "select"
            index = values[0] if isinstance(values, list) and len(values) == 1 else None
        await cog.handle_panel(interaction, fields["panel"], fields["revision"], mode, index)


_PANEL_ID = rf"(?P<panel>{NAME_PATTERN}):(?P<revision>[0-9a-f]{{16}})"


class PanelButton(
    _PanelItem, discord.ui.DynamicItem[discord.ui.Button],
    template=rf"\Akahya:pb:{_PANEL_ID}:(?P<index>[^:]*)\Z",
):
    """Validate the index after deferring, including malformed button values."""


class PanelSelect(
    _PanelItem, discord.ui.DynamicItem[discord.ui.Select],
    template=rf"\Akahya:ps:{_PANEL_ID}\Z",
):
    """One choice from the current revision of a saved panel."""


def panel_view(name: str, panel: Panel) -> discord.ui.View:
    def component_id(kind, suffix=""):
        value = f"kahya:{kind}:{name}:{panel.revision}{suffix}"
        if len(value) > 100:
            raise ActionError("Panel component ID exceeds 100 characters.")
        return value

    view = discord.ui.View(timeout=None)
    if panel.mode == "buttons":
        for i, (_, label) in enumerate(panel.options):
            view.add_item(PanelButton(discord.ui.Button(
                label=label, style=discord.ButtonStyle.primary, row=i // 5,
                custom_id=component_id("pb", f":{i}"),
            )))
    else:
        view.add_item(PanelSelect(discord.ui.Select(
            custom_id=component_id("ps"), min_values=1, max_values=1,
            options=[discord.SelectOption(label=label, value=str(i))
                     for i, (_, label) in enumerate(panel.options)],
        )))
    return view

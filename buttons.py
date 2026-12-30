"""Persistent button items and interaction adapters for custom commands."""
import discord

from actions import NAME_PATTERN, ActionError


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

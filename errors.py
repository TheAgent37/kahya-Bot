from discord.ext import commands


class NotAuthorized(commands.CheckFailure):
    """The user is neither the bot owner nor listed in bot_admins."""


class OutOfScope(commands.CheckFailure):
    """The command exists, but not in this server/channel. Ignored silently."""

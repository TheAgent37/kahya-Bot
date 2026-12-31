from discord.ext import commands


class NotAuthorized(commands.CheckFailure):
    """The user is neither the bot owner nor listed in bot_admins."""


class OutOfScope(commands.CheckFailure):
    """Outside the command's server/channel. Silent for prefix, private denial otherwise."""

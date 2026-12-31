from discord.ext import commands

from errors import NotAuthorized


async def is_admin(ctx: commands.Context) -> bool:
    """True for the bot owner and users listed in bot_admins (fails closed)."""
    admin = ctx.bot.get_cog("Admin")
    return admin is not None and await admin.is_authorized(ctx.author)


def admin_only(*, owner_only: bool = False, guild_only: bool = False, bot_permissions=()):
    """Restrict a command to the bot owner / bot admins.

    Everything lives in ONE predicate on purpose: discord.py may evaluate stacked check
    decorators in either order (it depends on how often the command object is copied),
    so splitting this into several decorators could answer strangers before the
    authorization check runs. Here the authorization check always runs first, and
    non-admins get no prefix reply and a private slash denial.
    """

    async def predicate(ctx: commands.Context) -> bool:
        if not await is_admin(ctx):
            raise NotAuthorized()
        if owner_only and not await ctx.bot.is_owner(ctx.author):
            raise commands.NotOwner()
        if guild_only and ctx.guild is None:
            raise commands.NoPrivateMessage()
        if bot_permissions:
            perms = ctx.channel.permissions_for(ctx.me)
            missing = [p for p in bot_permissions if not getattr(perms, p)]
            if missing:
                raise commands.BotMissingPermissions(missing)
        return True

    return commands.check(predicate)

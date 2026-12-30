import logging

import discord
from discord.ext import commands

from checks import admin_only

logger = logging.getLogger("bot.admin")


class Admin(commands.Cog, description="Manage bot admins."):
    """Maintains the list of bot admins used by the admin_only() check."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._admin_ids: set[int] = set()

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetch("SELECT user_id FROM bot_admins")
        self._admin_ids = {r["user_id"] for r in rows}
        logger.info("Loaded %d bot admins", len(self._admin_ids))

    async def is_authorized(self, user: discord.abc.User) -> bool:
        return user.id in self._admin_ids or await self.bot.is_owner(user)

    # --------------------------------------------------------------- commands
    @commands.group(name="admin", invoke_without_command=True)
    @admin_only()
    async def admin_group(self, ctx: commands.Context) -> None:
        """Manage bot admins."""
        p = ctx.clean_prefix
        await ctx.send(f"Usage: `{p}admin add <user>` | `{p}admin remove <user>` | `{p}admin list`")

    @admin_group.command(name="add")
    @admin_only(owner_only=True)
    async def add(self, ctx: commands.Context, user: discord.User) -> None:
        """Give a user access to the bot (owner only). Accepts a mention or ID."""
        if user.bot:
            await ctx.send("Bots can't be admins.")
            return
        result = await self.bot.db.execute(
            "INSERT INTO bot_admins (user_id, added_by) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            user.id,
            ctx.author.id,
        )
        if result == 0:
            await ctx.send(f"{user} is already an admin.", allowed_mentions=discord.AllowedMentions.none())
            return
        self._admin_ids.add(user.id)
        await ctx.send(f"{user} (`{user.id}`) added as admin.", allowed_mentions=discord.AllowedMentions.none())

    @admin_group.command(name="remove")
    @admin_only(owner_only=True)
    async def remove(self, ctx: commands.Context, user: discord.User) -> None:
        """Revoke a user's access (owner only)."""
        result = await self.bot.db.execute("DELETE FROM bot_admins WHERE user_id = $1", user.id)
        self._admin_ids.discard(user.id)
        if result == 0:
            await ctx.send(f"{user} wasn't an admin.", allowed_mentions=discord.AllowedMentions.none())
        else:
            await ctx.send(f"{user} removed from admins.", allowed_mentions=discord.AllowedMentions.none())

    @admin_group.command(name="list")
    @admin_only()
    async def list_(self, ctx: commands.Context) -> None:
        """List bot admins."""
        if not self._admin_ids:
            await ctx.send("No admins in the database (only the bot owner has access).")
            return
        lines = [f"<@{uid}> (`{uid}`)" for uid in sorted(self._admin_ids)]
        await ctx.send("Admins:\n" + "\n".join(lines)[:1900], allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Admin(bot))

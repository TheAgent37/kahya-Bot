"""Restriction flags (--role / --channel / --server) and list-filter helpers."""
import re
from dataclasses import dataclass, field

import discord
from discord.ext import commands

from actions import ActionError

MAX_ROLES = 5
MAX_CHANNELS = 10

_TOKEN = r'<@&\d+>|<#\d+>|\d+|["“][^"“”]+["”]'
_FLAG_RE = re.compile(rf"^\s*--(?:(roles?|channels?)\s+({_TOKEN})|(server))(?=\s|$)\s*")
_BAD_FLAG_RE = re.compile(r"^\s*--(?:roles?|channels?)(?=\s|$)")
_ID_RE = re.compile(r"\d{15,20}")


@dataclass
class Scope:
    role_ids: list[int] = field(default_factory=list)
    channel_ids: list[int] = field(default_factory=list)
    server: bool = False

    @property
    def guild_bound(self) -> bool:
        """Any restriction pins the command/trigger to the server it was added in."""
        return self.server or bool(self.role_ids) or bool(self.channel_ids)

    def summary(self) -> str:
        parts = []
        if self.guild_bound:
            parts.append("server-locked")
        if self.role_ids:
            parts.append(f"{len(self.role_ids)} role(s)")
        if self.channel_ids:
            parts.append(f"{len(self.channel_ids)} channel(s)")
        return ", ".join(parts)


async def extract_flags(ctx: commands.Context, text: str) -> tuple[Scope, str]:
    """Strip leading restriction flags from text; return (scope, remaining_text)."""
    scope = Scope()
    while (m := _FLAG_RE.match(text)):
        kind, token, server = m.groups()
        if server:
            scope.server = True
        elif kind.startswith("role"):
            token = token.strip('"“”')
            try:
                role = await commands.RoleConverter().convert(ctx, token)
            except commands.BadArgument:
                raise ActionError(f"I couldn't find the role `{token}`.") from None
            if role.id not in scope.role_ids:
                scope.role_ids.append(role.id)
            if len(scope.role_ids) > MAX_ROLES:
                raise ActionError(f"You can restrict to at most {MAX_ROLES} roles.")
        else:
            token = token.strip('"“”')
            try:
                channel = await commands.GuildChannelConverter().convert(ctx, token)
            except commands.BadArgument:
                raise ActionError(f"I couldn't find the channel `{token}`.") from None
            if channel.id not in scope.channel_ids:
                scope.channel_ids.append(channel.id)
            if len(scope.channel_ids) > MAX_CHANNELS:
                raise ActionError(f"You can restrict to at most {MAX_CHANNELS} channels.")
        text = text[m.end():]

    if _BAD_FLAG_RE.match(text):
        raise ActionError('Usage: `--role <mention|id|"name">`, `--channel <mention|id|"name">`, `--server`')
    if scope.guild_bound and ctx.guild is None:
        raise ActionError("Restrictions only work in a server.")
    return scope, text


async def scope_from_args(
    ctx: commands.Context,
    text: str,
    role: discord.Role | None,
    channel: discord.abc.GuildChannel | None,
    server_only: bool,
) -> tuple[Scope, str]:
    """Use resolved Discord options for slash commands and raw flags for prefix commands."""
    if ctx.interaction is None:
        return await extract_flags(ctx, text)
    return Scope(
        role_ids=[role.id] if role is not None else [],
        channel_ids=[channel.id] if channel is not None else [],
        server=server_only,
    ), text


def channel_allowed(channel, channel_ids) -> bool:
    """Empty restriction = everywhere. Threads and category children match their parent."""
    if not channel_ids:
        return True
    candidates = (
        getattr(channel, "id", None),
        getattr(channel, "parent_id", None),
        getattr(channel, "category_id", None),
    )
    return any(c is not None and c in channel_ids for c in candidates)


def parse_filter(text: str | None) -> int | None:
    """Pull a server/role/channel ID out of an ID or a mention."""
    if text is None:
        return None
    m = _ID_RE.search(text)
    if not m:
        raise ActionError("Give a server, role or channel ID (or a mention) to filter by.")
    return int(m.group())


def matches_filter(filter_id: int, guild_id, role_ids, channel_ids) -> bool:
    return filter_id == guild_id or filter_id in role_ids or filter_id in channel_ids


def describe_scope(guild_id, role_ids, channel_ids) -> str:
    parts = []
    if guild_id:
        parts.append(f"server {guild_id}")
    if channel_ids:
        parts.append("channels " + ", ".join(map(str, channel_ids)))
    if role_ids:
        parts.append("roles " + ", ".join(map(str, role_ids)))
    return "; ".join(parts)


def clip_lines(lines: list[str], header: str = "", limit: int = 1900) -> str:
    out = [header] if header else []
    size = len(header)
    for i, line in enumerate(lines):
        if size + len(line) + 1 > limit:
            out.append(f"... and {len(lines) - i} more")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)

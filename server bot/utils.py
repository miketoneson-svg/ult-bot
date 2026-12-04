import asyncio
import os
import re
import unicodedata
from datetime import timedelta
from pathlib import Path

import discord
from discord import app_commands

# Where the database and uploaded files live. On Railway, attach a Volume: its mount path is picked up automatically.
DATA_DIR = Path(os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or ".")

DEFAULT_COLOR = discord.Color.blurple()
_DURATION_RE = re.compile(r"(\d+)([smhdw])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def make_embed(title=None, description=None, color=None, **kwargs) -> discord.Embed:
    return discord.Embed(
        title=title,
        description=description,
        color=color or DEFAULT_COLOR,
        timestamp=kwargs.pop("timestamp", None),
        **kwargs,
    )


def parse_duration(text: str) -> timedelta | None:
    """'10m', '1h30m', '2d' -> timedelta. Returns None if it can't be parsed."""
    text = text.strip().lower().replace(" ", "")
    matches = _DURATION_RE.findall(text)
    if not matches or "".join(f"{n}{u}" for n, u in matches) != text:
        return None
    seconds = sum(int(n) * _UNITS[u] for n, u in matches)
    return timedelta(seconds=seconds) if seconds > 0 else None


def format_duration(td: timedelta) -> str:
    total = int(td.total_seconds())
    parts = []
    for name, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, total = divmod(total, size)
        if value:
            parts.append(f"{value}{name}")
    return " ".join(parts) or "0s"


def owner_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        # OWNER_ID (comma-separated Discord user IDs) is checked in addition to the Discord application owner
        ids = {x.strip() for x in (os.getenv("OWNER_ID") or "").split(",") if x.strip()}
        if str(interaction.user.id) in ids:
            return True
        return await interaction.client.is_owner(interaction.user)

    return app_commands.check(predicate)


def hierarchy_error(interaction: discord.Interaction, target: discord.Member) -> str | None:
    """Returns an error message if the moderator/bot can't act on target, else None."""
    guild = interaction.guild
    if target.id == interaction.user.id:
        return "You can't do that to yourself."
    if target.id == interaction.client.user.id:
        return "I can't do that to myself."
    if target.id == guild.owner_id:
        return "You can't do that to the server owner."
    if interaction.user.id != guild.owner_id and target.top_role >= interaction.user.top_role:
        return "That member's top role is equal to or higher than yours."
    if target.top_role >= guild.me.top_role:
        return "That member's top role is equal to or higher than mine. Move my role up."
    return None


# Roles with any of these can never be handed out automatically (panels, autorole, level/invite rewards, bulk tools)
DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "manage_webhooks", "ban_members",
             "kick_members", "moderate_members", "manage_messages", "mention_everyone")


def is_dangerous(role: discord.Role) -> bool:
    return any(getattr(role.permissions, name) for name in DANGEROUS)


def role_problem(guild: discord.Guild, actor: discord.Member | None, role: discord.Role) -> str | None:
    if role.is_default() or role.managed:
        return "it's @everyone or managed by an integration"
    if role >= guild.me.top_role:
        return "it's higher than my top role"
    if actor and actor.id != guild.owner_id and role >= actor.top_role:
        return "it's higher than your top role"
    return None


def reward_role_error(guild: discord.Guild, actor: discord.Member, role: discord.Role) -> str | None:
    """Full check for a role someone wants to auto-grant (level/invite rewards): hierarchy AND no dangerous permissions."""
    if is_dangerous(role):
        return "it has moderation permissions"
    return role_problem(guild, actor, role)


def target_perm_error(interaction: discord.Interaction, channel, **perms: bool) -> str | None:
    """has_permissions() checks the channel the command was RUN in. When a command acts on another channel,
    call this to check the user's permissions in the TARGET channel instead."""
    have = channel.permissions_for(interaction.user)
    missing = [name.replace("_", " ").title() for name, want in perms.items() if want and not getattr(have, name)]
    if missing:
        return f"You need **{', '.join(missing)}** in {channel.mention} to do that."
    return None


def ping_error(interaction: discord.Interaction, role: discord.Role | None) -> str | None:
    """Stops people pinging roles through the bot that they couldn't ping themselves."""
    if role is None or role.mentionable or interaction.user.guild_permissions.mention_everyone:
        return None
    return f"{role.name} isn't mentionable, and you don't have permission to mention it."


MAX_BULKASSIGN = 50  # roles created per /bulkassign run (each one is a rate-limited API call)


def normalize_name(name: str) -> str:
    """'Jäger' -> 'jager', 'Pulse ' -> 'pulse', so role names line up with emoji names."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9_]", "_", plain.lower()).strip("_")


def role_name_from_emoji(emoji_name: str) -> str:
    """'buck' -> 'Buck', 'r6_buck' -> 'R6 Buck'. Existing capitals are kept ('ACOG_sight' -> 'ACOG Sight')."""
    words = [w for w in emoji_name.split("_") if w]
    return " ".join(w[:1].upper() + w[1:] for w in words)[:100] or emoji_name[:100]


def role_blocker(guild: discord.Guild, actor: discord.Member) -> str | None:
    """Why we can't make emoji-icon roles right now (None = fine). Checked once up front so bulk runs don't fail 40 times."""
    if "ROLE_ICONS" not in guild.features:
        return "role icons need the server to reach Boost level 2"
    if not actor.guild_permissions.manage_roles:
        return "you need the Manage Roles permission to make roles"
    if not guild.me.guild_permissions.manage_roles:
        return "I'm missing the Manage Roles permission"
    return None


def result_embed(title: str, lines: list[str], footer: str, ok: bool) -> discord.Embed:
    shown = lines[:40]
    text = "\n".join(shown) + (f"\n...and {len(lines) - len(shown)} more" if len(lines) > len(shown) else "")
    embed = make_embed(title, text[:4000] or None, discord.Color.green() if ok else discord.Color.orange())
    embed.set_footer(text=footer)
    return embed


async def make_role_with_icon(guild: discord.Guild, actor: discord.Member, name: str, image: bytes) -> tuple[discord.Role | None, str]:
    """Makes a role called `name` using `image` as its icon. Returns (role, "") or (None, why-not).
    The role has NO permissions and is created in one call, so a failed icon never leaves a stray role behind."""
    if why := role_blocker(guild, actor):
        return None, why
    key = normalize_name(name)
    if not key:
        return None, "that name can't be used for a role"
    if any(normalize_name(r.name) == key for r in guild.roles):
        return None, f"a role called {name} already exists"
    if len(guild.roles) >= 250:
        return None, "the server is at the 250 role limit"
    try:
        role = await guild.create_role(name=name[:100], display_icon=image, permissions=discord.Permissions.none(),
                                       reason=f"Icon role for {name} by {actor}")
    except discord.HTTPException as e:
        return None, f"Discord refused: {e}"
    return role, ""


async def make_role_for_emoji(guild: discord.Guild, actor: discord.Member, emoji: discord.Emoji) -> tuple[discord.Role | None, str]:
    """Makes a role named after `emoji` with the emoji as its icon. Returns (role, "") or (None, why-not)."""
    if why := role_blocker(guild, actor):
        return None, why
    try:
        image = await emoji.read()
    except discord.HTTPException as e:
        return None, f"Discord refused: {e}"
    return await make_role_with_icon(guild, actor, role_name_from_emoji(emoji.name), image)


async def send_log(bot, guild: discord.Guild, embed: discord.Embed) -> None:
    """Posts to the channel set with /config log-channel (silently skips if unset)."""
    channel_id = await bot.db.get_config(guild.id, "log_channel")
    if not channel_id:
        return
    channel = guild.get_channel(int(channel_id))
    if channel:
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass


def fill(text: str, **values) -> str:
    """Replaces {placeholders} safely (unknown ones are left alone, no format() errors)."""
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def age_text(dt) -> str:
    """'2 years, 3 months' / '12 days' style age for a datetime."""
    from discord.utils import utcnow

    days = max((utcnow() - dt).days, 0)
    years, rest = divmod(days, 365)
    months, days = divmod(rest, 30)
    parts = []
    if years:
        parts.append(f"{years} year{'s' if years != 1 else ''}")
    if months:
        parts.append(f"{months} month{'s' if months != 1 else ''}")
    if not parts:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    return ", ".join(parts[:2])


class Confirm(discord.ui.View):
    """Reusable 'are you sure?' prompt. `action(interaction)` runs on confirm (reply with interaction.followup)."""

    def __init__(self, user_id: int, action, confirm_label: str = "Confirm", timeout: float = 60):
        super().__init__(timeout=timeout)
        self.user_id, self.action = user_id, action
        self.confirm_button.label = confirm_label

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("This isn't your prompt.", ephemeral=True)
        await interaction.response.edit_message(content="Working on it...", embed=None, view=None)
        await self.action(interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message("This isn't your prompt.", ephemeral=True)
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class EmojiLocked(Exception):
    """Discord has temporarily locked emoji creation (HTTP 429 with a long retry time)."""


async def create_emoji(guild: discord.Guild, timeout: float = 20, **kwargs) -> discord.Emoji:
    """guild.create_custom_emoji, but gives up with EmojiLocked instead of silently sleeping out a 429.
    discord.py waits out rate limits itself (up to ~30 min for emoji creation), which looks like a hung command."""
    try:
        return await asyncio.wait_for(guild.create_custom_emoji(**kwargs), timeout)
    except asyncio.TimeoutError:
        raise EmojiLocked() from None


LOCKED_NOTE = ("Discord has temporarily locked emoji creation for this server (rate limit, usually 15-30 minutes). "
               "Wait a while, then run the command again and it will carry on.")
EMOJI_PAUSE = 3  # seconds between emoji uploads; Discord's emoji limit is much tighter than most

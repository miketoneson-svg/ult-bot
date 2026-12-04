import asyncio
import os

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from r6source import (DEFAULT_PACKAGE, DISPLAY_OVERRIDES, SourceError, fetch_svg, have_renderer, latest_version,
                      list_operator_ids, recolor_svg, render_png, select_ops, valid_color, valid_package)
from utils import EMOJI_PAUSE, EmojiLocked, LOCKED_NOTE, create_emoji, make_role_with_icon, normalize_name, result_embed, role_blocker, role_name_from_emoji

MAX_PER_RUN = 40  # operators handled per run: each needs a download, a render and 1-2 rate-limited Discord calls


def display_name(op_id: str) -> str:
    """'buck' -> 'Buck', 'jager' -> 'Jäger'. An override is only used if it normalises to the same name as the id,
    so the role is still recognised as 'already exists' on re-runs and by /matchroleicons."""
    over = DISPLAY_OVERRIDES.get(op_id)
    if over and normalize_name(over) == normalize_name(op_id):
        return over
    return role_name_from_emoji(op_id)


class R6Ops(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="r6import", description="Import Rainbow Six Siege operator icons as server emojis and/or role icons")
    @app_commands.describe(
        what="What to create for each operator (default: an emoji and a role)",
        only="Optional: just these operators, e.g. 'buck, ash, jager'. Leave empty for all of them",
        color="Hex code to turn the icon one flat colour. Leave empty to keep the original colours",
        include_recruits="Also import the Recruit icons (off by default)",
    )
    @app_commands.choices(what=[
        app_commands.Choice(name="Emoji and role", value="both"),
        app_commands.Choice(name="Emojis only", value="emojis"),
        app_commands.Choice(name="Roles only", value="roles"),
    ])
    async def r6import(self, interaction: discord.Interaction, what: app_commands.Choice[str] | None = None,
                       only: app_commands.Range[str, 1, 300] | None = None, color: str | None = None, include_recruits: bool = False):
        guild, user = interaction.guild, interaction.user
        mode = what.value if what else "both"
        want_emoji, want_role = mode in ("both", "emojis"), mode in ("both", "roles")

        # Permission checks done by hand because what's needed depends on `what`
        if want_emoji and not (user.guild_permissions.manage_expressions and guild.me.guild_permissions.manage_expressions):
            return await interaction.response.send_message("You and I both need the **Manage Expressions** permission to add emojis.", ephemeral=True)
        blocker = role_blocker(guild, user) if want_role else None
        if blocker and not want_emoji:
            return await interaction.response.send_message(f"I can't make roles: {blocker}.", ephemeral=True)
        hex_color = valid_color(color) if color else None  # None = keep the icons' own colours
        if color and not hex_color:
            return await interaction.response.send_message("The colour must be a 6-digit hex code like `ffffff` or `ff0000`.", ephemeral=True)
        package = os.getenv("R6_ICON_PACKAGE") or DEFAULT_PACKAGE
        if not valid_package(package):
            return await interaction.response.send_message("`R6_ICON_PACKAGE` isn't a valid npm package name.", ephemeral=True)
        if not have_renderer():
            return await interaction.response.send_message(
                "I can't turn SVG icons into images yet: the `resvg-py` package isn't installed. Add it to requirements.txt and redeploy.", ephemeral=True)

        await interaction.response.defer()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                await self._import(interaction, session, package, hex_color, want_emoji, want_role, blocker, only, include_recruits)
        except (SourceError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            await interaction.edit_original_response(content=f"I couldn't get the operator list: {e or type(e).__name__}.")

    async def _import(self, interaction, session, package, hex_color, want_emoji, want_role, blocker, only, include_recruits):
        guild, user = interaction.guild, interaction.user
        version = await latest_version(session, package)
        ids = await list_operator_ids(session, package, version)
        chosen, unknown = select_ops(ids, only, include_recruits)
        notes = [f"Not found in the icon set: {', '.join(unknown)}"] if unknown else []
        if blocker:
            notes.append(f"Roles skipped: {blocker}.")

        emojis = {normalize_name(e.name): e for e in guild.emojis}
        roles = {normalize_name(r.name) for r in guild.roles}
        # Cap AFTER dropping what's already done, otherwise a re-run would keep re-checking the same first batch
        pending = [op for op in chosen if (want_emoji and op not in emojis) or (want_role and not blocker and op not in roles)]
        todo, left = pending[:MAX_PER_RUN], max(len(pending) - MAX_PER_RUN, 0)
        lines, made_emoji, made_role, skipped, failed, emoji_full = [], 0, 0, len(chosen) - len(pending), 0, False
        emoji_locked = False

        for op in todo:
            label, emoji = display_name(op), emojis.get(op)
            need_emoji = want_emoji and emoji is None and not emoji_full
            need_role = want_role and not blocker and op not in roles
            if not (need_emoji or need_role):
                skipped += 1
                continue
            bits = []
            try:
                svg = await fetch_svg(session, package, version, op)
                if hex_color:
                    svg = recolor_svg(svg, hex_color)
                png = await asyncio.to_thread(render_png, svg)
                if need_emoji:
                    try:
                        emoji = emojis[op] = await create_emoji(guild, name=op, image=png, reason=f"r6import by {user}")
                        made_emoji += 1
                    except EmojiLocked:
                        emoji_locked = emoji_full = True
                        bits.append("emoji creation locked by Discord")
                    except discord.HTTPException as e:
                        if e.code == 30008:  # static emoji slots full; the role icon doesn't need a slot
                            emoji_full = True
                            bits.append("no emoji slots left")
                        else:
                            bits.append("emoji failed")
                if need_role:
                    role, why = await make_role_with_icon(guild, user, label, png)
                    if role:
                        roles.add(op)
                        made_role += 1
                        bits.insert(0, role.mention)
                    else:
                        bits.append(f"no role: {why}")
                lines.append(f"✅ {emoji or '▫️'} **{label}**" + (" → " + ", ".join(bits) if bits else ""))
            except (SourceError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                failed += 1
                lines.append(f"❌ **{label}**: {e or type(e).__name__}")
            await asyncio.sleep(EMOJI_PAUSE if want_emoji else 1)  # Discord's emoji limit is tight

        if emoji_locked:
            notes.append(LOCKED_NOTE)
        elif emoji_full:
            notes.append("The server ran out of emoji slots, so later operators only got roles.")
        if left:
            notes.append(f"{left} operators left. Run it again and it carries on where it stopped.")
        if not lines:
            msg = "Nothing to do: everything you asked for already exists." if chosen else "No operators matched."
            return await interaction.edit_original_response(content="\n".join([msg, *notes]))
        footer = (f"{made_emoji} emojis • {made_role} roles • {skipped} already done • {failed} failed"
                  f" • icons: {package}@{version} (MIT)")
        await interaction.edit_original_response(
            embed=result_embed(f"R6 import: {made_emoji} emojis, {made_role} roles", lines + (["", *notes] if notes else []), footer, failed == 0))


async def setup(bot):
    await bot.add_cog(R6Ops(bot))

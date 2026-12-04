import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils import EmojiLocked, LOCKED_NOTE, create_emoji, format_duration, make_embed, parse_duration
from datetime import timedelta

MAX_DURATION = timedelta(days=30)
MIN_DURATION = timedelta(minutes=1)
MAX_BYTES = {"sticker": 512 * 1024, "emoji": 256 * 1024}  # Discord's limits


class TempStuff(commands.Cog):
    """Temporary stickers and emojis: added now, deleted automatically when the time is up."""

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        await self.bot.db.execute(
            """CREATE TABLE IF NOT EXISTS temp_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                expires_at REAL NOT NULL
            )"""
        )
        self.cleanup.start()

    async def cog_unload(self):
        self.cleanup.cancel()

    @app_commands.command(description="Add a sticker or emoji that deletes itself after a set time")
    @app_commands.describe(kind="Sticker or emoji", name="Name (2-30 letters, numbers, underscores)", image="PNG, GIF or APNG image",
                           duration="How long to keep it, e.g. 30m, 6h, 2d (max 30d)",
                           sticker_emoji="Emoji that goes with a sticker (default ⭐)")
    @app_commands.choices(kind=[app_commands.Choice(name="Sticker", value="sticker"), app_commands.Choice(name="Emoji", value="emoji")])
    @app_commands.checks.has_permissions(manage_expressions=True)
    @app_commands.checks.bot_has_permissions(manage_expressions=True)
    async def tempadd(self, interaction: discord.Interaction, kind: app_commands.Choice[str], name: app_commands.Range[str, 2, 30],
                      image: discord.Attachment, duration: str, sticker_emoji: str = "⭐"):
        td = parse_duration(duration)
        if not td or not (MIN_DURATION <= td <= MAX_DURATION):
            return await interaction.response.send_message("Duration must be between 1m and 30d, like `30m`, `6h` or `2d`.", ephemeral=True)
        k = kind.value
        clean = "".join(c if c.isalnum() or c == "_" else "_" for c in name)
        if image.size > MAX_BYTES[k]:
            return await interaction.response.send_message(f"That image is too big: a {k} must be under {MAX_BYTES[k] // 1024} KB.", ephemeral=True)
        if not (image.content_type or "").startswith("image/"):
            return await interaction.response.send_message("Attach an image file (PNG, GIF or APNG).", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        reason = f"tempadd by {interaction.user}"
        try:
            if k == "sticker":
                file = await image.to_file(filename=f"{clean}.png" if "gif" not in (image.content_type or "") else f"{clean}.gif")
                item = await guild.create_sticker(name=name, description="Temporary sticker", emoji=sticker_emoji.strip() or "⭐", file=file, reason=reason)
            else:
                item = await create_emoji(guild, name=clean, image=await image.read(), reason=reason)
        except EmojiLocked:
            return await interaction.followup.send(LOCKED_NOTE, ephemeral=True)
        except discord.HTTPException as e:
            return await interaction.followup.send(f"Discord refused it: {e.text or e}", ephemeral=True)
        expires = time.time() + td.total_seconds()
        await self.bot.db.execute("INSERT INTO temp_items(guild_id, kind, item_id, name, expires_at) VALUES(?,?,?,?,?)",
                                  (guild.id, k, item.id, item.name, expires))
        await interaction.followup.send(f"Added {k} **{item.name}**. It will be deleted <t:{int(expires)}:R>.", ephemeral=True)

    @app_commands.command(description="List temporary stickers and emojis and when they expire")
    @app_commands.checks.has_permissions(manage_expressions=True)
    async def templist(self, interaction: discord.Interaction):
        rows = await self.bot.db.fetchall("SELECT * FROM temp_items WHERE guild_id=? ORDER BY expires_at", (interaction.guild.id,))
        if not rows:
            return await interaction.response.send_message("No temporary stickers or emojis right now.", ephemeral=True)
        lines = [f"`{r['id']}` {r['kind']} **{r['name']}**: expires <t:{int(r['expires_at'])}:R>" for r in rows]
        await interaction.response.send_message(embed=make_embed("Temporary items", "\n".join(lines)[:4000], discord.Color.blurple()), ephemeral=True)

    @app_commands.command(description="Delete a temporary sticker or emoji now (use the number from /templist)")
    @app_commands.checks.has_permissions(manage_expressions=True)
    @app_commands.checks.bot_has_permissions(manage_expressions=True)
    async def tempremove(self, interaction: discord.Interaction, number: int):
        row = await self.bot.db.fetchone("SELECT * FROM temp_items WHERE id=? AND guild_id=?", (number, interaction.guild.id))
        if not row:
            return await interaction.response.send_message("No temporary item with that number. Check `/templist`.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        ok = await self._delete(interaction.guild, row, f"tempremove by {interaction.user}")
        await interaction.followup.send(f"Deleted **{row['name']}**." if ok else "I couldn't delete it. Check my permissions and try again.", ephemeral=True)

    async def _delete(self, guild: discord.Guild, row, reason: str) -> bool:
        """True when the item is gone (deleted now or already deleted by someone else)."""
        try:
            item = await (guild.fetch_sticker(row["item_id"]) if row["kind"] == "sticker" else guild.fetch_emoji(row["item_id"]))
            await item.delete(reason=reason)
        except discord.NotFound:
            pass
        except discord.HTTPException:
            return False
        await self.bot.db.execute("DELETE FROM temp_items WHERE id=?", (row["id"],))
        return True

    @tasks.loop(seconds=30)
    async def cleanup(self):
        for row in await self.bot.db.fetchall("SELECT * FROM temp_items WHERE expires_at<=?", (time.time(),)):
            guild = self.bot.get_guild(row["guild_id"])
            if guild is None:
                continue  # bot not ready or removed from the server; try again later
            await self._delete(guild, row, "Temporary item expired")

    @cleanup.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(TempStuff(bot))

import asyncio
import hashlib
import re

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from utils import (Confirm, EMOJI_PAUSE, EmojiLocked, LOCKED_NOTE, MAX_BULKASSIGN, create_emoji, is_dangerous, make_embed, make_role_for_emoji, normalize_name, result_embed,
                   role_blocker, role_name_from_emoji, role_problem)

PING_ROLES = ["Restock", "Tournaments", "Giveaways", "Events", "Announcements"]
NO_MENTIONS = discord.AllowedMentions.none()
EMOJI_RE = re.compile(r"<(a?):([A-Za-z0-9_]{2,32}):(\d+)>")
FIXCOLOR_RE = re.compile(r"^(?P<name>.*?)\s*\|\s*#?(?P<hex>[0-9a-fA-F]{6})\s*$")


class RoleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rolepanel:(?P<id>[0-9]+)"):
    """Persistent role-panel button. The role id is stored in the custom_id, so panels survive restarts."""

    def __init__(self, role_id: int, label: str = "Role"):
        super().__init__(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=f"rolepanel:{role_id}"))
        self.role_id = role_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["id"]), item.label or "Role")

    async def callback(self, interaction: discord.Interaction):
        guild, member = interaction.guild, interaction.user
        role = guild.get_role(self.role_id)
        if not role:
            return await interaction.response.send_message("That role no longer exists.", ephemeral=True)
        if is_dangerous(role) or role_problem(guild, None, role):
            return await interaction.response.send_message("I can't hand out that role right now.", ephemeral=True)
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="Role panel")
                text = f"Removed **{role.name}**."
            else:
                await member.add_roles(role, reason="Role panel")
                text = f"You now have **{role.name}**."
        except discord.HTTPException:
            text = "I couldn't change your roles. Ask an admin to check my permissions."
        await interaction.response.send_message(text, ephemeral=True)


class NamesModal(discord.ui.Modal):
    """Generic 'paste a list' popup used by the bulk tools."""

    def __init__(self, title: str, label: str, handler, placeholder: str = ""):
        super().__init__(title=title)
        self.handler = handler
        self.field = discord.ui.TextInput(label=label, style=discord.TextStyle.paragraph, max_length=4000, placeholder=placeholder[:100])
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction):
        await self.handler(interaction, str(self.field))


class RoleTools(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(RoleButton)

    # ---------- role panel / autorole / onlinerole ----------
    @app_commands.command(description="Post a role panel where members click buttons to get roles")
    @app_commands.describe(title="Panel title", role1="First role", description="Text under the title", channel="Where to post (default: here)")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def rolepanel(self, interaction: discord.Interaction, title: app_commands.Range[str, 1, 200], role1: discord.Role,
                        role2: discord.Role | None = None, role3: discord.Role | None = None, role4: discord.Role | None = None,
                        role5: discord.Role | None = None, role6: discord.Role | None = None, role7: discord.Role | None = None,
                        role8: discord.Role | None = None, role9: discord.Role | None = None, role10: discord.Role | None = None,
                        description: app_commands.Range[str, 1, 2000] | None = None, channel: discord.TextChannel | None = None):
        roles = list(dict.fromkeys(r for r in (role1, role2, role3, role4, role5, role6, role7, role8, role9, role10) if r))
        problems = []
        for r in roles:
            if is_dangerous(r):
                problems.append(f"**{r.name}**: it has moderation permissions")
            elif (p := role_problem(interaction.guild, interaction.user, r)):
                problems.append(f"**{r.name}**: {p}")
        if problems:
            return await interaction.response.send_message("I can't put these on a panel:\n" + "\n".join(problems), ephemeral=True)
        channel = channel or interaction.channel
        view = discord.ui.View(timeout=None)
        for r in roles:
            view.add_item(RoleButton(r.id, r.name[:80]))
        text = (description or "Click a button to add or remove a role.").replace("\\n", "\n")
        try:
            await channel.send(embed=make_embed(title, text, discord.Color.blurple()), view=view)
        except discord.HTTPException as e:
            return await interaction.response.send_message(f"I couldn't post there: {e}", ephemeral=True)
        await interaction.response.send_message(f"Role panel posted in {channel.mention}.", ephemeral=True)

    @app_commands.command(description="Post a ping-role panel (Restock, Tournaments, ...); creates missing roles")
    @app_commands.describe(channel="Where to post (default: here)", extra_roles="Extra names, comma separated (replaces nothing)")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def pingpanel(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None, extra_roles: str | None = None):
        guild = interaction.guild
        await interaction.response.defer(ephemeral=True)
        names = list(PING_ROLES) + [n.strip() for n in (extra_roles or "").split(",") if n.strip()]
        names = list(dict.fromkeys(n[:80] for n in names))[:25]
        roles = []
        for n in names:
            role = discord.utils.find(lambda r: r.name.lower() == n.lower(), guild.roles)
            if not role:
                try:
                    role = await guild.create_role(name=n, mentionable=True, permissions=discord.Permissions.none(), reason=f"pingpanel by {interaction.user}")
                    await asyncio.sleep(0.6)
                except discord.HTTPException:
                    continue
            if is_dangerous(role) or role_problem(guild, None, role):
                continue
            roles.append(role)
        if not roles:
            return await interaction.followup.send("I couldn't create or use any roles. Check my Manage Roles permission and role position.", ephemeral=True)
        view = discord.ui.View(timeout=None)
        for r in roles:
            view.add_item(RoleButton(r.id, r.name[:80]))
        channel = channel or interaction.channel
        embed = make_embed("What do you want to be pinged for?",
                           "Click a button to get that role and its pings. Click again to remove it.", discord.Color.blurple())
        try:
            await channel.send(embed=embed, view=view)
        except discord.HTTPException as e:
            return await interaction.followup.send(f"I couldn't post there: {e}", ephemeral=True)
        await interaction.followup.send(f"Ping panel posted in {channel.mention} with {len(roles)} roles.", ephemeral=True)

    @app_commands.command(description="Set a role to be given to new members automatically")
    @app_commands.describe(role="Leave empty to turn autorole off")
    @app_commands.checks.has_permissions(manage_roles=True)
    async def autorole(self, interaction: discord.Interaction, role: discord.Role | None = None):
        if role is None:
            await self.bot.db.del_config(interaction.guild.id, "auto_role")
            return await interaction.response.send_message("Autorole turned off.", ephemeral=True)
        problem = "it has moderation permissions" if is_dangerous(role) else role_problem(interaction.guild, interaction.user, role)
        if problem:
            return await interaction.response.send_message(f"I can't use that role: {problem}.", ephemeral=True)
        await self.bot.db.set_config(interaction.guild.id, "auto_role", role.id)
        await interaction.response.send_message(f"New members will get {role.mention}.", ephemeral=True, allowed_mentions=NO_MENTIONS)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        rid = await self.bot.db.get_config(member.guild.id, "auto_role")
        role = member.guild.get_role(int(rid)) if rid else None
        if role and not role_problem(member.guild, None, role) and not is_dangerous(role):
            try:
                await member.add_roles(role, reason="Autorole")
            except discord.HTTPException:
                pass

    @app_commands.command(description="Give (or remove) a role for everyone currently online")
    @app_commands.choices(action=[app_commands.Choice(name="give", value="give"), app_commands.Choice(name="remove", value="remove")])
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def onlinerole(self, interaction: discord.Interaction, role: discord.Role, action: app_commands.Choice[str] | None = None):
        problem = "it has moderation permissions" if is_dangerous(role) else role_problem(interaction.guild, interaction.user, role)
        if problem:
            return await interaction.response.send_message(f"I can't use that role: {problem}.", ephemeral=True)
        giving = action is None or action.value == "give"
        await interaction.response.defer()
        done = 0
        for m in interaction.guild.members:
            if m.bot or m.status == discord.Status.offline or (role in m.roles) == giving:
                continue  # skip bots, offline members, and anyone already in the right state
            try:
                await (m.add_roles(role, reason="onlinerole") if giving else m.remove_roles(role, reason="onlinerole"))
                done += 1
                await asyncio.sleep(0.4)
            except discord.HTTPException:
                continue
        await interaction.followup.send(f"{'Gave' if giving else 'Removed'} {role.mention} {'to' if giving else 'from'} **{done}** online members.", allowed_mentions=NO_MENTIONS)

    # ---------- bulk roles ----------
    @app_commands.command(description="Delete many roles at once by pasting their names")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def bulkroleremove(self, interaction: discord.Interaction):
        await interaction.response.send_modal(NamesModal("Delete roles", "Role names (one per line)", self._bulk_remove_prepare))

    async def _bulk_remove_prepare(self, interaction: discord.Interaction, text: str):
        names = [n.strip() for n in (text.splitlines() if "\n" in text else text.split(",")) if n.strip()]
        by_name = {}
        for r in interaction.guild.roles:
            by_name.setdefault(r.name.lower(), r)
        found, missing, blocked = [], [], []
        for n in dict.fromkeys(names):
            role = by_name.get(n.lower())
            if not role:
                missing.append(n)
            elif role_problem(interaction.guild, interaction.user, role):
                blocked.append(role.name)
            else:
                found.append(role)
        found = found[:100]
        if not found:
            detail = (f"\nNot found: {', '.join(missing)[:500]}" if missing else "") + (f"\nCan't delete: {', '.join(blocked)[:500]}" if blocked else "")
            return await interaction.response.send_message("No deletable roles matched." + detail, ephemeral=True)

        async def action(i: discord.Interaction):
            deleted = 0
            for role in found:
                try:
                    await role.delete(reason=f"bulkroleremove by {interaction.user}")
                    deleted += 1
                    await asyncio.sleep(0.6)
                except discord.HTTPException:
                    continue
            await i.followup.send(f"Deleted **{deleted}** of {len(found)} roles.", ephemeral=True)

        lines = [f"Will delete **{len(found)}** roles:", ", ".join(r.name for r in found)[:1500]]
        if missing:
            lines.append(f"Not found: {', '.join(missing)[:400]}")
        if blocked:
            lines.append(f"Skipped (can't delete): {', '.join(blocked)[:400]}")
        await interaction.response.send_message(
            embed=make_embed("Delete these roles?", "\n".join(lines), discord.Color.red()),
            view=Confirm(interaction.user.id, action, f"Delete {len(found)} roles"), ephemeral=True,
        )

    @app_commands.command(description="Create many roles at once (one per line)")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def createroles(self, interaction: discord.Interaction):
        await interaction.response.send_modal(
            NamesModal("Create roles", "One role per line", self._create_roles, "Name  or  Name | #ff0000  to set a color")
        )

    async def _create_roles(self, interaction: discord.Interaction, text: str):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        lines = [l.strip() for l in text.splitlines() if l.strip()][:50]
        room = max(250 - len(guild.roles), 0)
        created, failed = [], 0
        for line in lines[:room]:
            name, color = line, discord.Colour.default()
            if "|" in line:
                left, right = line.rsplit("|", 1)
                if re.fullmatch(r"\s*#?[0-9a-fA-F]{6}\s*", right):
                    name, color = left.strip(), discord.Colour(int(right.strip().lstrip("#"), 16))
            try:
                role = await guild.create_role(name=name[:100] or "new role", colour=color, reason=f"createroles by {interaction.user}")
                created.append(role.name)
                await asyncio.sleep(0.6)
            except discord.HTTPException:
                failed += 1
        extra = f" {len(lines) - room} skipped (role limit)." if len(lines) > room else ""
        await interaction.followup.send(f"Created **{len(created)}** roles." + (f" {failed} failed." if failed else "") + extra, ephemeral=True)

    @app_commands.command(description="Fix roles with '| #hex' stuck in their name: rename and apply the colours")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def fixrolecolors(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        fixed = skipped = 0
        for role in list(interaction.guild.roles):
            m = FIXCOLOR_RE.match(role.name)
            if not m:
                continue
            if role_problem(interaction.guild, interaction.user, role) or not m["name"].strip():
                skipped += 1
                continue
            try:
                await role.edit(name=m["name"].strip()[:100], colour=discord.Colour(int(m["hex"], 16)), reason=f"fixrolecolors by {interaction.user}")
                fixed += 1
                await asyncio.sleep(0.6)
            except discord.HTTPException:
                skipped += 1
        await interaction.followup.send(f"Fixed **{fixed}** roles." + (f" Skipped {skipped} (too high or failed)." if skipped else ""), ephemeral=True)

    # ---------- role icons ----------
    @staticmethod
    def _icons_ok(guild: discord.Guild) -> bool:
        return "ROLE_ICONS" in guild.features

    @app_commands.command(description="Give each role the server emoji that has the same name")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def matchroleicons(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not self._icons_ok(guild):
            return await interaction.response.send_message("Role icons need the server to reach **Boost level 2**.", ephemeral=True)
        await interaction.response.defer()
        emojis = {normalize_name(e.name): e for e in guild.emojis}
        lines, done, failed, skipped = [], 0, 0, 0
        for role in reversed(guild.roles):  # highest role first
            emoji = emojis.get(normalize_name(role.name))
            if not emoji or role.is_default():
                continue
            if role_problem(guild, interaction.user, role) or role.display_icon is not None:
                skipped += 1
                continue
            try:
                await role.edit(display_icon=await emoji.read(), reason=f"matchroleicons by {interaction.user}")
                done += 1
                lines.append(f"✅ {emoji} → {role.mention}")
                await asyncio.sleep(1)
            except discord.HTTPException:
                failed += 1
                lines.append(f"❌ {emoji} → {role.mention}")
        footer = f"{done} set • {failed} failed" + (f" • {skipped} skipped" if skipped else "")
        if not lines:
            footer = "Nothing to do" + (f" • {skipped} skipped (already have an icon or too high)" if skipped else "")
        await interaction.edit_original_response(embed=result_embed(f"Role icons: {done} set", lines, footer, failed == 0))

    @app_commands.command(description="Set a role's icon to an emoji")
    @app_commands.describe(emoji="A normal or custom emoji, or 'none' to remove the icon")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def roleicon(self, interaction: discord.Interaction, role: discord.Role, emoji: str):
        if not self._icons_ok(interaction.guild):
            return await interaction.response.send_message("Role icons need the server to reach **Boost level 2**.", ephemeral=True)
        if (problem := role_problem(interaction.guild, interaction.user, role)):
            return await interaction.response.send_message(f"I can't edit that role: {problem}.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        emoji = emoji.strip()
        try:
            if emoji.lower() == "none":
                await role.edit(display_icon=None)
                return await interaction.followup.send(f"Removed the icon from **{role.name}**.", ephemeral=True)
            pe = discord.PartialEmoji.from_str(emoji)
            if pe.id:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"https://cdn.discordapp.com/emojis/{pe.id}.{'gif' if pe.animated else 'png'}") as r:
                        if r.status != 200:
                            return await interaction.followup.send("I couldn't download that emoji.", ephemeral=True)
                        icon = await r.read()
                await role.edit(display_icon=icon)
            else:
                await role.edit(display_icon=emoji)
        except (discord.HTTPException, TypeError, ValueError) as e:
            return await interaction.followup.send(f"Discord rejected that icon: {e}", ephemeral=True)
        await interaction.followup.send(f"Updated the icon for **{role.name}**.", ephemeral=True)

    # ---------- emojis ----------
    @app_commands.command(name="bulkcopy", description="Copy many custom emojis from other servers into this one")
    @app_commands.checks.has_permissions(manage_expressions=True)
    @app_commands.checks.bot_has_permissions(manage_expressions=True)
    @app_commands.describe(make_role="Also make a role for each copied emoji, named after it, with the emoji as its icon")
    async def bulksteal(self, interaction: discord.Interaction, make_role: bool = False):
        handler = lambda i, text: self._bulk_steal(i, text, make_role)
        await interaction.response.send_modal(NamesModal("Bulk copy emojis", "Paste the emojis", handler, "Paste up to 40 custom emojis"))

    async def _bulk_steal(self, interaction: discord.Interaction, text: str, make_role: bool = False):
        await interaction.response.defer()
        found = {m.group(3): (m.group(2), bool(m.group(1))) for m in EMOJI_RE.finditer(text)}
        if not found:
            return await interaction.edit_original_response(content="I couldn't find any custom emojis in that. Paste them as you'd send them in chat.")
        items = list(found.items())[:40]
        added, failed = [], []
        blocker = role_blocker(interaction.guild, interaction.user) if make_role else None  # checked once, not per emoji
        roles: dict[int, str] = {}   # emoji id -> role mention, or why no role was made
        locked = False
        full: set[bool] = set()  # which pools (static=False / animated=True) have run out of slots
        async with aiohttp.ClientSession() as session:
            for eid, (name, animated) in items:
                if animated in full:
                    failed.append(name)
                    continue
                try:
                    async with session.get(f"https://cdn.discordapp.com/emojis/{eid}.{'gif' if animated else 'png'}") as r:
                        if r.status != 200:
                            failed.append(name)
                            continue
                        data = await r.read()
                    new = await create_emoji(interaction.guild, name=name, image=data, reason=f"bulkcopy by {interaction.user}")
                    added.append(new)
                    if make_role and not blocker:
                        role, why = await make_role_for_emoji(interaction.guild, interaction.user, new)
                        roles[new.id] = role.mention if role else f"no role: {why}"
                except EmojiLocked:
                    locked = True
                    break
                except discord.HTTPException as e:
                    failed.append(name)
                    if e.code == 30008:  # no slots left for this kind; the other kind may still have room
                        full.add(animated)
                await asyncio.sleep(EMOJI_PAUSE)
        lines = [f"✅ {e} `{e.name}`" + (f" → {roles[e.id]}" if e.id in roles else "") for e in sorted(added, key=lambda e: e.name.lower())]
        lines += [f"❌ `{n}`" for n in failed]
        made = sum(1 for v in roles.values() if not v.startswith("no role"))
        footer = f"{len(added)} added • {len(failed)} failed" + (f" • {made} roles made" if make_role and not blocker else "")
        if blocker:
            lines += ["", f"Emojis were copied, but no roles were made: {blocker}."]
        if locked:
            lines += ["", LOCKED_NOTE + f" {len(items) - len(added) - len(failed)} emojis weren't tried yet."]
        await interaction.edit_original_response(
            embed=result_embed(f"Bulk copy finished: {len(added)} added", lines, footer, not failed)
        )

    @app_commands.command(description="Make a role for each emoji (named after it) and use the emoji as the role's icon")
    @app_commands.describe(emojis="Optional: paste specific emojis from THIS server. Leave empty to do every emoji that has no role yet")
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    async def bulkassign(self, interaction: discord.Interaction, emojis: str | None = None):
        guild = interaction.guild
        if not self._icons_ok(guild):
            return await interaction.response.send_message(
                "Role icons need the server to reach **Boost level 2**, so I can't give roles an emoji icon yet.", ephemeral=True)
        await interaction.response.defer()

        pool = sorted((e for e in guild.emojis if e.available), key=lambda e: e.name.lower())
        notes = []
        if emojis:
            wanted = list(dict.fromkeys(int(m.group(3)) for m in EMOJI_RE.finditer(emojis)))
            if not wanted:
                return await interaction.edit_original_response(
                    content="I couldn't find any custom emojis in that. Paste them as you'd send them in chat, or leave it empty to do every emoji.")
            here = {e.id: e for e in pool}
            pool = [here[i] for i in wanted if i in here]
            if len(pool) < len(wanted):
                notes.append(f"{len(wanted) - len(pool)} pasted emoji aren't in this server yet (use /copy or /bulkcopy first)")

        # An emoji is skipped if a role with the same (normalised) name already exists, so re-running is safe
        taken = {normalize_name(r.name) for r in guild.roles}
        todo, skipped = [], 0
        for e in pool:
            key = normalize_name(e.name)
            if not key or key in taken:
                skipped += 1
                continue
            taken.add(key)
            todo.append(e)

        room = max(250 - len(guild.roles), 0)
        batch = todo[:min(room, MAX_BULKASSIGN)]
        left = len(todo) - len(batch)
        if not batch:
            why = "the server is at the 250 role limit" if todo else "every emoji already has a role with its name"
            return await interaction.edit_original_response(content=f"Nothing to do: {why}." + ("".join(f"\n{n}" for n in notes)))

        lines, made, failed = [], 0, 0
        for e in batch:
            name = role_name_from_emoji(e.name)
            try:
                role = await guild.create_role(
                    name=name, display_icon=await e.read(), permissions=discord.Permissions.none(),
                    reason=f"bulkassign by {interaction.user}",
                )  # created in one call, with no permissions, so a failed icon never leaves a stray role behind
                made += 1
                lines.append(f"✅ {e} → {role.mention}")
                await asyncio.sleep(1)
            except discord.HTTPException:
                failed += 1
                lines.append(f"❌ {e} `{name}`")

        footer = f"{made} created • {failed} failed" + (f" • {skipped} skipped (role already exists)" if skipped else "")
        if left:
            footer += f" • {left} left, run it again"
        if notes:
            lines.extend(["", *notes])
        await interaction.edit_original_response(embed=result_embed(f"Bulk assign: {made} roles created", lines, footer, failed == 0))

    @app_commands.command(description="Find and delete duplicate emojis in this server")
    @app_commands.checks.has_permissions(manage_expressions=True)
    @app_commands.checks.bot_has_permissions(manage_expressions=True)
    async def dedupeemojis(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        emojis = list(interaction.guild.emojis)
        if not emojis:
            return await interaction.followup.send("This server has no custom emojis.", ephemeral=True)

        async def digest(e: discord.Emoji):
            try:
                return e, hashlib.sha256(await e.read()).hexdigest()
            except discord.HTTPException:
                return e, None

        groups: dict[str, list[discord.Emoji]] = {}
        for i in range(0, len(emojis), 10):
            for e, h in await asyncio.gather(*(digest(e) for e in emojis[i:i + 10])):
                if h:
                    groups.setdefault(h, []).append(e)
        to_delete, lines = [], []
        for group in groups.values():
            if len(group) > 1:
                group.sort(key=lambda e: e.created_at)
                to_delete.extend(group[1:])
                lines.append(f"Keep {group[0]} · delete " + " ".join(f"`:{e.name}:`" for e in group[1:]))
        if not to_delete:
            return await interaction.followup.send("No duplicate emojis found.", ephemeral=True)

        async def action(i: discord.Interaction):
            deleted = 0
            for e in to_delete:
                try:
                    await e.delete(reason=f"dedupeemojis by {interaction.user}")
                    deleted += 1
                    await asyncio.sleep(0.5)
                except discord.HTTPException:
                    continue
            await i.followup.send(f"Deleted **{deleted}** duplicate emojis.", ephemeral=True)

        await interaction.followup.send(
            embed=make_embed(f"{len(to_delete)} duplicate emojis found", "\n".join(lines)[:4000], discord.Color.orange()),
            view=Confirm(interaction.user.id, action, f"Delete {len(to_delete)} duplicates", timeout=120), ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(RoleTools(bot))

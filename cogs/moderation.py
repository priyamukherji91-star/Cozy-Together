# -*- coding: utf-8 -*-
"""
Mittens the Menace — Moderation Cog (Slash version)

Slash Commands:
  /purge amount:int [channel]                – delete recent messages (Mama Cat & Ghoul only)
  /timeout user:member duration:str reason   – timeout a member with Mittens flair
  /untimeout user:member                     – remove timeout early
  /warn user:member reason                   – write a warning down and DM it to them
  /history user:member                       – their warnings and timeouts, privately
  /warning_remove user:member number         – take a warning back

Role policy:
  - Only roles "Mama Cat" and "Ghoul" may use these commands. Matched by ID, not
    name: anyone who can create a role could otherwise name one "Ghoul".
  - Holding "Cozy Gremlins" as well makes no difference: every member has it,
    staff included. On its own it unlocks nothing.
  - /timeout only reaches members ranked below you, never the server owner.
  - /purge needs Manage Messages in the target channel from you, not just the bot.

Notes:
  - Timeout duration supports suffixes: s (seconds), m (minutes), h (hours), d (days).
    No suffix → minutes (e.g., "10" == "10m"). Discord caps it at 28 days.
  - Timeout announcement is public and kept. Slash confirmation is ephemeral.
"""

import logging
import re
from datetime import timedelta

import discord
from discord.ext import commands

from common import ids, lines, mod_history, permissions
from discord import app_commands

# ──────────────────────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────────────────────
FRESH_MEAT_ROLE_ID    = ids.FRESH_MEAT_ROLE_ID
COZY_GREMLINS_ROLE_ID = ids.COZY_GREMLINS_ROLE_ID
BLOCKED_ROLE_IDS      = {FRESH_MEAT_ROLE_ID, COZY_GREMLINS_ROLE_ID}

LOG = logging.getLogger("cozy.moderation")

MAX_TIMEOUT = timedelta(days=28)  # Discord's own ceiling

TIMEOUT_LINES: tuple[str, ...] = lines.register(
    "moderation.timeout",
    "Timeout announcements",
    [
        "Mittens has placed {user} in the corner for {duration}. Think about your life choices.",
        "{user} has been benched for {duration}. The claws were faster.",
        "Shhh… {user} is in cool-down mode for {duration} 💤",
        "{user} triggered the paw of justice. {duration} in the box.",
        "{user} poked the wrong cat. {duration} of silence awarded 🐾",
        "{user} was too loud. Mittens muted them for {duration} ⏰",
        "{user} has been bonked by Mittens’ paw. {duration} penalty applied.",
        "{user} tried to meow over Mittens. {duration} time-out imposed 😾",
        "Mittens has spoken. {user} will serve {duration} in timeout purgatory.",
    ],
    where="the public line when somebody is timed out",
)

# ──────────────────────────────────────────────────────────────
# HELPERS
# ──────────────────────────────────────────────────────────────
def _role_ids(member: discord.Member) -> set[int]:
    return {r.id for r in member.roles}

def has_mittens_power(member: discord.Member) -> bool:
    return permissions.has_staff_role(member)

def is_blocked(member: discord.Member) -> bool:
    """A plain member. Staff hold the member role too, so theirs doesn't count."""
    return bool(_role_ids(member) & BLOCKED_ROLE_IDS) and not has_mittens_power(member)

def outranks(actor: discord.Member, target: discord.Member) -> bool:
    """Whether `actor` may act on `target` — Discord's own rule for mods.

    The bot only checks its own rank before a timeout, so without this a Ghoul
    could reach anyone the bot sits above. The owner outranks everyone and is
    reached by nobody.
    """
    if target.id == target.guild.owner_id:
        return False
    if actor.id == actor.guild.owner_id:
        return True
    return actor.top_role > target.top_role

_DURATION_RE = re.compile(r"^(\d+)([smhd]?)$", re.I)

def parse_duration(raw: str) -> timedelta:
    m = _DURATION_RE.match(raw.strip())
    if not m:
        raise ValueError("Invalid duration format.")
    num, unit = m.groups()
    num = int(num)
    unit = unit.lower()
    if unit == "s":
        return timedelta(seconds=num)
    if unit == "h":
        return timedelta(hours=num)
    if unit == "d":
        return timedelta(days=num)
    # default or explicit 'm'
    return timedelta(minutes=num)

def format_duration(td: timedelta) -> str:
    total = int(td.total_seconds())
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    if total < 86400:
        return f"{total // 3600}h"
    return f"{total // 86400}d"

def audit_reason(actor: discord.Member, reason: str | None = None) -> str:
    """What Discord's own audit log shows. It names the bot, so this names the mod."""
    who = f"by {actor} ({actor.id})"
    return f"{who}: {reason}"[:512] if reason else who

async def give_warning(member: discord.Member, by: int, reason: str) -> tuple[int, int, bool] | None:
    """Write it down and DM it to them: its number, how many they have now, and
    whether it reached them. None if it couldn't be saved, and then it isn't given."""
    number = mod_history.record(member.guild.id, member.id, "warning", by, reason)
    if number is None:
        return None
    total = sum(1 for row in mod_history.entries(member.guild.id, member.id) if row["kind"] == "warning")
    try:
        await member.send(f"⚠️ You've been warned in **{member.guild.name}**: {reason}")
        return number, total, True
    except discord.HTTPException:
        return number, total, False

async def _deny(inter: discord.Interaction, text: str):
    try:
        await inter.response.send_message(text, ephemeral=True)
    except discord.InteractionResponded:
        await inter.followup.send(text, ephemeral=True)

# ──────────────────────────────────────────────────────────────
# COG
# ──────────────────────────────────────────────────────────────
class MittensModeration(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # Global gate for slash commands in this cog
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return False
        member: discord.Member = interaction.user

        if is_blocked(member):
            await _deny(interaction, "Mittens doesn’t take orders from you. 🐾")
            return False

        if not has_mittens_power(member):
            await _deny(interaction, f"You lack the whiskers for that, {member.display_name}. 🐱‍👓")
            return False

        return True

    async def _log(self, interaction: discord.Interaction, title: str, fields: list) -> None:
        """Put it in the mod log with the person who asked for it."""
        cog = self.bot.get_cog("ModLogs")
        if cog is None:
            return
        mod = interaction.user
        await cog._send_log(  # type: ignore[attr-defined]
            interaction.guild, title, color=discord.Color.dark_orange(),
            fields=[*fields, ("By", f"{mod.mention} (`{mod.id}`)", True)],
        )

    # ────────────── /purge ───────────────
    @app_commands.command(name="purge", description="Delete recent messages in a channel (max 200).")
    @app_commands.describe(
        amount="How many recent messages to delete (1–200).",
        channel="Which channel to clear. Defaults to the one you're in.",
    )
    async def purge(
        self,
        interaction: discord.Interaction,
        amount: app_commands.Range[int, 1, 200],
        channel: discord.TextChannel | None = None,
    ):
        # `channel` is here for the staff panel: a button runs in whatever
        # channel the panel is sitting in, so without it every purge from the
        # panel would clear the panel's own channel. Typed without it, this
        # still means "here", which is what it always meant.
        channel = channel or interaction.channel
        if not isinstance(channel, discord.TextChannel):
            return await _deny(interaction, "This can only be used in a text channel.")

        perms = channel.permissions_for(interaction.guild.me)  # type: ignore
        if not (perms.manage_messages and perms.read_message_history):
            return await _deny(interaction, "I need **Manage Messages** and **Read Message History** here.")

        # The channel option lets a purge land anywhere the bot can see, so the
        # person asking has to be able to clear it themselves — otherwise a mod
        # could wipe a staff-only channel they can't even open.
        mine = channel.permissions_for(interaction.user)  # type: ignore[arg-type]
        if not (mine.view_channel and mine.manage_messages and mine.read_message_history):
            return await _deny(interaction, f"You can't clear {channel.mention} yourself, so Mittens won't either.")

        await interaction.response.defer(ephemeral=True, thinking=False)
        try:
            deleted = await channel.purge(limit=amount, bulk=True, reason=audit_reason(interaction.user))
        except discord.Forbidden:
            return await interaction.followup.send("I lack permission to delete messages here.", ephemeral=True)
        except Exception:
            return await interaction.followup.send("Purge failed due to an error.", ephemeral=True)

        await self._log(interaction, "🧽 Purge", [
            ("Channel", channel.mention, True), ("Messages", str(len(deleted)), True),
        ])

        # Public lightweight confirmation that self-destructs
        try:
            public = await channel.send(f"Deleted {len(deleted)} messages 🧹")
            await public.delete(delay=7)
        except Exception:
            pass

        await interaction.followup.send(f"Done. Removed {len(deleted)}.", ephemeral=True)

    # ────────────── /timeout ───────────────
    @app_commands.command(name="timeout", description="Timeout a member. Example: 60s, 10m, 2h, 1d (default minutes).")
    @app_commands.describe(
        user="Member to timeout",
        duration="Duration like 60s, 10m, 2h, 1d (no suffix = minutes).",
        reason="Optional reason"
    )
    async def timeout(self, interaction: discord.Interaction, user: discord.Member, duration: str, reason: str | None = None):
        try:
            td = parse_duration(duration)
        except (ValueError, OverflowError):
            return await _deny(interaction, "Invalid duration. Use formats like 60s, 10m, 2h, 1d; no suffix = minutes.")
        if td <= timedelta(0):
            return await _deny(interaction, "A timeout has to last at least a second.")
        if td > MAX_TIMEOUT:
            return await _deny(interaction, "Discord caps timeouts at 28 days.")

        if not outranks(interaction.user, user):  # type: ignore[arg-type]
            return await _deny(interaction, f"{user.display_name} isn't below you. Mittens won't swat upwards.")

        # Apply timeout (positional-only arg in discord.py 2.6.x)
        until_dt = discord.utils.utcnow() + td
        try:
            await user.timeout(until_dt, reason=audit_reason(interaction.user, reason))
        except discord.Forbidden:
            return await _deny(interaction, "I lack the whiskers to timeout that one.")
        except Exception:
            return await _deny(interaction, "Could not timeout that member (role hierarchy or permissions).")

        # Public roast (kept)
        line = lines.render("moderation.timeout", user=user.mention, duration=format_duration(td))
        try:
            await interaction.channel.send(line)  # type: ignore
        except Exception:
            pass

        # Ephemeral OK
        await _deny(interaction, f"Timed out {user.display_name} for {format_duration(td)}.")
        mod_history.record(
            user.guild.id, user.id, "timeout", interaction.user.id, reason or "", format_duration(td)
        )
        await self._log(interaction, "⏳ Timeout", [
            ("Member", f"{user.mention} (`{user.id}`)", True),
            ("Length", format_duration(td), True),
            ("Reason", reason or "none given", False),
        ])

    # ────────────── /untimeout ───────────────
    @app_commands.command(name="untimeout", description="Remove timeout early from a member.")
    @app_commands.describe(user="Member to untimeout")
    async def untimeout(self, interaction: discord.Interaction, user: discord.Member):
        if not outranks(interaction.user, user):  # type: ignore[arg-type]
            return await _deny(interaction, f"{user.display_name} isn't below you. Ask someone who outranks them.")
        try:
            await user.timeout(None, reason=audit_reason(interaction.user))  # positional-only
        except discord.Forbidden:
            return await _deny(interaction, "I lack the whiskers to untimeout that one.")
        except Exception:
            return await _deny(interaction, "Could not untimeout that member (role hierarchy or permissions).")

        # Short public note (auto-cleans)
        try:
            msg = await interaction.channel.send(f"Mittens released {user.mention} from the box 🐾")  # type: ignore
            await msg.delete(delay=7)
        except Exception:
            pass

        await _deny(interaction, f"Removed timeout from {user.display_name}.")
        mod_history.record(user.guild.id, user.id, "timeout lifted", interaction.user.id)
        await self._log(interaction, "🕊️ Timeout lifted", [
            ("Member", f"{user.mention} (`{user.id}`)", True),
        ])

    # ────────────── warnings and history ───────────────
    @app_commands.command(name="warn", description="Write down a warning for a member and DM it to them.")
    @app_commands.describe(user="Who it's for", reason="What for. They will see this.")
    async def warn(
        self, interaction: discord.Interaction, user: discord.Member,
        reason: app_commands.Range[str, 1, 400],
    ):
        if user.bot:
            return await _deny(interaction, "Bots don't read warnings.")
        if not outranks(interaction.user, user):  # type: ignore[arg-type]
            return await _deny(interaction, f"{user.display_name} isn't below you. Mittens won't swat upwards.")

        await interaction.response.defer(ephemeral=True, thinking=True)
        given = await give_warning(user, interaction.user.id, reason)
        if given is None:
            return await interaction.followup.send(
                "I couldn't save that, so no warning was given. Try again in a moment.", ephemeral=True
            )
        number, total, reached = given
        told = "They've been told by DM." if reached else "Their DMs are closed, so **they don't know yet**."
        await interaction.followup.send(
            f"Warning #{number} saved for {user.display_name}. That makes {total}. {told}",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._log(interaction, "⚠️ Warning", [
            ("Member", f"{user.mention} (`{user.id}`)", True),
            ("Number", f"#{number}", True),
            ("Reason", reason, False),
        ])

    @app_commands.command(name="history", description="See a member's warnings and timeouts. Only you see it.")
    @app_commands.describe(user="Whose history to look at")
    async def history(self, interaction: discord.Interaction, user: discord.User):
        rows = mod_history.entries(interaction.guild.id, user.id)  # type: ignore[union-attr]
        if not rows:
            return await _deny(interaction, f"Nothing on record for {user.display_name}.")
        out = []
        for row in reversed(rows[-15:]):
            text = f"**#{row['id']} · {row['kind']}**"
            if row.get("detail"):
                text += f" ({row['detail']})"
            text += f" · <t:{row['at']}:d> by <@{row['by']}>"
            if row.get("reason"):
                reason = row["reason"]
                text += f"\n{reason if len(reason) <= 180 else reason[:179] + '…'}"
            out.append(text)
        warnings = sum(1 for row in rows if row["kind"] == "warning")
        embed = discord.Embed(
            title=f"📜 {user.display_name}", description="\n\n".join(out)[:4096],
            color=discord.Color.dark_orange(),
        )
        embed.set_footer(
            text=f"{warnings} warning{'' if warnings == 1 else 's'} · {len(rows)} on record"
            + (" · newest 15 shown" if len(rows) > 15 else "")
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="warning_remove", description="Take back a warning.")
    @app_commands.describe(user="Whose warning", number="The # shown in /history")
    async def warning_remove(self, interaction: discord.Interaction, user: discord.Member, number: int):
        if not outranks(interaction.user, user):  # type: ignore[arg-type]
            return await _deny(interaction, f"{user.display_name} isn't below you.")
        try:
            row = mod_history.remove_warning(user.guild.id, user.id, number)
        except OSError:
            return await _deny(interaction, "I couldn't save that, so nothing changed.")
        if row is None:
            return await _deny(interaction, f"{user.display_name} has no warning #{number}.")
        await _deny(interaction, f"Warning #{number} removed from {user.display_name}.")
        await self._log(interaction, "↩️ Warning removed", [
            ("Member", f"{user.mention} (`{user.id}`)", True),
            ("Number", f"#{number}", True),
            ("It said", row.get("reason") or "nothing", False),
        ])

# ──────────────────────────────────────────────────────────────
async def setup(bot: commands.Bot):
    await bot.add_cog(MittensModeration(bot))
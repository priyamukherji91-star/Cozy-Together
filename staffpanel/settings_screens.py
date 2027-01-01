"""The staff panel's Settings and Health screens.
"""
from __future__ import annotations

import logging
import math
import shutil
from pathlib import Path
from typing import Any, Optional

import discord
from discord.ext import tasks

from common import ids, permissions, settings, storage
from common.alerts import collector
from staffpanel.core import COLOUR, COLOUR_DANGER, DENY, Section, Session, _fail
from staffpanel.screens import BackButton, Screen

log = logging.getLogger("cozy.admin_panel")

NOT_SAVED = "I couldn't save that, so nothing changed. Try again in a moment."

# A role with any of these is a staff role, and must not be one click away.
POWERS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages",
    "manage_webhooks", "manage_threads", "manage_nicknames", "manage_events", "manage_expressions",
    "kick_members", "ban_members", "moderate_members", "mention_everyone", "view_audit_log",
    "mute_members", "deafen_members", "move_members",
)


class AdminScreen(Screen):
    """Changing how Mittens is set up needs Manage Server, on every press."""

    def __init__(self, session: Session, origin: Optional[Section] = None) -> None:
        super().__init__(session)
        self.origin = origin

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False
        if not permissions.is_admin(interaction.user):
            await _fail(interaction, DENY)
            return False
        return True

    async def go(self, interaction: discord.Interaction, view: Screen) -> None:
        await interaction.response.edit_message(embed=view.embed(), view=view)


class ToScreen(discord.ui.Button):
    """A button that opens another screen, built when it's pressed."""

    def __init__(self, label: str, emoji: str, make: Any, row: int,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> None:
        super().__init__(label=label, emoji=emoji, style=style, row=row)
        self.make = make

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.make()
        await interaction.response.edit_message(embed=view.embed(), view=view)


# ── channels ──────────────────────────────────────────────────────────────────

class ChannelsScreen(AdminScreen):
    def __init__(self, session: Session, origin: Optional[Section] = None) -> None:
        super().__init__(session, origin)
        self.pick = discord.ui.Select(
            placeholder="Which one do you want to change?", row=0,
            options=[
                discord.SelectOption(label=c.label, value=c.key, description=c.about[:100])
                for c in settings.CHANNELS
            ],
        )
        self.pick.callback = self._chosen
        self.add_item(self.pick)
        self.add_item(BackButton(session, 1, origin))

    async def _chosen(self, interaction: discord.Interaction) -> None:
        await self.go(interaction, ChannelScreen(self.session, self.pick.values[0], self.origin))

    def embed(self) -> discord.Embed:
        rows = []
        for c in settings.CHANNELS:
            cid = settings.channel_id(c.key)
            rows.append(f"**{c.label}** → {f'<#{cid}>' if cid else '*not set*'}\n{c.about}")
        return discord.Embed(
            title="📍 Where Mittens posts", description="\n".join(rows)[:4000], colour=COLOUR
        )


class ChannelScreen(AdminScreen):
    def __init__(self, session: Session, key: str, origin: Optional[Section] = None) -> None:
        super().__init__(session, origin)
        self.setting = next(c for c in settings.CHANNELS if c.key == key)
        self.pick = discord.ui.ChannelSelect(
            placeholder="Pick the new channel", row=0,
            channel_types=[discord.ChannelType.forum if self.setting.forum else discord.ChannelType.text],
        )
        self.pick.callback = self._chosen
        self.add_item(self.pick)
        if settings.is_changed(key):
            reset = discord.ui.Button(
                label="Turn it off" if self.setting.default is None else "Put the original back",
                emoji="↩️", row=1,
            )
            reset.callback = self._reset
            self.add_item(reset)
        self.add_item(ToScreen("Back", "⬅️", lambda: ChannelsScreen(session, origin), 1))

    async def _chosen(self, interaction: discord.Interaction) -> None:
        channel = interaction.guild.get_channel(self.pick.values[0].id)
        problem = settings.problem_with(self.setting, channel)
        if problem:
            return await _fail(interaction, problem)
        await self._save(interaction, channel.id)

    async def _reset(self, interaction: discord.Interaction) -> None:
        await self._save(interaction, None)

    async def _save(self, interaction: discord.Interaction, value: Optional[int]) -> None:
        if not settings.set_channel(self.setting.key, value):
            return await _fail(interaction, NOT_SAVED)
        log.info("[settings] %s set to %s by %s", self.setting.key, value, interaction.user.id)
        await self.go(interaction, ChannelsScreen(self.session, self.origin))
        from cogs import _site, _site_server  # noqa: PLC0415

        try:
            await _site_server.settings_changed(interaction.client, interaction.guild, self.setting.key)
        except (_site.Oops, discord.HTTPException):
            log.exception("[settings] %s is saved, but what's posted couldn't be moved", self.setting.key)
            await interaction.followup.send("Saved, but I couldn't post the ticket button there.", ephemeral=True)

    def embed(self) -> discord.Embed:
        cid = settings.channel_id(self.setting.key)
        text = f"{self.setting.about}.\n\nNow: {f'<#{cid}>' if cid else '*not set*'}"
        if self.setting.private:
            text += "\n\n🔒 Staff only, so I'll refuse a channel ordinary members can see."
        if self.setting.key == "backup":
            text += (
                "\n\nOnce a week I'll post a copy of everything I remember there, photos included. "
                "It has birthdays and warnings in it. The first one comes within six hours."
            )
        return discord.Embed(title=f"📍 {self.setting.label}", description=text, colour=COLOUR)


# ── switches ──────────────────────────────────────────────────────────────────

class SwitchesScreen(AdminScreen):
    def __init__(self, session: Session, origin: Optional[Section] = None) -> None:
        super().__init__(session, origin)
        self.pick = discord.ui.Select(
            placeholder="Pick one to turn it on or off", row=0,
            options=[
                discord.SelectOption(
                    label=s.label, value=s.key, emoji="✅" if settings.is_on(s.key) else "⛔"
                )
                for s in settings.SWITCHES
            ],
        )
        self.pick.callback = self._chosen
        self.add_item(self.pick)
        self.add_item(BackButton(session, 1, origin))

    async def _chosen(self, interaction: discord.Interaction) -> None:
        key = self.pick.values[0]
        on = not settings.is_on(key)
        if not settings.set_switch(key, on):
            return await _fail(interaction, NOT_SAVED)
        log.info("[settings] %s turned %s by %s", key, "on" if on else "off", interaction.user.id)
        await self.go(interaction, SwitchesScreen(self.session, self.origin))

    def embed(self) -> discord.Embed:
        return discord.Embed(
            title="🎚️ On and off", colour=COLOUR,
            description="\n".join(
                f"{'✅' if settings.is_on(s.key) else '⛔'} {s.label}" for s in settings.SWITCHES
            ),
        )


# ── role menus ────────────────────────────────────────────────────────────────

MENUS = {"servers": "FFXIV servers", "activities": "Activity pings"}


def _menu(key: str) -> list[tuple[str, int]]:
    from cogs import onboarding  # noqa: PLC0415

    return onboarding.server_roles() if key == "servers" else onboarding.activity_roles()


def role_problem(role: discord.Role) -> Optional[str]:
    """Why a role can't go on a menu anybody can press."""
    if role.is_default() or role.managed:
        return "That role can't be handed out."
    if role.id in permissions.EVENT_ROLE_IDS | {ids.FRESH_MEAT_ROLE_ID, ids.COZY_GREMLINS_ROLE_ID}:
        return "That role means something to Mittens, so it can't be on a menu."
    if any(getattr(role.permissions, name, False) for name in POWERS):
        return "That role has staff powers, and anybody could give it to themselves."
    if role >= role.guild.me.top_role:
        return "That role is above mine, so I can't give it to people."
    return None


class RoleMenusScreen(AdminScreen):
    def __init__(self, session: Session, origin: Optional[Section] = None) -> None:
        super().__init__(session, origin)
        for key, label in MENUS.items():
            self.add_item(ToScreen(
                label, "🏷️", lambda key=key: RoleMenuScreen(session, key, origin), 0,
                discord.ButtonStyle.primary,
            ))
        self.add_item(BackButton(session, 1, origin))

    def embed(self) -> discord.Embed:
        return discord.Embed(
            title="🏷️ Role menus", colour=COLOUR,
            description="Add or remove roles on the menus in get-roles. The menus update by themselves.",
        )


class RoleMenuScreen(AdminScreen):
    def __init__(self, session: Session, key: str, origin: Optional[Section] = None) -> None:
        super().__init__(session, origin)
        self.key = key
        rows = _menu(key)
        self.adding = discord.ui.RoleSelect(placeholder="Add a role", row=0, disabled=len(rows) >= 25)
        self.adding.callback = self._add
        self.add_item(self.adding)
        self.removing = discord.ui.Select(
            placeholder="Take a role off", row=1, disabled=len(rows) <= 1,
            options=[discord.SelectOption(label=label[:100], value=str(rid)) for label, rid in rows],
        )
        self.removing.callback = self._remove
        self.add_item(self.removing)
        self.add_item(ToScreen("Back", "⬅️", lambda: RoleMenusScreen(session, origin), 2))

    async def _add(self, interaction: discord.Interaction) -> None:
        role = interaction.guild.get_role(self.adding.values[0].id)
        problem = role_problem(role) if role else "I can't find that role."
        rows = _menu(self.key)
        if any(rid == self.adding.values[0].id for _, rid in rows):
            problem = "That one is already on the menu."
        elif len(rows) >= 25:
            problem = "The menu is full. Discord allows 25."
        if problem:
            return await _fail(interaction, problem)
        await self._save(interaction, [*rows, (role.name[:80], role.id)])

    async def _remove(self, interaction: discord.Interaction) -> None:
        gone = int(self.removing.values[0])
        rows = [row for row in _menu(self.key) if row[1] != gone]
        if not rows:
            return await _fail(interaction, "A menu needs at least one role.")
        await self._save(interaction, rows)

    async def _save(self, interaction: discord.Interaction, rows: list[tuple[str, int]]) -> None:
        if not settings.set_role_menu(self.key, rows):
            return await _fail(interaction, NOT_SAVED)
        log.info("[settings] %s menu changed by %s", self.key, interaction.user.id)
        await self.go(interaction, RoleMenuScreen(self.session, self.key, self.origin))
        cog = interaction.client.get_cog("WelcomeSetup")
        if cog is None or not await cog.refresh_role_menus(interaction.guild):
            await interaction.followup.send(
                "Saved, but I couldn't update the menu in get-roles. "
                "**Bot Panels → Repost** will put up a fresh one.", ephemeral=True,
            )

    def embed(self) -> discord.Embed:
        return discord.Embed(
            title=f"🏷️ {MENUS[self.key]}", colour=COLOUR,
            description="\n".join(f"• {label} (<@&{rid}>)" for label, rid in _menu(self.key))
            + "\n\nTaking a role off the menu doesn't take it from people who have it.",
        )


# ── health ────────────────────────────────────────────────────────────────────

def _loops(bot: Any) -> list[str]:
    """Background jobs that should be running and aren't."""
    stopped = []
    for name, cog in bot.cogs.items():
        for attr in dir(type(cog)):
            if isinstance(getattr(type(cog), attr, None), tasks.Loop):
                loop = getattr(cog, attr)
                if not loop.is_running() or loop.failed():
                    stopped.append(f"{name}: {attr.replace('_', ' ')}")
    return stopped


def _wanted() -> set[str]:
    root = Path(__file__).resolve().parent.parent / "cogs"
    return {f"cogs.{p.stem}" for p in root.glob("*.py") if not p.name.startswith("_")}


def _missing(bot: Any) -> list[str]:
    return sorted(n.split(".")[1] for n in _wanted() - set(bot.extensions))


def troubles(bot: Any, guild: discord.Guild) -> list[str]:
    """Everything that is wrong, for this screen and the website's Health page."""
    return [
        *(f"Not loaded: {name}" for name in _missing(bot)),
        *(f"Stopped: {name}" for name in _loops(bot)),
        *(f"Can't read {Path(p).name}" for p in storage.unreadable()),
        *settings.problems(guild),
    ]


def health_embed(bot: Any, guild: discord.Guild) -> discord.Embed:
    wanted, missing, wrong = _wanted(), _missing(bot), troubles(bot, guild)

    backup = bot.get_cog("Backup")
    daily, weekly = backup.last_backups() if backup else (None, None)
    disk = shutil.disk_usage(storage.DATA_DIR) if storage.DATA_DIR.exists() else None

    embed = discord.Embed(
        title="🩺 Mittens' health",
        description=(
            "⚠️ **Needs a look**\n" + "\n".join(f"• {w}" for w in wrong)[:3500] if wrong
            else "✅ **Everything is working.**"
        ),
        colour=COLOUR_DANGER if wrong else discord.Colour.green(),
    )
    embed.add_field(name="Awake since", value=f"<t:{int(collector.started)}:R>")
    embed.add_field(name="Parts loaded", value=f"{len(wanted) - len(missing)} of {len(wanted)}")
    embed.add_field(name="Response time", value=f"{bot.latency * 1000:.0f} ms" if math.isfinite(bot.latency) else "Reconnecting")
    embed.add_field(name="Daily backup", value=daily or "None yet")
    embed.add_field(
        name="Weekly backup",
        value=weekly or ("Waiting for the first" if settings.channel_id("backup") else "Off: pick a channel"),
    )
    if disk:
        embed.add_field(name="Storage used", value=f"{disk.used / disk.total:.0%}")
    errors = "None" if not collector.total else "\n".join(
        [f"{collector.total} in total"]
        + [f"<t:{int(p.at)}:R> {p.where}: {p.text.splitlines()[0][:120]}" for p in list(collector.recent)[-3:]]
    )
    embed.add_field(name="Errors since waking", value=errors[:1024], inline=False)
    return embed


class HealthScreen(Screen):
    def __init__(self, session: Session, origin: Optional[Section] = None) -> None:
        super().__init__(session)
        self.origin = origin
        self.add_item(ToScreen("Check again", "🔄", lambda: HealthScreen(session, origin), 0))
        self.add_item(BackButton(session, 0, origin))

    def embed(self) -> discord.Embed:
        return health_embed(self.session.panel.bot, self.session.member.guild)


def _opens(screen: type[Screen]) -> Any:
    async def flow(session: Session, interaction: discord.Interaction, section: Optional[Section]) -> None:
        view = screen(session, section)
        await interaction.response.edit_message(embed=view.embed(), view=view)

    return flow


FLOWS = {
    "channels": _opens(ChannelsScreen),
    "switches": _opens(SwitchesScreen),
    "role_menus": _opens(RoleMenusScreen),
    "health": _opens(HealthScreen),
}

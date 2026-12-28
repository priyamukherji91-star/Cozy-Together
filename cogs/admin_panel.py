# cogs/admin_panel.py
# -*- coding: utf-8 -*-
"""The staff panel: one message, one button, every staff command behind it.

Why this exists: the bot has around thirty slash commands, two thirds of them
gated to staff, and `/help` deliberately doesn't list those — it is written for
members. So the staff half of the bot had no index at all, and nobody remembers
twenty command names, which channel each one insists on, or which of them takes
a `kind:` choice.

Five things shape everything below.

**A bot cannot invoke a slash command on a user's behalf.** There is no API for
it. So every button reaches the *same* callback the slash command reaches —
`_call()` finds the command in the tree and calls `cmd.callback(cmd.binding, …)`
— rather than reimplementing what it does. A reimplementation is a second copy
that drifts, and the moment it drifts the panel is lying about what the bot
does. Where a button needed behaviour a command hadn't got, the *command* grew
it and both callers use it: `channel` on `/purge`, `private` on `/status_ideas`,
`/birthday add`, `/setup_panels`, the whole hand-added avatar store.

**Calling `.callback` skips everything the tree would have run first** — the
command's own `@app_commands.check` decorators *and* a cog-wide
`interaction_check` (which is why `moderation.py`'s role gate has to be
re-stated here). So the panel does two things about it. It re-runs the
command's decorator checks itself before calling (`_checks_pass`), so a button
can never be a wider door than typing the command. And each `Action` names a
gate for *visibility*, off the same predicates the cogs use, so a drawer shows
you what you can use and nothing else. Gates written inline in a command's body
(most of Mittens' are) still enforce themselves, in the command's own words,
which is why some buttons can still say no.

**One public message, and everything behind it is private.** Twenty-five
components is Discord's cap per message, and there are more commands than that,
so the panel is a door rather than a wall: one Open button, and what it gives
you is an ephemeral screen only you can see and drive. That also buys back the
dropdowns — a channel or member select on a *shared* message would show every
mod whatever the last person picked, but on your own ephemeral copy it is yours.

**A screen asks one question.** A drawer is buttons; pressing one opens *its*
picks and nothing else. When the last required answer lands and there is nothing
optional left to weigh, the dropdown carries straight on into the command
(`PickScreen.ready`), so the common case is press, choose, done. Picks are
cleared on the way in, because a value remembered from the last button is a
value you can no longer see.

**The explaining happens one screen down.** The public message is a title, a
line and the door. The home screen is buttons and nothing else. A drawer's
embed lists that drawer's buttons, one line each (`Action.blurb`), because by
then you have narrowed thirty commands to five and the labels alone won't
separate "Birthday List" from "Today's".

Three things a button cannot do, and what happens instead:

*Channel-locked commands.* `/event` (which also takes #general, for the Event
Manager role), the admin `/birthday` commands and the `avatar_*` commands each
insist on the admin-commands channel, and an interaction happens where the
panel is. Rather than park those buttons, each of those cogs now accepts this
channel as well as its own, through one named constant. Widening a staff
command from one staff channel to two is not a permission change.

*Uploads.* A Discord modal holds text inputs and nothing else, so "add an
avatar" asks for the name and dates in a modal and then watches the channel for
the picture — the same shape `pet_care` uses for photo swaps, because staff have
met it there. `seasonal_avatar` owns that wait; the panel only starts it.

*Two commands, one job.* The landing gate and the get-roles menus live in two
cogs because they are two channels, but reposting one without the other is how
a landing zone ends up pointing at menus that are gone. That became one command
(`/setup_panels`) rather than a button that fires two, because a button gets one
interaction and the first callback spends it.

**What keeps itself up to date, and what tells you when it hasn't.** 📖 Slash
Commands is read off the live tree minus whatever already has a button, so a
newly added command appears there with no edit here. Every drawer line falls
back to the live command description when an `Action` has no blurb. And on boot
`_audit()` walks every button, checks the command behind it still exists and
still takes the arguments the button supplies, and says so on the panel itself
if it doesn't — a renamed parameter is otherwise a button that fails only when
somebody presses it. Buttons do *not* auto-appear: supplying a command's
arguments is a decision. Add an `Action` to `_sections()` and it appears.

**A button that isn't wired up yet stays.** `Action.parked` builds the button
and answers the press with a line saying why nothing happened. Greying it out
reads as "not for you", and deleting it loses the note.

The interaction token behind an ephemeral message dies after 15 minutes, so a
screen left open that long stops answering and Open starts a fresh one — the
right failure, since a stale staff screen is worth less than nothing.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from common import permissions, storage
from staffpanel.core import (
    Action,
    COLOUR,
    COLOUR_DANGER,
    DENY,
    MIN_PLACE_INTERVAL,
    PANEL_CHANNEL_ID,
    PANEL_PATH,
    PANEL_TITLE,
    PANEL_TITLES,
    REPOST_DEBOUNCE,
    STRAY_DELETE_CAP,
    STRAY_SCAN,
    Section,
    Session,
    _fail,
    _find_command,
    _passes,
    may_open,
)
from staffpanel.screens import (
    HomeScreen,
)
from staffpanel.layout import (
    HOME_ACTIONS,
    SECTIONS,
    _all_actions,
)

log = logging.getLogger("cozy.admin_panel")


# ── the public door ───────────────────────────────────────────────────────────

class OpenButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"cozypanel:open",
):
    """The only public control.

    Dynamic rather than a plain button because the panel sitting in the channel
    across a deploy is clickable before `_boot` has replaced it, and a dynamic
    item answers that click instead of leaving it hanging.
    """

    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="Administration",
                emoji="😾",
                style=discord.ButtonStyle.primary,
                custom_id="cozypanel:open",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match):  # noqa: ANN001, ARG003
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        # Logged on the way in, before anything can fail. This is the only
        # control in the channel, and when it "didn't respond in time" there is
        # otherwise no way to tell whether the click reached the bot at all.
        log.info("[panel] open pressed by %s (%s)", interaction.user, interaction.user.id)
        try:
            member = interaction.user
            if not isinstance(member, discord.Member):
                await _fail(interaction, "This only works in the server.")
                return
            if not may_open(member):
                await _fail(interaction, DENY)
                return
            panel: Optional[AdminPanel] = interaction.client.get_cog("AdminPanel")  # type: ignore[assignment]
            if panel is None:
                await _fail(interaction, "The panel isn't loaded right now.")
                return
            view = HomeScreen(Session(panel=panel, member=member))
            await interaction.response.send_message(
                embed=view.embed(), view=view, ephemeral=True
            )
        except Exception:
            log.exception("[panel] Open failed")
            await _fail(interaction, "Opening the panel went wrong. The log has the details.")


class PanelView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        self.add_item(OpenButton())

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        # discord.py's default logs and leaves the click unanswered, which
        # surfaces as "didn't respond in time" and tells nobody anything.
        log.exception("[panel] %s on the public panel failed", type(item).__name__, exc_info=error)
        await _fail(interaction, "That didn't go through. The log has the details.")


# ── panel bookkeeping ─────────────────────────────────────────────────────────

def _remember_panel(guild_id: int, channel_id: int, message_id: int) -> None:
    data = storage.load_json(PANEL_PATH, default={})
    if not isinstance(data, dict):
        data = {}
    data[str(guild_id)] = {"channel_id": channel_id, "message_id": message_id}
    storage.save_json(PANEL_PATH, data)


def _recall_panel(guild_id: int) -> Optional[tuple[int, int]]:
    data = storage.load_json(PANEL_PATH, default={})
    rec = data.get(str(guild_id)) if isinstance(data, dict) else None
    if not isinstance(rec, dict):
        return None
    try:
        return int(rec["channel_id"]), int(rec["message_id"])
    except (KeyError, TypeError, ValueError):
        return None


# ── the cog ───────────────────────────────────────────────────────────────────

class AdminPanel(commands.Cog):
    """Keeps one panel at the bottom of the staff channel and runs what it offers."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.sections = SECTIONS
        self.home_actions = HOME_ACTIONS
        self._panel: Optional[discord.Message] = None
        # Set when the panel could not delete its predecessors, or when a button
        # no longer matches the command behind it, so the symptom is explained on
        # the panel itself rather than only in a log nobody is tailing.
        self._warning: Optional[str] = None
        self._broken: list[str] = []
        self._repost: Optional[asyncio.Task] = None
        self._repost_wanted = False
        self._last_place = 0.0
        self._lock = asyncio.Lock()

    async def cog_load(self) -> None:
        # asyncio.create_task rather than bot.loop.create_task: `bot.loop` is
        # only set once the client has logged in, and a cog can be loaded before
        # that. This is always called from inside the loop, so it is safe.
        asyncio.create_task(self._boot())

    def cog_unload(self) -> None:
        if self._repost and not self._repost.done():
            self._repost.cancel()

    # ── who sees what ─────────────────────────────────────────────────────────

    def visible_actions(self, section: Section, member: discord.Member) -> list[Action]:
        return [a for a in section.actions if _passes(a.gate, member)]

    def visible_subs(self, section: Section, member: discord.Member) -> list[Section]:
        return [s for s in section.subs if self.section_visible(s, member)]

    def visible_home_actions(self, member: discord.Member) -> list[Action]:
        return [a for a in self.home_actions if _passes(a.gate, member)]

    def section_visible(self, section: Section, member: discord.Member) -> bool:
        """Anything in here you can press? An empty drawer is worse than a
        missing one — it reads as a bug rather than as a permission."""
        return bool(self.visible_actions(section, member)) or any(
            self.section_visible(sub, member) for sub in section.subs
        )

    def covered_commands(self) -> frozenset[str]:
        return frozenset(a.command for a in _all_actions() if a.command)

    def _channel(self) -> Optional[discord.TextChannel]:
        channel = self.bot.get_channel(PANEL_CHANNEL_ID)
        return channel if isinstance(channel, discord.TextChannel) else None

    # ── does every button still fit its command? ──────────────────────────────

    def _audit(self) -> list[str]:
        """Check each button against the command it stands for.

        The panel supplies arguments by name, so a renamed or removed parameter
        turns a button into something that only fails when somebody presses it,
        with a traceback in the log and a shrug on the screen. This runs at boot
        and says so on the panel instead. It reads the live tree, so it is
        checking what the bot is actually running rather than what this file
        assumes.
        """
        problems: list[str] = []
        for action in _all_actions():
            if not action.command:
                continue
            cmd = _find_command(self.bot, action.command, None)
            if cmd is None:
                problems.append(f"{action.label}: /{action.command} isn't loaded")
                continue
            try:
                params = set(inspect.signature(cmd.callback).parameters)
            except (TypeError, ValueError):
                continue
            supplied = set(action.kwargs) | {p.param for p in action.picks}
            unknown = supplied - params
            if unknown:
                problems.append(
                    f"{action.label}: /{action.command} has no "
                    + ", ".join(sorted(unknown))
                )
        return problems

    # ── drawing ───────────────────────────────────────────────────────────────

    def _build(self, guild: discord.Guild) -> tuple[discord.Embed, PanelView]:
        """A title, a line, and the door. Nothing else.

        Everything behind the door describes itself, one screen at a time, so
        summarising the drawers here would only put a wall in front of the
        button somebody came to press.
        """
        notes = [n for n in (self._warning, self._broken_note()) if n]
        description = "Every staff command, without remembering what it's called."
        if notes:
            description = "\n".join(notes) + "\n\n" + description
        embed = discord.Embed(
            title=PANEL_TITLE,
            description=description,
            colour=COLOUR_DANGER if notes else COLOUR,
        )
        embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
        embed.set_footer(text="Staff only. He checks. 🐾")
        return embed, PanelView()

    def _broken_note(self) -> Optional[str]:
        if not self._broken:
            return None
        listed = "; ".join(self._broken[:3])
        more = f" (+{len(self._broken) - 3} more)" if len(self._broken) > 3 else ""
        return f"⚠️ {len(self._broken)} button(s) no longer match their command — {listed}{more}"

    # ── placing it ────────────────────────────────────────────────────────────

    def _is_our_panel(self, message: discord.Message) -> bool:
        """One of ours, by title — never by id.

        By id is not enough, and that distinction is the whole self-trigger
        guard: the gateway can deliver MESSAGE_CREATE for a panel before
        `channel.send` has returned and `self._panel` has been reassigned, so a
        panel would see its own arrival as somebody else's message and schedule
        another move. That is a new panel every few seconds, forever. Matching
        on the title catches it whichever copy of the bot posted it.
        """
        if self.bot.user is None or message.author.id != self.bot.user.id:
            return False
        return bool(message.embeds) and (message.embeds[0].title or "") in PANEL_TITLES

    async def _clear_strays(self, channel: discord.TextChannel, keep_id: int) -> int:
        """Delete any other panel of ours still sitting in the channel.

        Belt and braces for the duplicate-panel bug: whatever leaves a stray
        behind — a crash between send and delete, two copies of the bot during
        an overlapping deploy — the next placement tidies it away instead of
        stacking. Returns how many it could not remove, which is what the
        warning line on the panel is made of.
        """
        removed = 0
        blocked = 0
        try:
            async for message in channel.history(limit=STRAY_SCAN):
                if removed >= STRAY_DELETE_CAP:
                    break
                if message.id == keep_id or not self._is_our_panel(message):
                    continue
                try:
                    await message.delete()
                    removed += 1
                except discord.NotFound:
                    pass
                except discord.Forbidden:
                    blocked += 1
        except Exception:
            log.debug("[panel] stray sweep failed", exc_info=True)
        if removed:
            log.info("[panel] cleared %d stray panel(s)", removed)
        return blocked

    async def _place(
        self, channel: discord.TextChannel, *, force: bool = False, sweep: bool = False
    ) -> Optional[bool]:
        """Post a fresh panel at the bottom and clear the old one above it.

        True if one went up, False if the rate floor refused, None if Discord did.

        `force` skips the rate floor — for `/adminpanel`, where a human has asked
        for it directly and waiting the floor out would just look broken.

        `sweep` also rakes the channel for older panels. That is a hundred-
        message history fetch, so it only runs where an abnormal state is
        expected: at boot, and when somebody asks for a panel by hand.
        """
        async with self._lock:
            now = time.monotonic()
            if not force and now - self._last_place < MIN_PLACE_INTERVAL:
                return False
            self._last_place = now

            old = self._panel
            if old is None:
                recalled = await asyncio.to_thread(_recall_panel, channel.guild.id)
                if recalled and recalled[0] == channel.id:
                    try:
                        old = await channel.fetch_message(recalled[1])
                    except (discord.NotFound, discord.Forbidden):
                        old = None
                    except Exception:
                        log.debug("[panel] could not fetch the stored panel", exc_info=True)
                        old = None

            try:
                embed, view = self._build(channel.guild)
                fresh = await channel.send(embed=embed, view=view)
            except discord.Forbidden:
                log.warning("[panel] cannot post in #%s", channel.name)
                return None
            except Exception:
                log.exception("[panel] could not post the panel")
                return None

            self._panel = fresh
            log.info("[panel] panel %s placed in #%s", fresh.id, channel.name)
            await asyncio.to_thread(_remember_panel, channel.guild.id, channel.id, fresh.id)

            # Last, so a failure above never leaves the channel with no panel.
            blocked = 0
            if old is not None and old.id != fresh.id:
                try:
                    await old.delete()
                except discord.NotFound:
                    pass
                except discord.Forbidden:
                    blocked += 1
                except Exception:
                    log.debug("[panel] could not delete the old panel", exc_info=True)

            if sweep:
                blocked += await self._clear_strays(channel, fresh.id)

            was = self._warning
            self._warning = (
                f"⚠️ I can't delete my old panels here — I need **Manage Messages** "
                f"in this channel. {blocked} stuck right now."
            ) if blocked else None
            if self._warning != was:
                try:
                    embed, view = self._build(channel.guild)
                    await fresh.edit(embed=embed, view=view)
                except Exception:
                    log.debug("[panel] could not annotate the panel", exc_info=True)
            return True

    async def repost(self, channel: discord.TextChannel) -> None:
        """Force a fresh panel."""
        self._panel = None           # whatever it pointed at may have been purged
        await self._place(channel, force=True, sweep=True)

    async def _needs_moving(self, channel: discord.TextChannel) -> bool:
        if self._panel is None:
            return True
        try:
            async for message in channel.history(limit=1):
                return message.id != self._panel.id
        except Exception:
            log.debug("[panel] could not read the channel tail", exc_info=True)
            return False
        return True

    async def _repost_soon(self) -> None:
        """One worker, looping while anybody still wants the panel moved.

        Nothing cancels it: a cancellation landing inside `_place` kills the
        placement half done, and the replacement is then refused by the rate
        floor. `pet_care._repost_soon` has the full story. The floor is waited
        out rather than dropped, so a move is never lost.
        """
        while self._repost_wanted:
            self._repost_wanted = False
            await asyncio.sleep(REPOST_DEBOUNCE)
            waited = time.monotonic() - self._last_place
            if waited < MIN_PLACE_INTERVAL:
                await asyncio.sleep(MIN_PLACE_INTERVAL - waited)
            channel = self._channel()
            if channel is None:
                return
            if await self._needs_moving(channel) and await self._place(channel) is False:
                self._repost_wanted = True      # refused by the floor: ask again

    def _schedule_repost(self) -> None:
        self._repost_wanted = True
        if self._repost is None or self._repost.done():
            self._repost = asyncio.create_task(self._repost_soon())

    async def _boot(self) -> None:
        await self.bot.wait_until_ready()
        self._broken = self._audit()
        for problem in self._broken:
            log.warning("[panel] %s", problem)
        channel = self._channel()
        if channel is None:
            log.warning("[panel] staff channel %s is not reachable", PANEL_CHANNEL_ID)
            return
        await self._place(channel, force=True, sweep=True)

    @commands.Cog.listener("on_message")
    async def _on_message(self, message: discord.Message) -> None:
        """Move the panel down for anything that lands above it — except a panel.

        Some of what arrives in this channel is the bot's own: the status
        ideas. Those have to push the panel down like anything else,
        so this ignores our *panels* rather than our messages — see
        `_is_our_panel` for why ignoring only the panel is both necessary and
        sufficient.
        """
        if message.guild is None or message.channel.id != PANEL_CHANNEL_ID:
            return
        if self._is_our_panel(message):
            return
        self._schedule_repost()

    # ── the one command, for putting the panel back ───────────────────────────

    @app_commands.command(
        name="adminpanel", description="Post the staff panel again 😾"
    )
    async def adminpanel_cmd(self, interaction: discord.Interaction) -> None:
        """Manual repost. Needed after purging the channel, since the message the
        cog is holding no longer exists and nothing replaces it until somebody
        talks."""
        if not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Guild only.", ephemeral=True)
        if not permissions.is_admin(interaction.user):
            return await interaction.response.send_message(DENY, ephemeral=True)

        channel = self._channel()
        if channel is None:
            return await interaction.response.send_message(
                "❌ I can't see the staff channel.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        self._broken = self._audit()
        await self.repost(channel)
        await interaction.followup.send(f"Panel reposted in {channel.mention}.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(OpenButton)
    await bot.add_cog(AdminPanel(bot))

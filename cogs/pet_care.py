# cogs/pet_care.py
# -*- coding: utf-8 -*-
"""Cozy Together Pets: the pet dex, each pet's bio and photo album, and the panel.

The register itself lives in `petcare/pet_registry.py`, the profile fields in
`petcare/pet_profile.py`. This cog is the Discord side of both.

**There is no care game any more.** Feeding, playing, the treat bag, the board,
the favourite-human crown and the nine o'clock post where a pet complained
about its bowl all went on 2026-10-30, the way they went from Wonderland
Mayhem's bot the week before. With nothing at stake a press changed a word and
nothing else, and the parts people actually used were the ones about the pets
themselves — the dex, the bios, the photos.

**What there is:**

* One panel in the pet channel — 📖 Pet dex, 🐾 Manage my pets, ➕ Add a pet —
  kept at the bottom of the channel (see `_schedule_repost`).
* The dex: one page per pet, its bio, and a 📷 Album button.
* Add and Edit ask for **everything**, as numbered steps (`pet_profile.STEPS`)
  because a Discord modal holds five components and a pet has seven things to
  fill in. Each step's reply carries the button to the next — a modal cannot
  open another modal.
* Right-click a photo → Apps → **Pet photo**, in the gallery or the pet
  channel: adds it to one of your pets' albums (asking which, if you have more
  than one), or registers a new pet from it. It replaced "This is my pet".
* `/pet add`, `/pet list` and `/pet remove`, for anyone who prefers commands.

**Who may do what.** A pet's bio and name are its owner's alone. Its album
takes photos from its owner and from `OWNER_USER_ID`, who can add to anyone's;
the same two may remove a photo or make one the main photo. Removing a pet
stays owner-or-mod, because taking a photo down is moderation.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from common import ids, permissions
from petcare import pet_profile, pet_registry, storage
from petcare.views import (
    AboutButton,
    AddPetModal,
    AlbumView,
    Back,
    COLOUR_NEW,
    DEX_INDEX_PAGE,
    DexButton,
    DexIndexView,
    DexRow,
    DexView,
    EMBED_COLOUR,
    ManageListView,
    ManagePetView,
    PetFormModal,
    PetPanelView,
    PhotoPickView,
    _next_view,
    _plural,
    _step_saved,
)

log = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────────────────────
GUILD_ID = ids.GUILD_ID

# The pet channel: the panel lives here, and so does everything you do with it.
PET_CARE_CHANNEL_ID = 1537820996390883440

# The pet gallery — where members actually post their photos. Only the
# right-click reaches into it, below.
PET_PHOTO_CHANNEL_ID = 1427657614061207724

# `/pet add` and ➕ Add a pet belong with the panel.
PET_REGISTER_CHANNEL_IDS: frozenset[int] = frozenset({PET_CARE_CHANNEL_ID})

# The right-click works on a photo, so it has to work where the photos are —
# and in the pet channel too.
PET_CLAIM_CHANNEL_IDS: frozenset[int] = frozenset(
    {PET_CARE_CHANNEL_ID, PET_PHOTO_CHANNEL_ID}
)

# May add photos to any pet's album, and make or remove anyone's main photo.
OWNER_USER_ID = ids.OWNER_USER_ID

PHOTO_MENU_NAME = "Pet photo"

PANEL_PATH = pet_registry.DATA_DIR / "pet_panel.json"

# How long the channel has to go quiet before the panel moves to the bottom.
# Reposting on every message makes it strobe through a conversation and spends
# rate limit for nothing; a burst of chatter should cost exactly one repost.
REPOST_DEBOUNCE = 3.0

# Component clicks don't inherit @app_commands.checks.cooldown, so the buttons
# that post something public need their own guard.
CLICK_COOLDOWN = 2.0

# Sweep the click record once it passes this many members. Comfortably above any
# plausible number of people clicking within one cooldown, so the sweep is rare.
CLICK_SWEEP_AT = 256

# Hard floor between two placements. The debounce alone is not enough: any bug
# that makes the panel react to its own arrival turns into one panel every few
# seconds forever. This is the circuit breaker, and it is deliberately not
# derived from REPOST_DEBOUNCE.
MIN_PLACE_INTERVAL = 8.0

# Identifies our own panels in channel history, for clearing up duplicates.
PANEL_TITLE = "🐾 Cozy Together Pets"

# Every title the panel has ever had. A rename would otherwise strand the
# panels already sitting in the channel: the sweeper wouldn't recognise them,
# and nothing else deletes them. Keep old names here forever, they cost nothing.
PANEL_TITLES: frozenset[str] = frozenset({PANEL_TITLE})
STRAY_SCAN = 100
STRAY_DELETE_CAP = 40

def _rooms(ids: frozenset[int]) -> str:
    return " or ".join(f"<#{cid}>" for cid in sorted(ids))


# ──────────────────────────────────────────────────────────────
# Who may do what
# ──────────────────────────────────────────────────────────────
def _is_mod(user: discord.abc.User) -> bool:
    """Who may take somebody else's pet down. Matches the rest of the bot."""
    return isinstance(user, discord.Member) and user.guild_permissions.manage_messages


def admin_only():
    def check(interaction: discord.Interaction) -> bool:
        if permissions.is_admin(interaction.user):
            return True
        raise app_commands.CheckFailure("You do not have permission to use this command.")

    return app_commands.check(check)


# ──────────────────────────────────────────────────────────────
# Panel bookkeeping
# ──────────────────────────────────────────────────────────────
def _load_panel() -> dict[str, Any]:
    data = storage.load_json(PANEL_PATH, default={})
    return data if isinstance(data, dict) else {}


def _remember_panel(guild_id: int, channel_id: int, message_id: int) -> None:
    data = _load_panel()
    data[str(guild_id)] = {"channel_id": channel_id, "message_id": message_id}
    storage.save_json(PANEL_PATH, data)


def _recall_panel(guild_id: int) -> tuple[int, int] | None:
    rec = _load_panel().get(str(guild_id))
    if not isinstance(rec, dict):
        return None
    try:
        return int(rec["channel_id"]), int(rec["message_id"])
    except (KeyError, TypeError, ValueError):
        return None


# ──────────────────────────────────────────────────────────────
# The cog
# ──────────────────────────────────────────────────────────────
class PetCare(commands.Cog):
    """🐾 Cozy Together's pets: the dex, their bios and their photo albums."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._panel: discord.Message | None = None
        self._repost: asyncio.Task[None] | None = None
        # Set by `_schedule_repost`, cleared by the worker each time round.
        # A flag rather than one task per request, so a move asked for during a
        # placement queues another pass instead of killing the one in flight.
        self._repost_wanted = False
        self._clicks: dict[int, float] = {}
        self._lock = asyncio.Lock()
        self._last_place = 0.0

        # Context menus can't use decorators inside a Cog, so build it by hand.
        self._ctx_menu: app_commands.ContextMenu | None = app_commands.ContextMenu(
            name=PHOTO_MENU_NAME, callback=self.photo_menu
        )
        try:
            bot.tree.add_command(self._ctx_menu)
        except Exception:
            # Losing the right-click entry beats losing the whole cog.
            log.exception("[pets] could not register the %r menu", PHOTO_MENU_NAME)
            self._ctx_menu = None

    async def cog_load(self) -> None:
        # asyncio.create_task rather than bot.loop.create_task: `bot.loop` is
        # only set once the client has logged in, and a cog can be loaded before
        # that. This is always called from inside the loop, so it is safe either
        # way round.
        asyncio.create_task(self._boot())

    async def cog_unload(self) -> None:
        if self._repost and not self._repost.done():
            self._repost.cancel()
        if self._ctx_menu is not None:
            kind = self._ctx_menu.type
            self.bot.tree.remove_command(PHOTO_MENU_NAME, type=kind)
            self.bot.tree.remove_command(
                PHOTO_MENU_NAME, type=kind, guild=discord.Object(id=GUILD_ID)
            )
            self._ctx_menu = None

    # ── helpers ───────────────────────────────────────────────────────────────

    def _channel(self) -> discord.TextChannel | None:
        guild = self.bot.get_guild(GUILD_ID)
        if guild is None:
            return None
        channel = guild.get_channel(PET_CARE_CHANNEL_ID)
        return channel if isinstance(channel, discord.TextChannel) else None

    def _too_fast(self, user_id: int) -> bool:
        now = time.monotonic()
        last = self._clicks.get(user_id, 0.0)
        if now - last < CLICK_COOLDOWN:
            return True
        self._clicks[user_id] = now
        # Entries older than the cooldown can never deny anyone, so keeping them
        # only grows the dict by one per member who has ever clicked. Swept here
        # rather than on a timer — this is the only thing that adds to it.
        if len(self._clicks) > CLICK_SWEEP_AT:
            cutoff = now - CLICK_COOLDOWN
            self._clicks = {
                uid: seen for uid, seen in self._clicks.items() if seen > cutoff
            }
        return False

    async def _resolve(self, guild: discord.Guild, token: str) -> pet_registry.Pet | None:
        pet = await asyncio.to_thread(pet_registry.get_pet, guild.id, token)
        if pet is None:
            pet = await asyncio.to_thread(pet_registry.find_by_name, guild.id, token)
        return pet

    def _thumb(self, pet: pet_registry.Pet) -> discord.File | None:
        raw = pet_registry.image_bytes(pet)
        if raw is None:
            return None
        return discord.File(io.BytesIO(raw), filename="pet.png")

    @staticmethod
    async def _deny(interaction: discord.Interaction, text: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)

    @staticmethod
    def _owner_name(guild: discord.Guild, pet: pet_registry.Pet) -> str:
        owner = guild.get_member(pet.owner_id)
        return owner.display_name if owner else "someone who left"

    # ── who may do what ───────────────────────────────────────────────────────

    @staticmethod
    def _may_manage(user: discord.abc.User, pet: pet_registry.Pet) -> bool:
        """Owner, or a mod. For *removal* — the same rule `/pet remove` applies.

        Mods keep this because taking a pet down is moderation: somebody has to
        be able to remove a photo that shouldn't be up.
        """
        return pet.owner_id == user.id or _is_mod(user)

    @staticmethod
    def _may_edit(user: discord.abc.User, pet: pet_registry.Pet) -> bool:
        """Owner only, for the bio and the name.

        Deliberately narrower than `_may_manage`. Taking a pet down is
        moderation; rewriting its bio is writing in somebody else's name, and no
        amount of manage-server permission makes that a thing anyone needs to do.
        """
        return pet.owner_id == user.id

    @staticmethod
    def _may_curate(user: discord.abc.User, pet: pet_registry.Pet) -> bool:
        """The album: its owner, and `OWNER_USER_ID`, who can add to anyone's."""
        return pet.owner_id == user.id or user.id == OWNER_USER_ID

    # ── the panel ─────────────────────────────────────────────────────────────

    async def _build_panel(
        self, guild: discord.Guild
    ) -> tuple[discord.Embed, PetPanelView]:
        """A title, one line, and the three buttons. A way in, not a report."""
        pets = await asyncio.to_thread(pet_registry.all_pets, guild.id)
        embed = discord.Embed(title=PANEL_TITLE, colour=EMBED_COLOUR)
        if not pets:
            embed.description = "No pets here yet.\n\n-# Press **➕ Add a pet**."
        else:
            embed.description = (
                f"-# {_plural(len(pets), 'pet')} in the dex. Right-click a photo in "
                f"{_rooms(PET_CLAIM_CHANNEL_IDS)} → Apps → **{PHOTO_MENU_NAME}** "
                "to put it in their album."
            )
        return embed, PetPanelView(self, len(pets))

    async def _clear_strays(self, channel: discord.TextChannel, keep_id: int) -> None:
        """Delete any other panel of ours still sitting in the channel.

        Belt and braces for the duplicate-panel bug: whatever leaves a stray
        behind — a crash between send and delete, a second process, a botched
        deploy — the next placement tidies it away instead of stacking.
        """
        removed = 0
        try:
            async for message in channel.history(limit=STRAY_SCAN):
                if removed >= STRAY_DELETE_CAP:
                    break
                if message.id == keep_id or self.bot.user is None:
                    continue
                if message.author.id != self.bot.user.id or not message.embeds:
                    continue
                if (message.embeds[0].title or "") not in PANEL_TITLES:
                    continue
                try:
                    await message.delete()
                    removed += 1
                except (discord.NotFound, discord.Forbidden):
                    pass
        except Exception:
            log.debug("[pets] stray sweep failed", exc_info=True)
        if removed:
            log.info("[pets] cleared %d stray panel(s)", removed)

    async def _place_panel(
        self, channel: discord.TextChannel, *, force: bool = False, sweep: bool = False
    ) -> bool | None:
        """Put a fresh panel at the bottom and clear the one above it.

        True if a panel went up, False if the rate floor refused it (ask again),
        None if Discord did (asking again would only repeat it forever).

        `force` skips the circuit breaker — for `/petpanel`, where a human has
        asked for it directly and waiting out the floor would just look broken.

        `sweep` also rakes the channel for older panels of ours. That is a
        hundred-message history fetch, so it only runs where an abnormal state is
        expected: at boot, and when an admin asks for a panel by hand. The
        ordinary path already deletes the panel it replaces.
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
                        log.debug("[pets] could not fetch the stored panel", exc_info=True)
                        old = None

            try:
                embed, view = await self._build_panel(channel.guild)
                fresh = await channel.send(embed=embed, view=view)
            except discord.Forbidden:
                log.warning("[pets] cannot post the panel in #%s", channel.name)
                return None
            except Exception:
                log.exception("[pets] could not post the panel")
                return None

            self._panel = fresh
            log.info(
                "[pets] panel %s placed in #%s — %d pets in the dex",
                fresh.id, channel.name, view.option_count,
            )
            await asyncio.to_thread(_remember_panel, channel.guild.id, channel.id, fresh.id)

            # Last, so a failure above never leaves the channel with no panel.
            if old is not None and old.id != fresh.id:
                try:
                    await old.delete()
                except (discord.NotFound, discord.Forbidden):
                    pass
                except Exception:
                    log.debug("[pets] could not delete the old panel", exc_info=True)

            if sweep:
                await self._clear_strays(channel, fresh.id)

            return True

    async def _repost_soon(self) -> None:
        """One worker, looping while anybody still wants the panel moved.

        **It used to be cancel-and-replace, and that is what dropped moves.**
        Cancelling a pending task is harmless while it is asleep and destructive
        once it has started placing: the cancellation lands inside
        `_place_panel`, around an `await channel.send` with `_last_place`
        already stamped, so the placement dies half-done *and* the replacement
        then fails the rate floor and returns without posting. So nothing is
        cancelled: a second request sets the flag again and this loop goes round
        once more, which also leaves the panel under the *newest* post.

        The rate floor is waited out rather than dropped, or anything landing
        just after a placement would lose its move.
        """
        try:
            while self._repost_wanted:
                self._repost_wanted = False

                await asyncio.sleep(REPOST_DEBOUNCE)
                waited = time.monotonic() - self._last_place
                if waited < MIN_PLACE_INTERVAL:
                    await asyncio.sleep(MIN_PLACE_INTERVAL - waited)

                channel = self._channel()
                if channel is None:
                    return
                if await self._place_panel(channel) is False:
                    # Refused by the floor, because something else placed a
                    # panel while we waited. Ask again rather than losing it.
                    self._repost_wanted = True
        except asyncio.CancelledError:
            return

    def _schedule_repost(self) -> None:
        """Queue a move of the panel to the bottom of the channel.

        **Raise a flag, do not cancel a worker.** See `_repost_soon` for what
        cancelling one mid-placement cost.
        """
        self._repost_wanted = True
        if self._repost is None or self._repost.done():
            self._repost = asyncio.create_task(self._repost_soon())

    def _after_post(self) -> None:
        """Call after the cog posts something public, in place of on_message.

        A card from 📢 Show everyone or 🐾 About is an interaction response, and
        Discord gives it the bot as its author — so `_on_message`, which has to
        ignore the bot's own posts, never sees it, and the card would sit
        *under* the panel.
        """
        self._schedule_repost()

    async def _boot(self) -> None:
        await self.bot.wait_until_ready()
        channel = self._channel()
        if channel is None:
            log.warning("[pets] pet channel %s is not reachable", PET_CARE_CHANNEL_ID)
            return
        await self._place_panel(channel, sweep=True)

    @commands.Cog.listener("on_message")
    async def _on_message(self, message: discord.Message) -> None:
        """Move the panel down for other people's messages — never for our own.

        Matching on our previous panel's id is not enough. The gateway can
        deliver MESSAGE_CREATE for a panel before `channel.send` has returned and
        `self._panel` has been reassigned, so the panel would see its own arrival
        as foreign traffic and schedule another move: one new panel every few
        seconds, forever. Two copies of the bot (an overlapping deploy) produce
        the same loop by seeing each other's panels.

        Ignoring our own user id kills both, and the cog's own posts schedule
        their move explicitly instead — see `_after_post`.
        """
        if message.guild is None or message.channel.id != PET_CARE_CHANNEL_ID:
            return
        if self.bot.user is not None and message.author.id == self.bot.user.id:
            return
        self._schedule_repost()

    @app_commands.command(name="petpanel", description="Post the pet panel again 🐾")
    @admin_only()
    async def petpanel_cmd(self, interaction: discord.Interaction) -> None:
        """Manual repost. Needed after purging the channel, since the panel the
        cog is holding on to no longer exists and nothing else will replace it
        until somebody talks."""
        channel = self._channel()
        if channel is None:
            return await interaction.response.send_message(
                "❌ I can't see the pet channel.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        self._panel = None          # whatever it was pointing at may be purged
        if not await self._place_panel(channel, force=True, sweep=True):
            return await interaction.followup.send(
                "❌ I couldn't post it. Check I have Send Messages and Embed Links there.",
                ephemeral=True,
            )
        await interaction.followup.send(
            f"🐾 Panel posted in {channel.mention}.", ephemeral=True
        )

    # ── the dex ───────────────────────────────────────────────────────────────

    async def _dex_entries(
        self, guild: discord.Guild
    ) -> tuple[list[pet_registry.Pet], list[DexRow]]:
        """The dex in order, with owner names.

        Numbered by registration date so the numbers are stable — a pet added
        later lands at the end instead of shifting everyone along.
        """
        pets = await asyncio.to_thread(pet_registry.all_pets, guild.id)
        pets.sort(key=lambda p: (p.added or "", p.name.casefold()))
        rows = [(n, pet, self._owner_name(guild, pet)) for n, pet in enumerate(pets, 1)]
        return pets, rows

    async def open_dex_index(self, interaction: discord.Interaction, page: int = 0) -> None:
        """The whole dex at a glance — 13 arrow clicks to reach the end was silly."""
        guild = interaction.guild
        if guild is None:
            return
        pets, rows = await self._dex_entries(guild)
        if not pets:
            return await self._deny(interaction, "📖 The dex is empty. ➕ Add a pet starts it off.")

        pages = max(1, (len(rows) + DEX_INDEX_PAGE - 1) // DEX_INDEX_PAGE)
        page = max(0, min(page, pages - 1))
        window = rows[page * DEX_INDEX_PAGE:(page + 1) * DEX_INDEX_PAGE]

        embed = discord.Embed(
            title="📖 The pet dex",
            description="\n".join(
                f"`#{n:03d}` **{pet.name}** — {who}'s"
                + (f" · 📷 {len(pet.album)}" if pet.album else "")
                for n, pet, who in window
            ),
            colour=EMBED_COLOUR,
        )
        embed.set_footer(
            text=_plural(len(rows), "pet") + (f" · page {page + 1}/{pages}" if pages > 1 else "")
        )

        view = DexIndexView(self, window, page, pages)
        await interaction.response.edit_message(
            content=None, embed=embed, view=view, attachments=[]
        )

    async def open_dex(
        self, interaction: discord.Interaction, page: int = 0, *, edit: bool = False
    ) -> None:
        """One page per pet: who they are, whose they are, and their album."""
        guild = interaction.guild
        if guild is None:
            return
        pets, rows = await self._dex_entries(guild)
        if not pets:
            return await self._deny(interaction, "📖 The dex is empty. ➕ Add a pet starts it off.")

        total = len(pets)
        page = max(0, min(page, total - 1))
        pet = pets[page]

        embed = discord.Embed(
            title=f"#{page + 1:03d} · {pet.name}",
            description=f"{self._owner_name(guild, pet)}'s",
            colour=EMBED_COLOUR,
        )
        pet_profile.apply(embed, pet)
        if not pet.has_profile:
            embed.add_field(
                name="No bio yet",
                value="Their owner can add one from 🐾 **Manage my pets** → ✏️ Edit bio.",
                inline=False,
            )
        embed.set_footer(
            text=f"{page + 1} of {total} · 📷 {_plural(len(pet.album), 'photo')}"
        )

        file = self._thumb(pet)
        if file is not None:
            embed.set_thumbnail(url="attachment://pet.png")

        view = DexView(self, page, total, pet, rows)
        if edit:
            await interaction.response.edit_message(
                content=None, embed=embed, view=view,
                attachments=[file] if file else [],
            )
        else:
            await interaction.response.send_message(
                embed=embed, view=view,
                file=file or discord.utils.MISSING, ephemeral=True,
            )

    # ── the album ─────────────────────────────────────────────────────────────

    async def open_album(
        self, interaction: discord.Interaction, pet_id: str, index: int, back: Back,
        *, confirming: bool = False, note: str | None = None,
    ) -> None:
        """One photo, full width, editing the screen it was opened from."""
        guild = interaction.guild
        if guild is None:
            return
        pet = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if pet is None:
            return await self._deny(interaction, "❌ That pet isn't registered any more.")

        total = len(pet.album)
        index = max(0, min(index, total - 1)) if total else 0
        embed = discord.Embed(title=f"📷 {pet.name}'s album", colour=EMBED_COLOUR)
        file = None
        if total:
            raw = await asyncio.to_thread(pet_registry.album_bytes, pet.album[index])
            if raw is not None:
                file = discord.File(io.BytesIO(raw), filename="album.jpg")
                embed.set_image(url="attachment://album.jpg")
            lines = [note] if note else []
            lines.append(
                "**Remove this photo?** It can't be brought back." if confirming
                else f"-# {index + 1} of {total}"
            )
            embed.description = "\n".join(lines)
        else:
            embed.description = (
                (f"{note}\n\n" if note else "")
                + "No photos yet.\n\n-# Right-click a photo in "
                f"{_rooms(PET_CLAIM_CHANNEL_IDS)} → Apps → **{PHOTO_MENU_NAME}** to add one."
            )

        view = AlbumView(
            self, pet, index, back,
            curate=self._may_curate(interaction.user, pet), confirming=confirming,
        )
        await interaction.response.edit_message(
            content=None, embed=embed, view=view, attachments=[file] if file else []
        )

    async def _album_target(
        self, interaction: discord.Interaction, pet_id: str, index: int
    ) -> tuple[pet_registry.Pet, str] | None:
        guild = interaction.guild
        if guild is None:
            return None
        pet = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if pet is None:
            await self._deny(interaction, "❌ That pet isn't registered any more.")
            return None
        # Checked here, not only when the buttons were drawn — the view is a
        # suggestion, this is the gate.
        if not self._may_curate(interaction.user, pet):
            await self._deny(interaction, "❌ That's not your pet.")
            return None
        if not 0 <= index < len(pet.album):
            await self._deny(interaction, "❌ That photo isn't in the album any more.")
            return None
        return pet, pet.album[index]

    async def album_remove(
        self, interaction: discord.Interaction, pet_id: str, index: int, back: Back
    ) -> None:
        target = await self._album_target(interaction, pet_id, index)
        if target is None:
            return
        pet, name = target
        try:
            await asyncio.to_thread(
                pet_registry.remove_from_album, pet.guild_id, pet.pet_id, name
            )
        except pet_registry.PetError as e:
            return await self._deny(interaction, f"❌ {e}")
        await self.open_album(
            interaction, pet_id, max(0, index - 1), back, note="🗑️ Photo removed."
        )

    async def album_main(
        self, interaction: discord.Interaction, pet_id: str, index: int, back: Back
    ) -> None:
        target = await self._album_target(interaction, pet_id, index)
        if target is None:
            return
        pet, name = target
        try:
            await asyncio.to_thread(
                pet_registry.face_from_album, pet.guild_id, pet.pet_id, name
            )
        except pet_registry.PetError as e:
            return await self._deny(interaction, f"❌ {e}")
        await self.open_album(
            interaction, pet_id, index, back,
            note=f"⭐ This is {pet.name}'s main photo now.",
        )

    async def add_photos(
        self, interaction: discord.Interaction, pet_id: str,
        images: list[discord.Attachment], *, edit: bool = False,
    ) -> None:
        """Read the attachments and put them in the album. Ownership re-checked."""
        guild = interaction.guild
        if guild is None:
            return
        if edit:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True)

        async def say(text: str) -> None:
            if edit:
                await interaction.edit_original_response(content=text, view=None)
            else:
                await interaction.followup.send(text, ephemeral=True)

        pet = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if pet is None:
            return await say("❌ That pet isn't registered any more.")
        if not self._may_curate(interaction.user, pet):
            return await say("❌ You can only add photos to your own pets.")

        # One at a time, so ten large photos are never all in memory at once.
        added = 0
        problem = ""
        for image in images:
            try:
                raw = await image.read()
            except Exception:
                log.exception("[pets] could not download a photo for the album")
                problem = "I couldn't download that photo."
                continue
            try:
                pet, count = await asyncio.to_thread(
                    pet_registry.add_to_album, guild.id, pet.pet_id, [raw]
                )
                added += count
            except pet_registry.PetError as e:
                problem = str(e)
            except Exception:
                log.exception("[pets] album add failed for %s", pet_id)
                problem = "Something went wrong saving that. Try again in a moment."

        if not added:
            return await say(f"❌ {problem}")
        text = f"📷 Added {_plural(added, 'photo')} to **{pet.name}**'s album"
        text += f" — {len(pet.album)} of {pet_registry.MAX_ALBUM}."
        if added < len(images):
            text += f"\n⚠️ {len(images) - added} didn't go in: {problem}"
        await say(text)

    # ── right-click → Apps → Pet photo ────────────────────────────────────────

    async def photo_menu(
        self, interaction: discord.Interaction, message: discord.Message
    ) -> None:
        """Right-click a photo → Apps → Pet photo.

        Any photo in the channel may go in an album, whoever posted it — a
        friend's picture of your cat is still your cat — but only into your own
        pets' albums, except for `OWNER_USER_ID`, who can add to anyone's.

        Registering a new pet from it is offered only on a photo you posted
        yourself, the rule "This is my pet" had: otherwise anybody could
        register somebody else's pet off the gallery as their own.
        """
        guild = interaction.guild
        if guild is None:
            return await self._deny(interaction, "⚠️ This only works in a server.")
        if interaction.channel is None or interaction.channel.id not in PET_CLAIM_CHANNEL_IDS:
            return await self._deny(
                interaction, f"🚫 This works on photos in {_rooms(PET_CLAIM_CHANNEL_IDS)}."
            )

        images = [
            a for a in message.attachments
            if (a.content_type or "").startswith("image/")
            and a.size <= pet_registry.MAX_UPLOAD_BYTES
        ]
        if not images:
            return await self._deny(interaction, "❌ There's no photo on that message.")

        user = interaction.user
        everyone = user.id == OWNER_USER_ID
        all_pets = await asyncio.to_thread(pet_registry.all_pets, guild.id)
        own = [p for p in all_pets if p.owner_id == user.id]
        if everyone:
            pets = own + [p for p in all_pets if p.owner_id != user.id]
        else:
            pets = own
        can_register = (
            message.author.id == user.id
            and len(own) < pet_registry.MAX_PETS_PER_OWNER
        )

        if not pets and not can_register:
            return await self._deny(
                interaction,
                "🐾 You haven't registered a pet yet. Press **➕ Add a pet** on the "
                f"panel in <#{PET_CARE_CHANNEL_ID}>, or right-click a photo **you** "
                "posted to register one from it.",
            )

        # One pet and nothing else to offer: there is no question to ask.
        if len(pets) == 1 and not can_register:
            return await self.add_photos(interaction, pets[0].pet_id, images)

        names = {p.owner_id: self._owner_name(guild, p) for p in pets}
        text = (
            f"📷 {_plural(len(images), 'photo')} — whose album?"
            if pets else "📷 Register a new pet from this photo?"
        )
        await interaction.response.send_message(
            text,
            view=PhotoPickView(
                self, pets, images, can_register=can_register, names=names,
                shows_owner=everyone,
            ),
            ephemeral=True,
        )

    # ── adding and editing ────────────────────────────────────────────────────

    def _cannot_register_here(self, interaction: discord.Interaction) -> bool:
        return (
            not interaction.channel
            or interaction.channel.id not in PET_REGISTER_CHANNEL_IDS
        )

    async def _deny_register_channel(self, interaction: discord.Interaction) -> None:
        await self._deny(interaction, f"🚫 Register pets in {_rooms(PET_REGISTER_CHANNEL_IDS)}.")

    async def open_add_pet(self, interaction: discord.Interaction) -> None:
        """The panel's ➕ button.

        The same channel rule as `/pet add`, checked rather than assumed: the
        panel is wherever `/petpanel` last put it, which need not be a room
        where registering is allowed.
        """
        if interaction.guild is None:
            return await self._deny(interaction, "⚠️ This only works in a server.")
        if self._cannot_register_here(interaction):
            return await self._deny_register_channel(interaction)
        await interaction.response.send_modal(PetFormModal(self))

    async def register_from_form(
        self, interaction: discord.Interaction, form: PetFormModal,
        name: str, profile: dict[str, str],
    ) -> None:
        try:
            raw = await form._photo_bytes()
            if raw is None:
                raise pet_registry.PetError("I need a photo of them.")
        except pet_registry.PetError as exc:
            return await interaction.followup.send(f"❌ {exc}", ephemeral=True)
        await self._register(interaction, name, raw, profile, stepped=True)

    async def _register(
        self, interaction: discord.Interaction, name: str, raw: bytes,
        profile: dict[str, str], *, stepped: bool,
    ) -> None:
        """Shared tail of every registration route. Assumes a deferred response.

        `stepped` is for the routes that are step 1 of `pet_profile.STEPS` — the
        panel and the right-click — whose reply carries the button to step 2.
        `/pet add` asked the whole bio already, so it gets no button.
        """
        guild = interaction.guild
        assert guild is not None
        try:
            pet = await asyncio.to_thread(
                pet_registry.add_pet, guild.id, interaction.user.id, name.strip(), raw
            )
        except pet_registry.PetError as e:
            return await interaction.followup.send(f"❌ {e}", ephemeral=True)
        except Exception:
            log.exception("[pets] registration failed")
            return await interaction.followup.send(
                "❌ Something went wrong saving that. Try again in a moment.", ephemeral=True
            )

        # The pet exists from here on; a bio or album photo that didn't stick
        # is editable later, and saying so would turn a success into a failure.
        if any(profile.values()):
            try:
                pet = await asyncio.to_thread(
                    pet_registry.save_profile, guild.id, pet.pet_id, profile
                )
            except Exception:
                log.warning("[pets] could not save the profile for %s", pet.pet_id, exc_info=True)
        try:
            pet, _ = await asyncio.to_thread(
                pet_registry.add_to_album, guild.id, pet.pet_id, [raw]
            )
        except Exception:
            log.warning("[pets] could not start the album for %s", pet.pet_id, exc_info=True)

        if stepped:
            await interaction.followup.send(
                f"🐾 **{pet.name}** is in the dex.\n" + _step_saved(pet.name, 1),
                view=_next_view(self, pet.pet_id, 1),
                ephemeral=True,
            )
        else:
            left = pet_profile.missing(pet)
            await interaction.followup.send(
                f"🐾 **{pet.name}** is in the dex."
                + (f"\nStill blank: {', '.join(left)} — fill them in from "
                   "🐾 **Manage my pets** → ✏️ Edit bio." if left else ""),
                ephemeral=True,
            )
        await self.announce_pet(pet)

    async def save_from_form(
        self, interaction: discord.Interaction, form: PetFormModal, pet_id: str,
        name: str, profile: dict[str, str],
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        # Checked again on the way back: a modal can sit open for as long as
        # somebody likes, and the pet may be gone or not theirs by now.
        record = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if record is None:
            return await interaction.followup.send(
                "❌ That pet isn't registered any more.", ephemeral=True
            )
        if not self._may_edit(interaction.user, record):
            return await interaction.followup.send("❌ That's not your pet.", ephemeral=True)

        try:
            raw = await form._photo_bytes()
            pet = await asyncio.to_thread(
                pet_registry.save_profile, guild.id, pet_id, profile, new_name=name
            )
            if raw is not None:
                await asyncio.to_thread(
                    pet_registry.replace_photo, guild.id, pet_id, interaction.user.id, raw
                )
        except pet_registry.PetError as exc:
            return await interaction.followup.send(f"❌ {exc}", ephemeral=True)

        if raw is not None:
            try:
                pet, _ = await asyncio.to_thread(
                    pet_registry.add_to_album, guild.id, pet_id, [raw]
                )
            except pet_registry.PetError:
                pass        # a full album still has a new face; nothing to say
            except Exception:
                log.warning("[pets] new photo not added to %s's album", pet_id, exc_info=True)

        await interaction.followup.send(
            _step_saved(pet.name, 1),
            view=_next_view(self, pet.pet_id, 1),
            ephemeral=True,
        )

    async def open_editor(self, interaction: discord.Interaction, pet_id: str) -> None:
        """Straight into the first pop-up, everything pre-filled."""
        record = await self._editable(interaction, pet_id)
        if record is not None:
            await interaction.response.send_modal(PetFormModal(self, record))

    async def open_step(
        self, interaction: discord.Interaction, pet_id: str, step: int
    ) -> None:
        """Step `step` (0-based, never 0 — that is `PetFormModal`) of the bio."""
        record = await self._editable(interaction, pet_id)
        if record is None:
            return
        total = len(pet_profile.STEPS)
        _what, fields = pet_profile.STEPS[step]

        async def save(
            inter: discord.Interaction, values: dict[str, str], _name: str | None
        ) -> None:
            fresh = await self._editable(inter, pet_id)
            if fresh is None:
                return
            try:
                pet = await asyncio.to_thread(
                    pet_registry.save_profile, fresh.guild_id, pet_id, values
                )
            except pet_registry.PetError as e:
                return await self._deny(inter, f"❌ {e}")
            await inter.response.send_message(
                _step_saved(pet.name, step + 1),
                view=_next_view(self, pet_id, step + 1),
                ephemeral=True,
            )

        await interaction.response.send_modal(
            pet_profile.ProfileModal(
                fields, title=f"{record.name} — step {step + 1} of {total}",
                save=save, pet=record,
            )
        )

    async def _editable(
        self, interaction: discord.Interaction, pet_id: str
    ) -> pet_registry.Pet | None:
        guild = interaction.guild
        if guild is None:
            return None
        record = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if record is None:
            await self._deny(interaction, "❌ That pet isn't registered any more.")
            return None
        if not self._may_edit(interaction.user, record):
            await self._deny(interaction, "❌ That's not your pet.")
            return None
        return record

    async def announce_pet(self, pet: pet_registry.Pet) -> None:
        """One line, in the channel, for everybody."""
        channel = self._channel()
        if channel is None:
            return
        embed = discord.Embed(
            description=f"**{pet.name}** has joined Cozy Together!",
            colour=COLOUR_NEW,
        )
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            log.warning("[pets] could not announce %s", pet.pet_id, exc_info=True)
        self._after_post()

    # ── your own pets ─────────────────────────────────────────────────────────

    async def open_manage(
        self, interaction: discord.Interaction, *, edit: bool = False
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return
        pets = await asyncio.to_thread(pet_registry.pets_of, guild.id, interaction.user.id)
        if not pets:
            return await self._deny(
                interaction, "🐾 You haven't registered any pets. Press **➕ Add a pet**."
            )

        text = f"🐾 You have **{_plural(len(pets), 'pet')}**"
        view = ManageListView(self, pets)
        if edit:
            await interaction.response.edit_message(
                content=text, embed=None, view=view, attachments=[]
            )
        else:
            await interaction.response.send_message(text, view=view, ephemeral=True)

    async def show_manage_pet(
        self, interaction: discord.Interaction, pet_id: str, *, confirming: bool = False
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return
        record = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if record is None:
            return await self._deny(interaction, "❌ That pet isn't registered any more.")
        if not self._may_manage(interaction.user, record):
            return await self._deny(interaction, "❌ That's not your pet.")

        embed = discord.Embed(
            title=f"🐾 {record.name}",
            colour=EMBED_COLOUR,
            description=(
                "**Remove them?** This deletes their photo, their album and their "
                "bio, and takes them out of the dex."
                if confirming else f"📷 {_plural(len(record.album), 'photo')} in their album"
            ),
        )
        if not confirming:
            pet_profile.apply(embed, record)
            still_blank = pet_profile.missing(record)
            if still_blank:
                embed.set_footer(text="Still blank: " + ", ".join(still_blank))

        file = self._thumb(record)
        if file is not None:
            embed.set_thumbnail(url="attachment://pet.png")

        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=ManagePetView(self, record.pet_id, confirming=confirming),
            attachments=[file] if file else [],
        )

    async def remove_pet(self, interaction: discord.Interaction, pet_id: str) -> None:
        guild = interaction.guild
        if guild is None:
            return
        record = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if record is None:
            return await self._deny(interaction, "❌ That pet isn't registered any more.")
        # Checked again here, not just when the button was drawn — the view is a
        # suggestion, this is the gate.
        if not self._may_manage(interaction.user, record):
            return await self._deny(interaction, "❌ That's not your pet.")

        try:
            await asyncio.to_thread(pet_registry.remove_pet, guild.id, record.pet_id)
        except pet_registry.PetError as e:
            return await self._deny(interaction, f"❌ {e}")

        await interaction.response.edit_message(
            content=f"🗑️ **{record.name}** has been removed.",
            embed=None, view=None, attachments=[],
        )
        self._schedule_repost()   # the panel's count just changed

    # ── /pet ──────────────────────────────────────────────────────────────────

    pet = app_commands.Group(name="pet", description="Register and manage your pets 🐾")

    @pet.command(name="add", description="Register one of your pets 🐾")
    @app_commands.describe(name="What they're called", photo="A picture of them")
    @app_commands.checks.cooldown(2, 30.0)
    async def pet_add(
        self,
        interaction: discord.Interaction,
        name: str,
        photo: discord.Attachment,
    ) -> None:
        if interaction.guild is None:
            return await interaction.response.send_message(
                "⚠️ This only works in a server.", ephemeral=True
            )
        if self._cannot_register_here(interaction):
            return await self._deny_register_channel(interaction)
        if not (photo.content_type or "").startswith("image/"):
            return await interaction.response.send_message(
                "❌ That needs to be an image.", ephemeral=True
            )
        if photo.size > pet_registry.MAX_UPLOAD_BYTES:
            return await interaction.response.send_message(
                f"❌ {pet_registry.TOO_BIG}", ephemeral=True
            )

        # Every refusal above happens before this, because a modal is the
        # command's one response — once it opens there is no taking it back and
        # telling somebody their photo was the wrong sort of file.
        await interaction.response.send_modal(AddPetModal(self, name, photo))

    @pet.command(name="list", description="See every pet registered in the server 🐾")
    async def pet_list(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return await interaction.response.send_message(
                "⚠️ This only works in a server.", ephemeral=True
            )

        pets = await asyncio.to_thread(pet_registry.all_pets, interaction.guild.id)
        if not pets:
            return await interaction.response.send_message(
                "No pets registered yet. Be the first with `/pet add`.", ephemeral=True
            )

        rows = [f"🐾 **{p.name}** — {self._owner_name(interaction.guild, p)}'s" for p in pets]
        embed = discord.Embed(
            title="Registered pets",
            description="\n".join(rows[:40]),
            colour=EMBED_COLOUR,
        )
        if len(pets) > 40:
            embed.set_footer(text=f"…and {len(pets) - 40} more")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @pet.command(name="remove", description="Remove one of your pets 🐾")
    @app_commands.describe(pet="Which one — mods can remove anyone's")
    async def pet_remove(self, interaction: discord.Interaction, pet: str) -> None:
        if interaction.guild is None:
            return await interaction.response.send_message(
                "⚠️ This only works in a server.", ephemeral=True
            )

        record = await asyncio.to_thread(pet_registry.get_pet, interaction.guild.id, pet)
        if record is None:
            record = await asyncio.to_thread(
                pet_registry.find_by_name, interaction.guild.id, pet, interaction.user.id
            )
        if record is None:
            return await interaction.response.send_message(
                "❌ I don't have a pet by that name.", ephemeral=True
            )

        if not self._may_manage(interaction.user, record):
            return await interaction.response.send_message(
                "❌ That's not your pet.", ephemeral=True
            )

        try:
            await asyncio.to_thread(pet_registry.remove_pet, interaction.guild.id, record.pet_id)
        except pet_registry.PetError as e:
            return await interaction.response.send_message(f"❌ {e}", ephemeral=True)

        await interaction.response.send_message(
            f"🗑️ **{record.name}** has been removed.", ephemeral=True
        )
        self._schedule_repost()   # the panel's count just changed

    @pet_remove.autocomplete("pet")
    async def _remove_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Own pets only, unless you're a mod — you can't remove what you can't pick."""
        if interaction.guild is None:
            return []
        pets = await asyncio.to_thread(pet_registry.all_pets, interaction.guild.id)
        if not _is_mod(interaction.user):
            pets = [p for p in pets if p.owner_id == interaction.user.id]

        needle = current.strip().casefold()
        out: list[app_commands.Choice[str]] = []
        for p in pets:
            if needle and needle not in p.name.casefold():
                continue
            owner = interaction.guild.get_member(p.owner_id)
            who = owner.display_name if owner else "?"
            out.append(app_commands.Choice(name=f"{p.name} — {who}'s"[:100], value=p.pet_id))
            if len(out) == 25:
                break
        return out

    # ── cards in the channel ──────────────────────────────────────────────────

    async def _pet_card(
        self, guild: discord.Guild, record: pet_registry.Pet, *, large: bool,
    ) -> tuple[discord.Embed, discord.File | None]:
        """One pet's public card: who they are, whose they are, and their photo."""
        embed = discord.Embed(
            title=f"🐾 {record.name}",
            description=f"{self._owner_name(guild, record)}'s",
            colour=EMBED_COLOUR,
        )
        pet_profile.apply(embed, record)
        # A pet whose owner never filled anything in would be a name and a photo
        # and nothing else — which reads as broken rather than as empty.
        if not record.has_profile:
            embed.add_field(
                name="No bio yet",
                value="Their owner can add one from 🐾 **Manage my pets** → ✏️ Edit bio.",
                inline=False,
            )

        file = self._thumb(record)
        if file is not None:
            if large:
                embed.set_image(url="attachment://pet.png")
            else:
                embed.set_thumbnail(url="attachment://pet.png")
        return embed, file

    async def post_bio(self, interaction: discord.Interaction, pet_id: str) -> None:
        """Put the dex entry you're looking at into the channel, for everyone.

        The dex is ephemeral, so a pet you want to show somebody is otherwise
        stuck behind your own private message. The dex stays open behind it.
        """
        guild = interaction.guild
        if guild is None:
            return
        if self._too_fast(interaction.user.id):
            return await self._deny(interaction, "⏳ Slow down.")

        record = await asyncio.to_thread(pet_registry.get_pet, guild.id, pet_id)
        if record is None:
            return await self._deny(interaction, "❌ That pet isn't registered any more.")

        embed, file = await self._pet_card(guild, record, large=True)
        # It arrives in the channel unprompted, so say who put it there.
        embed.set_footer(text=f"shown by {interaction.user.display_name}")

        view = discord.ui.View(timeout=None)
        view.add_item(DexButton(0))
        await interaction.response.send_message(
            embed=embed, view=view, file=file or discord.utils.MISSING
        )
        self._after_post()

    async def send_about(self, interaction: discord.Interaction, pet_id: str) -> None:
        if interaction.guild is None:
            return
        if self._too_fast(interaction.user.id):
            return await self._deny(interaction, "⏳ Slow down.")

        record = await self._resolve(interaction.guild, pet_id)
        if record is None:
            return await self._deny(interaction, "❌ That pet isn't registered any more.")

        embed, file = await self._pet_card(interaction.guild, record, large=False)
        view = discord.ui.View(timeout=None)
        view.add_item(DexButton(0))
        await interaction.response.send_message(
            embed=embed, view=view, file=file or discord.utils.MISSING
        )
        self._after_post()

    # ──────────────────────────────────────────────────────────
    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    f"⏳ Slow down. Try again in {error.retry_after:.1f}s.", ephemeral=True
                )
            return
        if isinstance(error, app_commands.CheckFailure):
            if not interaction.response.is_done():
                await interaction.response.send_message(f"🚫 {error}", ephemeral=True)
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    try:
        bot.add_dynamic_items(AboutButton, DexButton)
    except Exception:
        # A reload re-registers the same templates; the first registration stands.
        log.debug("[pets] dynamic items already registered", exc_info=True)

    cog = PetCare(bot)
    await bot.add_cog(cog)

    # Answers clicks on a panel this process did not post — see PetPanelView.
    bot.add_view(PetPanelView(cog))

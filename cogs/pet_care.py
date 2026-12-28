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
themselves — the dex, the bios, the photos. `pet_treats.json` and
`pet_nudge.json` are left on the volume untouched: nothing reads them, and
deleting months of somebody's feeding history to tidy up is not worth being
wrong about.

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

from common import ids
from petcare import pet_profile, pet_registry, storage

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

SELECT_LIMIT = 25        # Discord's hard cap on select options
DEX_INDEX_PAGE = 20      # dex entries per index screen
VIEW_TIMEOUT = 600

EMBED_COLOUR = discord.Colour(0xE0708A)
COLOUR_NEW = discord.Colour(0x76C58C)      # soft green — somebody new arrived


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _rooms(ids: frozenset[int]) -> str:
    return " or ".join(f"<#{cid}>" for cid in sorted(ids))


# ──────────────────────────────────────────────────────────────
# Who may do what
# ──────────────────────────────────────────────────────────────
def _is_mod(user: discord.abc.User) -> bool:
    """Who may take somebody else's pet down. Matches the rest of the bot."""
    return isinstance(user, discord.Member) and user.guild_permissions.manage_messages


def _is_admin(user: discord.abc.User) -> bool:
    """Stricter: who may repost the panel by hand."""
    if not isinstance(user, discord.Member):
        return False
    perms = user.guild_permissions
    return perms.administrator or perms.manage_guild


def admin_only():
    def check(interaction: discord.Interaction) -> bool:
        if _is_admin(interaction.user):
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
# Buttons on old public posts
# ──────────────────────────────────────────────────────────────
# Dynamic items, because the messages they sit on outlive the process: a plain
# button on a months-old post answers "this interaction failed" after a deploy.
class AboutButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"petcare:about:(?P<pet_id>[0-9a-f]{1,32})",
):
    """Rode on every feed post. Nothing posts one any more; the ones already in
    the channel still open the pet's card."""

    def __init__(self, pet_id: str, label: str) -> None:
        self.pet_id = pet_id
        super().__init__(
            discord.ui.Button(
                label=label[:80],
                style=discord.ButtonStyle.secondary,
                custom_id=f"petcare:about:{pet_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[override]
        return cls(match["pet_id"], item.label or "🐾 About")

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("PetCare")
        if isinstance(cog, PetCare):
            await cog.send_about(interaction, self.pet_id)


class DexButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"petcare:dex:(?P<page>\d{1,4})",
):
    """Opens the pet dex. Sits under every card shown to the channel."""

    def __init__(self, page: int = 0) -> None:
        self.page = page
        super().__init__(
            discord.ui.Button(
                label="📖 Pet dex",
                style=discord.ButtonStyle.secondary,
                custom_id=f"petcare:dex:{page}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match, /):  # type: ignore[override]
        return cls(int(match["page"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = interaction.client.get_cog("PetCare")
        if isinstance(cog, PetCare):
            await cog.open_dex(interaction, self.page)


# ──────────────────────────────────────────────────────────────
# The dex
# ──────────────────────────────────────────────────────────────
DexRow = tuple[int, pet_registry.Pet, str]


def _jump_options(entries: list[DexRow], around: int) -> list[discord.SelectOption]:
    """Up to 25 dex entries for a jump menu, windowed around the current one.

    A select caps at 25. Rather than only ever offering the first 25, the window
    slides with you, so page 40 of a large dex can still reach its neighbours.
    """
    if len(entries) > SELECT_LIMIT:
        start = max(0, min(around - SELECT_LIMIT // 2, len(entries) - SELECT_LIMIT))
        entries = entries[start:start + SELECT_LIMIT]
    return [
        discord.SelectOption(
            label=f"#{n:03d} · {pet.name}"[:100],
            value=str(n - 1),
            description=f"{who}'s"[:100],
            default=(n - 1) == around,
        )
        for n, pet, who in entries
    ]


class DexView(discord.ui.View):
    """One pet per page: arrows, a jump menu, the album, and a way to show it."""

    def __init__(
        self, cog: "PetCare", page: int, total: int,
        pet: pet_registry.Pet, entries: list[DexRow],
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.page = page
        self.pet_id = pet.pet_id

        prev = discord.ui.Button(
            label="◀", style=discord.ButtonStyle.secondary, row=0, disabled=page == 0
        )
        prev.callback = self._prev
        self.add_item(prev)

        nxt = discord.ui.Button(
            label="▶", style=discord.ButtonStyle.secondary, row=0,
            disabled=page >= total - 1,
        )
        nxt.callback = self._next
        self.add_item(nxt)

        jump = discord.ui.Select(
            placeholder="Jump to…", row=1, options=_jump_options(entries, page)
        )
        jump.callback = self._jump
        self.add_item(jump)

        album = discord.ui.Button(
            label=f"📷 Album ({len(pet.album)})",
            style=discord.ButtonStyle.primary, row=2,
        )
        album.callback = self._album
        self.add_item(album)

        # The dex is private, so this is the only way a pet you are looking at
        # reaches anybody else.
        show = discord.ui.Button(
            label="📢 Show everyone", style=discord.ButtonStyle.primary, row=2
        )
        show.callback = self._show
        self.add_item(show)

        index = discord.ui.Button(
            label="📋 All pets", style=discord.ButtonStyle.secondary, row=2
        )
        index.callback = self._index
        self.add_item(index)

    async def _prev(self, interaction: discord.Interaction) -> None:
        await self.cog.open_dex(interaction, self.page - 1, edit=True)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self.cog.open_dex(interaction, self.page + 1, edit=True)

    async def _album(self, interaction: discord.Interaction) -> None:
        await self.cog.open_album(interaction, self.pet_id, 0, back=("dex", self.page))

    async def _show(self, interaction: discord.Interaction) -> None:
        await self.cog.post_bio(interaction, self.pet_id)

    async def _index(self, interaction: discord.Interaction) -> None:
        await self.cog.open_dex_index(interaction, self.page // DEX_INDEX_PAGE)

    async def _jump(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            return await interaction.response.defer()
        await self.cog.open_dex(interaction, int(values[0]), edit=True)


class DexIndexView(discord.ui.View):
    """The whole dex on one screen — the fastest way to find anything in it."""

    def __init__(
        self, cog: "PetCare", entries: list[DexRow], page: int, pages: int,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.page = page

        open_sel = discord.ui.Select(
            placeholder="Open an entry…",
            row=0,
            options=_jump_options(entries, entries[0][0] - 1 if entries else 0),
        )
        open_sel.callback = self._open
        self.add_item(open_sel)

        if pages > 1:
            prev = discord.ui.Button(
                label="◀", style=discord.ButtonStyle.secondary, row=1, disabled=page == 0
            )
            prev.callback = self._prev
            self.add_item(prev)

            nxt = discord.ui.Button(
                label="▶", style=discord.ButtonStyle.secondary, row=1,
                disabled=page >= pages - 1,
            )
            nxt.callback = self._next
            self.add_item(nxt)

    async def _open(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            return await interaction.response.defer()
        await self.cog.open_dex(interaction, int(values[0]), edit=True)

    async def _prev(self, interaction: discord.Interaction) -> None:
        await self.cog.open_dex_index(interaction, self.page - 1)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self.cog.open_dex_index(interaction, self.page + 1)


# ──────────────────────────────────────────────────────────────
# The album
# ──────────────────────────────────────────────────────────────
# Where an album's Back button goes: ("dex", page) or ("manage", pet_id).
Back = tuple[str, Any]


class AlbumView(discord.ui.View):
    """One photo at a time, with the owner's two buttons when they're looking."""

    def __init__(
        self, cog: "PetCare", pet: pet_registry.Pet, index: int, back: Back,
        *, curate: bool, confirming: bool = False,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.pet_id = pet.pet_id
        self.index = index
        self.back = back
        total = len(pet.album)

        if confirming:
            yes = discord.ui.Button(
                label="Yes, remove this photo", style=discord.ButtonStyle.danger, row=0
            )
            yes.callback = self._remove
            self.add_item(yes)
            no = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=0)
            no.callback = self._stay
            self.add_item(no)
            return

        if total > 1:
            prev = discord.ui.Button(
                label="◀", style=discord.ButtonStyle.secondary, row=0, disabled=index == 0
            )
            prev.callback = self._prev
            self.add_item(prev)
            nxt = discord.ui.Button(
                label="▶", style=discord.ButtonStyle.secondary, row=0,
                disabled=index >= total - 1,
            )
            nxt.callback = self._next
            self.add_item(nxt)

        if curate and total:
            main = discord.ui.Button(
                label="⭐ Make main photo", style=discord.ButtonStyle.primary, row=1
            )
            main.callback = self._main
            self.add_item(main)
            remove = discord.ui.Button(
                label="🗑️ Remove", style=discord.ButtonStyle.danger, row=1
            )
            remove.callback = self._ask
            self.add_item(remove)

        back_btn = discord.ui.Button(
            label="◀ Back", style=discord.ButtonStyle.secondary, row=2
        )
        back_btn.callback = self._back
        self.add_item(back_btn)

    async def _prev(self, interaction: discord.Interaction) -> None:
        await self.cog.open_album(interaction, self.pet_id, self.index - 1, self.back)

    async def _next(self, interaction: discord.Interaction) -> None:
        await self.cog.open_album(interaction, self.pet_id, self.index + 1, self.back)

    async def _stay(self, interaction: discord.Interaction) -> None:
        await self.cog.open_album(interaction, self.pet_id, self.index, self.back)

    async def _ask(self, interaction: discord.Interaction) -> None:
        await self.cog.open_album(
            interaction, self.pet_id, self.index, self.back, confirming=True
        )

    async def _remove(self, interaction: discord.Interaction) -> None:
        await self.cog.album_remove(interaction, self.pet_id, self.index, self.back)

    async def _main(self, interaction: discord.Interaction) -> None:
        await self.cog.album_main(interaction, self.pet_id, self.index, self.back)

    async def _back(self, interaction: discord.Interaction) -> None:
        kind, where = self.back
        if kind == "manage":
            await self.cog.show_manage_pet(interaction, where)
        else:
            await self.cog.open_dex(interaction, int(where), edit=True)


# ──────────────────────────────────────────────────────────────
# Your own pets
# ──────────────────────────────────────────────────────────────
class ManageListView(discord.ui.View):
    """Your own pets, and nobody else's."""

    def __init__(self, cog: "PetCare", pets: list[pet_registry.Pet]) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog

        select = discord.ui.Select(
            placeholder="Which of yours?",
            row=0,
            options=[
                discord.SelectOption(
                    label=pet.name[:100],
                    value=pet.pet_id,
                    description=(pet.species or None) and pet.species[:100],
                )
                for pet in pets[:SELECT_LIMIT]
            ] or [discord.SelectOption(label="—", value="none")],
            disabled=not pets,
        )
        select.callback = self._pick
        self.add_item(select)

    async def _pick(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values or values[0] == "none":
            return await interaction.response.defer()
        await self.cog.show_manage_pet(interaction, values[0])


class ManagePetView(discord.ui.View):
    """One of your pets, with the destructive thing behind a confirmation.

    Rename and Change photo used to be buttons of their own. Both are in ✏️ Edit
    bio now, which asks for everything about the pet over its numbered steps.
    """

    def __init__(self, cog: "PetCare", pet_id: str, confirming: bool = False) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.pet_id = pet_id

        if confirming:
            yes = discord.ui.Button(label="Yes, remove them", style=discord.ButtonStyle.danger)
            yes.callback = self._confirm
            self.add_item(yes)

            no = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
            no.callback = self._cancel
            self.add_item(no)
            return

        edit = discord.ui.Button(label="✏️ Edit bio", style=discord.ButtonStyle.primary)
        edit.callback = self._edit
        self.add_item(edit)

        album = discord.ui.Button(label="📷 Album", style=discord.ButtonStyle.primary)
        album.callback = self._album
        self.add_item(album)

        remove = discord.ui.Button(label="🗑️ Remove", style=discord.ButtonStyle.danger)
        remove.callback = self._ask
        self.add_item(remove)

        back = discord.ui.Button(label="◀ My pets", style=discord.ButtonStyle.secondary)
        back.callback = self._back
        self.add_item(back)

    async def _edit(self, interaction: discord.Interaction) -> None:
        await self.cog.open_editor(interaction, self.pet_id)

    async def _album(self, interaction: discord.Interaction) -> None:
        await self.cog.open_album(interaction, self.pet_id, 0, back=("manage", self.pet_id))

    async def _ask(self, interaction: discord.Interaction) -> None:
        await self.cog.show_manage_pet(interaction, self.pet_id, confirming=True)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await self.cog.show_manage_pet(interaction, self.pet_id)

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await self.cog.remove_pet(interaction, self.pet_id)

    async def _back(self, interaction: discord.Interaction) -> None:
        await self.cog.open_manage(interaction, edit=True)


# ──────────────────────────────────────────────────────────────
# Adding and editing
# ──────────────────────────────────────────────────────────────
class PetFormModal(discord.ui.Modal):
    """Step 1, for adding a pet and for editing one.

    Photo, name, and `pet_profile.FIRST` (what they are, born, personality) —
    five components, which is Discord's cap. The rest of the bio is the later
    steps in `pet_profile.STEPS`, each opened by a button on the previous one's
    reply (`NextStepView`), since a modal cannot open another.

    Adding: the photo is required. Editing: everything arrives pre-filled and
    the photo is optional, because Discord cannot pre-fill an upload — leave it
    empty to keep the one they have. From the right-click, the photo is the one
    clicked on, so the upload box is left out altogether.
    """

    def __init__(
        self, cog: "PetCare", pet: pet_registry.Pet | None = None,
        *, attachment: discord.Attachment | None = None,
    ) -> None:
        super().__init__(
            title=(
                f"{'Edit ' + pet.name if pet else 'Add a pet'} — step 1 of "
                f"{len(pet_profile.STEPS)}"
            )[:45],
            timeout=VIEW_TIMEOUT,
        )
        self.cog = cog
        self.pet = pet
        self.attachment = attachment

        self.photo: discord.ui.FileUpload | None = None
        if attachment is None:
            self.photo = discord.ui.FileUpload(
                min_values=0 if pet else 1, max_values=1, required=pet is None,
            )
            self.add_item(discord.ui.Label(
                text="A new photo" if pet else "A photo of them",
                description=(
                    "Leave empty to keep the one they have." if pet
                    else "It also goes in their photo album."
                ),
                component=self.photo,
            ))

        self.pet_name = discord.ui.TextInput(
            max_length=pet_registry.MAX_NAME_LENGTH, required=True,
            default=pet.name if pet else None,
        )
        self.add_item(discord.ui.Label(text="Their name", component=self.pet_name))

        # Each box sits under a `Label` because the upload above has no caption
        # of its own, and a form mixing the two shapes is not something Discord
        # promises to render.
        self.boxes: list[tuple[str, discord.ui.TextInput]] = []
        for field in pet_profile.FIRST:
            current = None
            if pet is not None:
                current = (
                    field.prefill(pet) if field.prefill else getattr(pet, field.key)
                ) or None
            box = discord.ui.TextInput(
                placeholder=field.placeholder or None,
                max_length=field.cap,
                required=False,
                default=current,
                style=(
                    discord.TextStyle.paragraph if field.long
                    else discord.TextStyle.short
                ),
            )
            self.add_item(discord.ui.Label(text=field.label, component=box))
            self.boxes.append((field.key, box))

    async def _photo_bytes(self) -> bytes | None:
        """The upload or the right-clicked attachment, read. None when there is
        none; raises PetError with something to say when there is a bad one."""
        shot = self.attachment
        if shot is None and self.photo is not None and self.photo.values:
            shot = self.photo.values[0]
        if shot is None:
            return None
        if not (shot.content_type or "").startswith("image/"):
            raise pet_registry.PetError("That needs to be an image.")
        if shot.size > pet_registry.MAX_UPLOAD_BYTES:
            raise pet_registry.PetError(pet_registry.TOO_BIG)
        try:
            return await shot.read()
        except Exception as exc:
            log.exception("[pets] could not read the photo")
            raise pet_registry.PetError("I couldn't download that photo.") from exc

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if interaction.guild is None:
            return await interaction.followup.send(
                "⚠️ This only works in a server.", ephemeral=True
            )
        profile = {key: str(box.value or "").strip() for key, box in self.boxes}
        if self.pet is None:
            await self.cog.register_from_form(interaction, self, str(self.pet_name), profile)
        else:
            # Emptied rather than left alone: Personality opened holding the old
            # `traits` too, so what comes back is the whole answer, and a
            # leftover `traits` would print it twice.
            profile["traits"] = ""
            await self.cog.save_from_form(
                interaction, self, self.pet.pet_id, str(self.pet_name), profile
            )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.exception("[pets] the pet form failed", exc_info=error)
        await PetCare._deny(interaction, "❌ Something went wrong saving that.")


class AddPetModal(discord.ui.Modal):
    """Registration from `/pet add`, which already has the name and the photo.

    With those two in the command, all five boxes are free for the bio, so this
    asks the whole of it in one go and there is no step 2.
    """

    def __init__(self, cog: "PetCare", name: str, photo: discord.Attachment) -> None:
        super().__init__(title="Register this pet", timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.pet_name = name
        self.photo = photo

        self.boxes: list[tuple[str, discord.ui.TextInput]] = []
        for field in pet_profile.BIO:
            box = discord.ui.TextInput(
                label=field.label,
                placeholder=field.placeholder,
                max_length=field.cap,
                required=False,
                style=(
                    discord.TextStyle.paragraph if field.long else discord.TextStyle.short
                ),
            )
            self.add_item(box)
            self.boxes.append((field.key, box))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            # Read here rather than before the modal opened: a slash command has
            # to answer within three seconds and a modal *is* that answer, so
            # there is no room to download anything first. Attachment links stay
            # valid long enough for somebody to fill in a form.
            raw = await self.photo.read()
        except Exception:
            log.exception("[pets] could not read attachment")
            return await interaction.followup.send(
                "❌ I couldn't download that photo. Try `/pet add` again.",
                ephemeral=True,
            )
        profile = {key: str(box.value or "").strip() for key, box in self.boxes}
        await self.cog._register(interaction, self.pet_name, raw, profile, stepped=False)


class NextStepView(discord.ui.View):
    """The reply to one pop-up: the button that opens the next.

    Discord will not open a modal off another modal's submit, so this button is
    the only way from step to step. `step` is the index into
    `pet_profile.STEPS` it opens.
    """

    def __init__(self, cog: "PetCare", pet_id: str, step: int) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.pet_id = pet_id
        self.step = step

        what, _fields = pet_profile.STEPS[step]
        button = discord.ui.Button(
            label=f"➡️ Step {step + 1} of {len(pet_profile.STEPS)}: {what}"[:80],
            style=discord.ButtonStyle.success,
        )
        button.callback = self._open
        self.add_item(button)

    async def _open(self, interaction: discord.Interaction) -> None:
        await self.cog.open_step(interaction, self.pet_id, self.step)


def _step_saved(name: str, done: int) -> str:
    """What the reply to step `done` (1-based) says, before its Next button."""
    total = len(pet_profile.STEPS)
    if done >= total:
        return f"✅ **{name}**'s bio is complete."
    return (
        f"✅ Step {done} of {total} saved for **{name}**. "
        "Press the button for the next one — Discord can't open it by itself."
    )


def _next_view(cog: "PetCare", pet_id: str, done: int) -> Any:
    return NextStepView(cog, pet_id, done) if done < len(pet_profile.STEPS) else discord.utils.MISSING


# ──────────────────────────────────────────────────────────────
# The right-click
# ──────────────────────────────────────────────────────────────
NEW_PET = "__new__"


class PhotoPickView(discord.ui.View):
    """Which pet a right-clicked photo is for, or a new one."""

    def __init__(
        self, cog: "PetCare", pets: list[pet_registry.Pet],
        images: list[discord.Attachment], *, can_register: bool, names: dict[int, str],
        shows_owner: bool,
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT)
        self.cog = cog
        self.images = images

        room = SELECT_LIMIT - (1 if can_register else 0)
        options = [
            discord.SelectOption(
                label=pet.name[:100],
                value=pet.pet_id,
                emoji="🐾",
                description=(
                    (f"{names.get(pet.owner_id, 'someone who left')}'s · " if shows_owner else "")
                    + _plural(len(pet.album), "photo")
                )[:100],
            )
            for pet in pets[:room]
        ]
        if can_register:
            options.append(discord.SelectOption(
                label="Register a new pet from this photo", value=NEW_PET, emoji="➕",
            ))

        select = discord.ui.Select(placeholder="Whose album?", options=options)
        select.callback = self._pick
        self.add_item(select)

    async def _pick(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            return await interaction.response.defer()
        if values[0] == NEW_PET:
            return await interaction.response.send_modal(
                PetFormModal(self.cog, attachment=self.images[0])
            )
        await self.cog.add_photos(interaction, values[0], self.images, edit=True)


# ──────────────────────────────────────────────────────────────
# The panel
# ──────────────────────────────────────────────────────────────
class PetPanelView(discord.ui.View):
    """The panel's three buttons.

    `timeout=None` and fixed custom_ids, and an empty one is registered at
    `setup()`, so a panel left by the previous process still answers in the
    second or two before `_boot` replaces it.

    The custom_ids are the ones these buttons have always had, for the same
    reason. Feed, Play, Treat bag and Board were beside them until 2026-10-30.
    """

    def __init__(self, cog: "PetCare", pet_count: int = 0) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        # For the placement log, and nothing else.
        self.option_count = pet_count

    @discord.ui.button(
        label="📖 Pet dex", style=discord.ButtonStyle.primary, row=0,
        custom_id="petcare:panel:dex",
    )
    async def dex_btn(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        await self.cog.open_dex(interaction)

    @discord.ui.button(
        label="🐾 Manage my pets", style=discord.ButtonStyle.secondary, row=0,
        custom_id="petcare:panel:manage",
    )
    async def manage_btn(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        await self.cog.open_manage(interaction)

    @discord.ui.button(
        label="➕ Add a pet", style=discord.ButtonStyle.success, row=0,
        custom_id="petcare:panel:add",
    )
    async def add_btn(self, interaction: discord.Interaction, _b: discord.ui.Button) -> None:
        await self.cog.open_add_pet(interaction)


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

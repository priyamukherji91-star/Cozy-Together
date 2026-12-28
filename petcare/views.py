"""The pet system's screens: the dex, the albums, the forms and the panel's buttons.

Every one of them hands the work to the `PetCare` cog in `cogs/pet_care.py`.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord

from petcare import pet_profile, pet_registry

if TYPE_CHECKING:
    from cogs.pet_care import PetCare

log = logging.getLogger("cogs.pet_care")

SELECT_LIMIT = 25        # Discord's hard cap on select options
DEX_INDEX_PAGE = 20      # dex entries per index screen
VIEW_TIMEOUT = 600

EMBED_COLOUR = discord.Colour(0xE0708A)
COLOUR_NEW = discord.Colour(0x76C58C)      # soft green — somebody new arrived


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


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
        if cog is not None:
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
        if cog is not None:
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
        await self.cog._deny(interaction, "❌ Something went wrong saving that.")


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

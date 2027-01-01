# cogs/_site_pets.py
# -*- coding: utf-8 -*-
"""The Pets page of the admin panel: every pet, its bio and photos, and changing
them for somebody.

In Discord a bio is its owner's alone. Here staff can put a mistake right for
somebody, if the website says they may. The rules about the pets themselves stay
in `petcare.pet_registry`.
"""
from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from PIL import Image

from cogs import _site_server
from cogs._site import Oops, number
from common import ids, images, storage
from petcare import pet_profile
from petcare import pet_registry as registry

log = logging.getLogger("cozy.site")

KINDS = {"pet_add", "pet_edit", "pet_owner", "pet_photo_add", "pet_photo_remove", "pet_main", "pet_remove"}
WORDS = ("species", "born", "treat", "toy")
MOST_AT_ONCE = 10       # photos in one go, as the page sends them
EDGE = 900              # as large as the page shows one

# What the website already has a copy of. None until it has been asked.
held: Optional[set[str]] = None
# Would not become a picture. Not tried again until a restart.
_broken: set[str] = set()


# ── what the page shows ───────────────────────────────────────────────────────

def _face(pet: registry.Pet) -> str:
    """A name that changes with the picture, since the file's own name does not."""
    try:
        return f"{pet.pet_id}-{pet.path.stat().st_mtime_ns:x}"
    except OSError:
        return ""


def _photo(name: str) -> str:
    return Path(name).stem


def _added(pet: registry.Pet) -> int:
    try:
        return int(datetime.fromisoformat(pet.added).timestamp())
    except ValueError:
        return 0


def _dex() -> list[registry.Pet]:
    """In the order the dex in Discord numbers them."""
    return sorted(registry.all_pets(ids.GUILD_ID), key=lambda p: (p.added or "", p.name.casefold()))


def picture(guild: Any) -> Optional[dict[str, Any]]:
    have, out = held or set(), []
    pets = _dex()
    if storage.is_unreadable(registry.PETS_PATH):
        return None         # not "there are none", or the website would throw its photos away
    for n, pet in enumerate(pets, 1):
        owner, face = guild.get_member(pet.owner_id), _face(pet)
        out.append({
            "id": pet.pet_id, "n": n, "name": pet.name, "added": _added(pet),
            "owner": str(pet.owner_id), "here": owner is not None, "by": owner.display_name if owner else "",
            **{key: getattr(pet, key) for key in WORDS}, "like": pet_profile._about_prefill(pet),
            "face": face, "seen": face in have,
            "album": [{"id": _photo(name), "seen": _photo(name) in have} for name in pet.album],
        })
    return {
        "list": out, "most": registry.MAX_PETS_PER_OWNER, "photos": registry.MAX_ALBUM,
        "name": registry.MAX_NAME_LENGTH, "like": registry.PROFILE_FIELDS["known_for"],
        "words": {key: registry.PROFILE_FIELDS[key] for key in WORDS},
    }


# ── its pictures ──────────────────────────────────────────────────────────────

def _wanted() -> dict[str, Path]:
    """Every picture there is, faces first so that the list fills in soonest."""
    pets = _dex()
    out = {face: pet.path for pet in pets if (face := _face(pet))}
    out.update((_photo(name), registry.ALBUM_DIR / Path(name).name) for pet in pets for name in pet.album)
    return out


def _small(path: Path) -> bytes:
    with images.DECODE_LOCK, Image.open(path) as im:
        im = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
        im.thumbnail((EDGE, EDGE), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="WEBP", quality=80, method=4)
        return out.getvalue()


async def send_pictures(site: Any, most: int = 10) -> None:
    """Copies what the website is missing, a few each time, as everything else
    the page asks for waits behind them. It throws away by itself what is no
    longer listed."""
    global held
    wanted = await asyncio.to_thread(_wanted)
    if held is None:
        held = set((await site.ask("pet")).get("held", []))
    held &= wanted.keys()
    for name in [n for n in wanted if n not in held and n not in _broken][:most]:
        try:
            body = await asyncio.to_thread(_small, wanted[name])
        except Exception:
            log.warning("could not make a picture of %s", name, exc_info=True)
            _broken.add(name)
            continue
        await site.post("pet", params={"id": name}, data=body)
        held.add(name)


# ── what is asked for ─────────────────────────────────────────────────────────

def _find(job: dict[str, Any]) -> registry.Pet:
    pet = registry.get_pet(ids.GUILD_ID, str(job.get("pet", "")))
    if pet is None:
        raise Oops("That pet isn't there any more.")
    return pet


def _member(guild: Any, job: dict[str, Any]) -> Any:
    member = guild.get_member(number(job.get("who")))
    if member is None or member.bot:
        raise Oops("They aren't in the server any more.")
    return member


def _room(member: Any, name: str) -> None:
    """Said about them, where the registry would say "you"."""
    theirs = registry.pets_of(ids.GUILD_ID, member.id)
    if any(p.name.casefold() == " ".join(name.split()).casefold() for p in theirs):
        raise Oops(f"{member.display_name} already has a pet called {name}.")
    if len(theirs) >= registry.MAX_PETS_PER_OWNER:
        raise Oops(f"{member.display_name} already has {registry.MAX_PETS_PER_OWNER} pets, which is the most.")


def _values(job: dict[str, Any], was: str = "") -> dict[str, str]:
    out = {key: str(job.get(key, "")) for key in WORDS}
    like = str(job.get("like", "")).replace("\r\n", "\n").strip()
    # Two old boxes together can be longer than the one there is now. Left as
    # they are unless somebody changed them, so that saving a name cuts nothing.
    if like != was.strip():
        most = registry.PROFILE_FIELDS["known_for"]
        if len(like) > most:
            raise Oops(f"What they're like can be {most} characters at most. That's {len(like)}.")
        out.update(known_for=like, traits="")
    return out


def _edit(job: dict[str, Any]) -> str:
    pet, name = _find(job), " ".join(str(job.get("name", "")).split())
    clash = registry.find_by_name(ids.GUILD_ID, name, pet.owner_id)
    if clash is not None and clash.pet_id != pet.pet_id:
        raise Oops(f"Their owner already has a pet called {name}.")
    values = _values(job, pet_profile._about_prefill(pet))
    return f"{registry.save_profile(ids.GUILD_ID, pet.pet_id, values, new_name=name).name} is saved."


def _album(job: dict[str, Any]) -> str:
    pet, photo = _find(job), str(job.get("photo", ""))
    name = next((n for n in pet.album if _photo(n) == photo), "")
    if not name:
        raise Oops("That photo isn't in the album any more.")
    if job["kind"] == "pet_main":
        registry.face_from_album(ids.GUILD_ID, pet.pet_id, name)
        return f"{pet.name} has a new main photo."
    registry.remove_from_album(ids.GUILD_ID, pet.pet_id, name)
    return f"The photo is out of {pet.name}'s album."


async def _photos(site: Any, job: dict[str, Any]) -> list[bytes]:
    wanted = [p for p in str(job.get("files", "")).split(",") if p]
    if not 1 <= len(wanted) <= MOST_AT_ONCE or not all(_site_server.PICTURE_ID.fullmatch(p) for p in wanted):
        raise Oops(f"Pick 1 to {MOST_AT_ONCE} photos.")
    return [await site.fetch("attached", p) for p in wanted]


async def _add(guild: Any, site: Any, job: dict[str, Any]) -> str:
    member, name = _member(guild, job), str(job.get("name", ""))
    values = _values(job)           # first, since it is what can be refused
    await asyncio.to_thread(_room, member, name)
    raws = await _photos(site, job)
    pet = await asyncio.to_thread(registry.add_pet, ids.GUILD_ID, member.id, name, raws[0])
    # The pet is there from here on. What did not stick can be added again.
    short = ""
    try:
        if any(values.values()):
            await asyncio.to_thread(registry.save_profile, ids.GUILD_ID, pet.pet_id, values)
        await asyncio.to_thread(registry.add_to_album, ids.GUILD_ID, pet.pet_id, raws)
    except registry.PetError as exc:
        short = f" Not all of it was saved, though: {exc}"
    return f"{pet.name} is added for {member.display_name}.{short}"


async def do(bot: Any, guild: Any, site: Any, job: dict[str, Any]) -> str:
    kind, moved = job["kind"], False
    try:
        if kind == "pet_add":
            said, moved = await _add(guild, site, job), True
        elif kind == "pet_edit":
            said = await asyncio.to_thread(_edit, job)
        elif kind == "pet_owner":
            member, pet = _member(guild, job), await asyncio.to_thread(_find, job)
            if member.id == pet.owner_id:
                raise Oops(f"{pet.name} is already theirs.")
            await asyncio.to_thread(_room, member, pet.name)
            await asyncio.to_thread(registry.give_pet, ids.GUILD_ID, pet.pet_id, member.id)
            said = f"{pet.name} belongs to {member.display_name} now."
        elif kind == "pet_photo_add":
            pet = await asyncio.to_thread(_find, job)
            raws = await _photos(site, job)
            pet, added = await asyncio.to_thread(registry.add_to_album, ids.GUILD_ID, pet.pet_id, raws)
            said = f"{added} photo{'' if added == 1 else 's'} added to {pet.name}'s album."
            if added < len(raws):
                said += f" The album is full, so {len(raws) - added} didn't fit."
        elif kind == "pet_remove":
            pet = await asyncio.to_thread(_find, job)
            await asyncio.to_thread(registry.remove_pet, ids.GUILD_ID, pet.pet_id)
            said, moved = f"{pet.name} is removed.", True
        else:
            said = await asyncio.to_thread(_album, job)
    except registry.PetError as exc:
        raise Oops(str(exc)) from None
    cog = bot.get_cog("PetCare")
    if moved and cog is not None:
        cog._schedule_repost()      # the panel in Discord says how many there are
    return said

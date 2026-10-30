# Pets — Guide

Register your own pets with a photo and a bio, browse everyone else's in the
dex, and keep a photo album for each of them.

Everything lives in <#1537820996390883440>, the pet channel.

There's no feeding any more. Treats, plays, the board and the evening "my bowl
is empty" post went on 2026-10-30. What people actually used was the pets
themselves, so that's what's left: the dex, the bios and the photos.

---

## The panel

The pet system is **one message**, and the bot keeps it as the **last message in
the pet channel** so you never have to scroll back for it. Talk in the channel
and it moves down to meet you.

Three buttons:

| Button | What it does |
| --- | --- |
| 📖 **Pet dex** | Every pet, one per page, with their bio and album. |
| 🐾 **Manage my pets** | Your own pets only: edit, album, remove. |
| ➕ **Add a pet** | Registers one: photo, name and bio. |

Everything the panel opens is **private to you**, except 📢 **Show everyone**,
which puts a pet's card in the channel.

---

## Registering a pet

**1. ➕ Add a pet**, the button on the panel.

**Two steps.** Discord caps a pop-up at five boxes, and a pet has seven things
to fill in, so registering takes two pop-ups.

- **Step 1 of 2**: the **photo**, the **name**, **what they are**, **born**
  and **personality**. Submitting it registers the pet.
- **Step 2 of 2**: press **➡️ Step 2 of 2: favourite treat & toy** on the reply.
  Discord can't open the second pop-up by itself, so the button has to be
  pressed.

Every bio box is optional. Leave any of them blank and fill them in later.

**2. `/pet add`**: the same thing as a command, in the pet channel. Give it
`name` and `photo`, and it asks the whole bio on one form.

**3. Right-click a photo you posted** → **Apps** → **Pet photo** → *Register
a new pet from this photo*. Works in **<#1427657614061207724>** and in the pet
channel. Only offered on **your own** messages.

Every new pet gets a one-line welcome in the pet channel.

### The rules

| Limit | Value |
| --- | --- |
| Pets per member | 6 |
| Name length | 24 characters |
| Duplicate names | Not allowed for the same owner |
| Photo size | Under 32 MB |
| Photo type | An actual image — PNG or JPEG |

Two different people **can** both have a pet called Mochi. You just can't have
two of your own.

### The main photo

**The registration photo is the pet's face**: its picture in the dex, on its
card, and on the `/shippet` card. It's cropped to a **square** at 256×256,
aimed at the busiest part of the picture so a tall portrait keeps the head.
The same photo also starts their album.

Change it from ✏️ **Edit bio** (upload a new one in step 1, or leave the box
empty to keep the old one), or from the album with ⭐ **Make main photo**.

---

## The profile

| Field | Step |
| --- | --- |
| **What are they?** | 1 |
| **Born**: a year is enough, "2019" renders as *2019 · about 7* | 1 |
| **Personality**: free text, several lines if you want | 1 |
| **Favourite treat** | 2 |
| **Favourite toy** | 2 |

Edit it from 🐾 **Manage my pets** → ✏️ **Edit bio**. It opens step 1 with
everything filled in, the name included, and walks every step again. **Only the
owner** can edit a bio or rename a pet, not mods.

---

## Photo albums

Every pet has an album of up to **25 photos**.

- **Adding**: right-click a photo in <#1427657614061207724> or the pet channel →
  **Apps** → **Pet photo**. Every image on that message goes in. If you have
  more than one pet it asks which. **Any photo works, whoever posted it**: a
  friend's picture of your cat is still your cat. It only ever goes into
  **your own** pets' albums.
- **Looking**: 📷 **Album** in the dex or in Manage my pets. One photo at a
  time, full size, with ◀ ▶.
- **Tidying**: the owner can ⭐ **Make main photo** or 🗑️ **Remove** a photo.

The server owner can add to, and tidy, anybody's album.

Photos are copied and stored by the bot, so deleting the original message
doesn't break anything.

---

## The pet dex

📖 **Pet dex** is the catalogue. One pet per page, **numbered by registration
date** so the numbers never shift when somebody new signs up.

- **◀ ▶** to walk, **Jump to…** to skip, **📋 All pets** for the whole index.
- 📷 **Album** opens their photos.
- 📢 **Show everyone** posts their card in the channel with the photo full
  width, signed *shown by* you.

---

## Managing your pets

🐾 **Manage my pets** lists **only your own**. Pick one and you get:

- ✏️ **Edit bio**: everything, photo and name included, over the two steps.
- 📷 **Album**: their photos.
- 🗑️ **Remove**: behind a confirmation. Deletes the photo, the album and the
  bio.

`/pet remove` does the same as a command, and mods (**Manage Messages**) can
use it on anyone's pet, since taking a photo down is moderation. `/pet list`
shows every pet in the server, privately.

---

## Shipping pets

**`/shippet`** pairs a pet with someone and gives them a compatibility score,
using the same card as `/ship`. It **only works in <#1436115021066408016>**.

- `pet`: the pet. Required.
- `partner`: **optional.** Leave it empty to ship the pet with *you*.
  Otherwise pick from the list, which has **both** pets (🐾) and members (👤).

Scores are **deterministic per day**: the same pairing gives the same number
all day, in either order, and rerolls at midnight.

---

## Admin reference

| Setting | Value |
| --- | --- |
| Pet channel (panel, `/pet add`) | `1537820996390883440` |
| Pet photos channel (right-click only) | `1427657614061207724` |
| May add to any album | `1130859582407847977` |
| Pets per owner | 6 |
| Photos per album | 25 |
| Name limit | 24 characters |

**`/petpanel`**: admins only (Administrator or Manage Server). Posts a fresh
panel and sweeps up any strays. Needed after purging the channel.

Code lives in `cogs/pet_care.py`, the register and albums in
`petcare/pet_registry.py`, the profile and its steps in
`petcare/pet_profile.py`, and photo cropping in `petcare/storage.py`.
`python scripts/check_pets.py` presses every screen against stubs. State is
written to `$DATA_DIR` (the Railway volume): `pets.json`, `pet_panel.json`, one
PNG per pet in `pets/`, and album photos in `pets/album/`. The old
`pet_treats.json` and `pet_nudge.json` are left there untouched.

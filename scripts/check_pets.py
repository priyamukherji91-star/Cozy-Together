"""Press every button in `pet_care` against stubs and report anything that raises.

Importing a module says
nothing about a screen that is only built when somebody clicks. This walks the
interaction paths — the panel, the dex, the album, the manage screens, both
pop-ups, the right-click — with a stub guild and a stub interaction, against a
real `pet_registry` in a scratch directory, and fails on the first thing that
throws. Every view and modal handed to Discord is serialised the way Discord
receives it, so a bad row or an over-full modal fails here too.

It exists because of a real one. `_place_panel` logged `view.max_pick`, an
attribute deleted along with the panel's old dropdown; the module imported
cleanly, CI was green, and the panel then failed to post on boot in production
with `AttributeError`. Nothing that reads the source at rest would have caught
it, because that line only runs once a panel is actually placed.

It came over from Wonderland Mayhem's bot with the pet system it checks.

    python scripts/check_pets.py

Run it against `requirements.txt` rather than whatever is installed — a local
discord.py older than the pin will happily build views that production cannot.
"""
import asyncio
import io
import os
import pathlib
import sys
import tempfile
import traceback

# A scratch state directory, so a run never reads or writes the real pets.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="check-pets-")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import discord  # noqa: E402
from PIL import Image  # noqa: E402

from cogs import pet_care as P  # noqa: E402
from petcare import pet_profile, pet_registry  # noqa: E402
from petcare import views as petcare_views  # noqa: E402

G = 1
OWNER = P.OWNER_USER_ID
NAMES = {11: "Sam", 22: "Lea", OWNER: "Owner"}
fails = []


def png(colour=(200, 120, 60), size=(640, 480)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, colour).save(buf, format="PNG")
    return buf.getvalue()


class Member:
    bot = False

    def __init__(self, uid=11):
        self.id, self.display_name = uid, NAMES.get(uid, "someone")
        self.mention = f"@{self.display_name}"


class Attachment:
    def __init__(self, raw=None, content_type="image/png"):
        self.raw = raw or png()
        self.content_type, self.size = content_type, len(self.raw)

    async def read(self):
        return self.raw


class Msg:
    id = 999

    def __init__(self, author=11, attachments=()):
        self.embeds, self.components, self.pinned = [], [], False
        self.author = Member(author)
        self.attachments = list(attachments)

    async def edit(self, **k): return self
    async def delete(self): pass


class Channel:
    id, name = P.PET_CARE_CHANNEL_ID, "pets"

    def __init__(self, cid=None):
        self.guild = Guild()
        if cid is not None:
            self.id = cid
    async def send(self, *a, **k): return Msg()
    async def fetch_message(self, mid): return Msg()
    def history(self, **k):
        async def gen():
            if False:
                yield None
        return gen()


class Guild:
    id, name, icon, emojis = G, "Cozy Together", None, []

    def get_member(self, uid): return Member(uid)
    def get_channel(self, cid): return Channel()


def _serialise(view=None, modal=None):
    """What Discord would be sent. Raises where Discord would refuse."""
    if view is not None and view is not discord.utils.MISSING:
        view.to_components()
    if modal is not None:
        modal.to_dict()


class Resp:
    def __init__(self, inter): self._done, self.inter = False, inter
    def is_done(self): return self._done

    async def send_message(self, *a, view=None, **k):
        self._done = True
        _serialise(view)
        self.inter.said.append(a[0] if a else k.get("content"))
        self.inter.views.append(view)

    async def edit_message(self, *a, view=None, **k):
        self._done = True
        _serialise(view)
        self.inter.said.append(k.get("content"))
        self.inter.views.append(view)
        self.inter.embeds.append(k.get("embed"))

    async def defer(self, *a, **k): self._done = True

    async def send_modal(self, modal):
        self._done = True
        _serialise(modal=modal)
        self.inter.modals.append(modal)


class Followup:
    def __init__(self, inter): self.inter = inter

    async def send(self, *a, view=None, **k):
        _serialise(view)
        self.inter.said.append(a[0] if a else k.get("content"))
        self.inter.views.append(view)
        return Msg()


class Inter:
    def __init__(self, uid=11, channel=None):
        self.guild, self.user = Guild(), Member(uid)
        self.channel = channel or Channel()
        self.said, self.views, self.modals, self.embeds = [], [], [], []
        self.response, self.followup, self.message = Resp(self), Followup(self), Msg()
        self.data = {}

    async def edit_original_response(self, **k):
        self.said.append(k.get("content"))


async def _expect(condition, complaint):
    """Turn a plain assertion into something `press` can await."""
    if not condition:
        raise AssertionError(complaint)


async def press(label, coro):
    try:
        await coro
        print(f"  ok    {label}")
    except Exception as e:
        fails.append(label)
        print(f"  FAIL  {label}: {type(e).__name__}: {e}")
        traceback.print_exc(limit=3)


def fill(modal, **values):
    """Type into a modal's text boxes, the way a member submitting it would."""
    modal.pet_name._value = values.pop("name")
    for key, box in modal.boxes:
        box._value = values.get(key, "")


async def post_and_count(coro, moved):
    before = len(moved)
    await coro
    if len(moved) == before:
        raise AssertionError("the card went up and the panel stayed above it")


async def walk_steps(reply, pet_id, typed):
    """Press each reply's Next button and fill its pop-up, to the last step.

    `typed` is {field key: value}. Returns how many pop-ups were filled, and
    fails if a step is missing its button or the last reply still offers one.
    """
    filled = 1
    for step in range(1, len(pet_profile.STEPS)):
        nxt = next((v for v in reply.views if isinstance(v, petcare_views.NextStepView)), None)
        if nxt is None or nxt.step != step:
            raise AssertionError(f"no button to step {step + 1} on {reply.said[-1]!r}")
        opened = Inter(reply.user.id)
        await nxt.children[0].callback(opened)
        modal = opened.modals[0]
        for key, box in modal._inputs:
            box._value = typed.get(key, "")
        reply = Inter(reply.user.id)
        await modal.on_submit(reply)
        filled += 1
    if any(isinstance(v, petcare_views.NextStepView) for v in reply.views):
        raise AssertionError("the last step still offers a next one")
    if "complete" not in (reply.said[-1] or ""):
        raise AssertionError(f"the last step said {reply.said[-1]!r}")
    return filled


class Tree:
    def add_command(self, *a, **k): pass
    def remove_command(self, *a, **k): pass


class Bot:
    tree = Tree()
    user = None

    def get_channel(self, cid): return Channel()
    def get_guild(self, gid): return Guild()


async def main():
    cog = P.PetCare(Bot())
    cog._schedule_repost = lambda: None
    g = Guild()

    print("the panel")
    await press("_build_panel (empty)", cog._build_panel(g))
    await press("_place_panel  (the one that broke)", cog._place_panel(Channel()))
    i = Inter()
    await press("➕ Add a pet opens its pop-up", petcare_views.PetPanelView(cog).add_btn.callback(i))
    await press("the panel's view serialises", _expect(
        petcare_views.PetPanelView(cog).to_components() is not None, "no components"))
    await press("nothing to show yet", cog.open_dex(Inter()))
    await press("nothing to manage yet", cog.open_manage(Inter()))

    print("\nadding a pet (two pop-ups)")
    form = petcare_views.PetFormModal(cog, attachment=Attachment())
    fill(form, name="Mochi", species="cat", born="2019", known_for="screams at 4am")
    i = Inter()
    await press("first pop-up registers them", form.on_submit(i))
    mochi = pet_registry.find_by_name(G, "Mochi")
    await press("…with the bio from the first pop-up", _expect(
        mochi is not None and mochi.species == "cat" and mochi.known_for == "screams at 4am",
        f"saved {mochi}"))
    await press("…and the photo in their album", _expect(
        mochi is not None and len(mochi.album) == 1, "the album is empty"))
    await press("…and every later step, by its button, to the end",
                walk_steps(i, mochi.pet_id, {"treat": "fishcake", "toy": "a shoelace"}))
    mochi = pet_registry.get_pet(G, mochi.pet_id)
    await press("…favourite treat and toy are on the bio", _expect(
        mochi.treat == "fishcake" and mochi.toy == "a shoelace", f"saved {mochi}"))
    bare = petcare_views.PetFormModal(cog)      # the panel's version: an empty upload box
    fill(bare, name="Ghost")
    i = Inter()
    await press("a pop-up with no photo is refused, not raised", bare.on_submit(i))
    await press("…in words, and nobody is registered", _expect(
        "photo" in (i.said[-1] or "") and pet_registry.find_by_name(G, "Ghost") is None,
        f"said {i.said}"))

    i = Inter(22)
    slash = petcare_views.AddPetModal(cog, "Pickle", Attachment(png((90, 90, 10))))
    for key, box in slash.boxes:
        box._value = {"species": "rabbit", "treat": "parsley"}.get(key, "")
    await press("/pet add's pop-up registers them", slash.on_submit(i))
    pickle = pet_registry.find_by_name(G, "Pickle")
    await press("…with the whole bio, the album, and no step 2", _expect(
        pickle is not None and pickle.treat == "parsley" and len(pickle.album) == 1
        and not any(isinstance(v, petcare_views.NextStepView) for v in i.views),
        f"saved {pickle}, said {i.said}"))
    i = Inter(11)
    await press("/pet remove refuses somebody else's pet",
                P.PetCare.pet_remove.callback(cog, i, pickle.pet_id))
    await press("…and Pickle is still here", _expect(
        pet_registry.get_pet(G, pickle.pet_id) is not None, f"said {i.said}"))
    await press("/pet remove takes their own",
                P.PetCare.pet_remove.callback(cog, Inter(22), pickle.pet_id))
    await press("/pet list", P.PetCare.pet_list.callback(cog, Inter()))

    # A second pet for Sam, one for Lea.
    pet_registry.add_pet(G, 11, "Donny", png((40, 90, 200)))
    pet_registry.add_pet(G, 22, "Braylee", png((20, 160, 60)))
    donny = pet_registry.find_by_name(G, "Donny")
    braylee = pet_registry.find_by_name(G, "Braylee")

    print("\nediting")
    i = Inter()
    await press("✏️ Edit bio opens pre-filled", cog.open_editor(i, mochi.pet_id))
    edit = i.modals[0]
    await press("…with the name in it", _expect(
        str(edit.pet_name.default) == "Mochi", f"opened with {edit.pet_name.default!r}"))
    fill(edit, name="Mochi Prime", species="cat", born="2019", known_for="smug")
    i = Inter()
    await press("edit saves", edit.on_submit(i))
    await press("…renamed, and the treat survives the first pop-up", _expect(
        pet_registry.get_pet(G, mochi.pet_id).name == "Mochi Prime"
        and pet_registry.get_pet(G, mochi.pet_id).treat == "fishcake",
        "the first pop-up wiped the second's fields"))
    await press("…and editing reaches every step too",
                walk_steps(i, mochi.pet_id, {"treat": "cheese", "toy": "a box"}))
    edited = pet_registry.get_pet(G, mochi.pet_id)
    await press("…so every bio field was editable", _expect(
        edited.treat == "cheese" and edited.toy == "a box", f"saved {edited}"))
    i = Inter(22)
    await press("someone else can't edit it", cog.open_editor(i, mochi.pet_id))
    await press("…and is told so", _expect(
        not i.modals and "not your pet" in (i.said[-1] or ""), f"said {i.said}"))

    print("\nthe dex")
    await press("open_dex", cog.open_dex(Inter()))
    await press("open_dex (last page)", cog.open_dex(Inter(), 2, edit=True))
    await press("open_dex_index", cog.open_dex_index(Inter()))
    await press("send_about", cog.send_about(Inter(), donny.pet_id))
    await press("post_bio", cog.post_bio(Inter(22), donny.pet_id))

    moved = []
    cog._schedule_repost = lambda: moved.append(1)
    cog._clicks.clear()     # the dex section above just pressed it as Lea
    await press("📢 Show everyone moves the panel under the card", post_and_count(
        cog.post_bio(Inter(22), donny.pet_id), moved))
    cog._clicks.clear()
    await press("🐾 About does too", post_and_count(
        cog.send_about(Inter(22), donny.pet_id), moved))
    cog._schedule_repost = lambda: None

    print("\nthe album")
    await press("open_album (from the dex)", cog.open_album(Inter(), mochi.pet_id, 0, ("dex", 0)))
    await press("open_album (empty)", cog.open_album(Inter(), donny.pet_id, 0, ("dex", 1)))
    await press("open_album (someone else's)", cog.open_album(Inter(22), mochi.pet_id, 0, ("dex", 0)))
    await press("open_album (confirming)", cog.open_album(
        Inter(), mochi.pet_id, 0, ("manage", mochi.pet_id), confirming=True))
    await press("⭐ make main photo", cog.album_main(Inter(), mochi.pet_id, 0, ("dex", 0)))
    i = Inter(22)
    await press("someone else can't remove a photo", cog.album_remove(i, mochi.pet_id, 0, ("dex", 0)))
    await press("…and it is still there", _expect(
        len(pet_registry.get_pet(G, mochi.pet_id).album) == 1, "a stranger removed it"))
    await press("🗑️ remove", cog.album_remove(Inter(), mochi.pet_id, 0, ("dex", 0)))
    await press("…and it is gone", _expect(
        not pet_registry.get_pet(G, mochi.pet_id).album, "still in the album"))

    print("\nthe right-click")
    photo = Channel(P.PET_PHOTO_CHANNEL_ID)
    two = [Attachment(), Attachment(png((1, 2, 3)))]

    i = Inter(22, channel=photo)
    await press("one pet, someone else's photo: straight in",
                cog.photo_menu(i, Msg(author=11, attachments=two)))
    await press("…both photos in Lea's pet's album", _expect(
        len(pet_registry.get_pet(G, braylee.pet_id).album) == 2, f"said {i.said}"))

    i = Inter(11, channel=photo)
    await press("two pets: asks which", cog.photo_menu(i, Msg(author=22, attachments=two[:1])))
    pick = next((v for v in i.views if isinstance(v, petcare_views.PhotoPickView)), None)
    await press("…offering only Sam's own pets", _expect(
        pick is not None
        and {o.value for o in pick.children[0].options} == {mochi.pet_id, donny.pet_id},
        "it offered somebody else's pet, or a register option on a photo Sam didn't post"))
    j = Inter(11, channel=photo)
    j.data = {"values": [donny.pet_id]}
    await press("…picking one adds it", pick.children[0].callback(j))
    await press("…to that pet", _expect(
        len(pet_registry.get_pet(G, donny.pet_id).album) == 1, f"said {j.said}"))

    i = Inter(11, channel=photo)
    await press("own photo: offers registering too", cog.photo_menu(i, Msg(author=11, attachments=two[:1])))
    pick = next((v for v in i.views if isinstance(v, petcare_views.PhotoPickView)), None)
    j = Inter(11, channel=photo)
    j.data = {"values": [petcare_views.NEW_PET]}
    await press("…and registering opens the pop-up", pick.children[0].callback(j))
    await press("…without an upload box, it has the photo", _expect(
        j.modals and j.modals[0].photo is None, "it asked for the photo again"))

    i = Inter(OWNER, channel=photo)
    await press("the server owner: every pet", cog.photo_menu(i, Msg(author=22, attachments=two[:1])))
    pick = next((v for v in i.views if isinstance(v, petcare_views.PhotoPickView)), None)
    await press("…including other people's", _expect(
        pick is not None and braylee.pet_id in {o.value for o in pick.children[0].options},
        "the owner can't reach everybody's pets"))

    i = Inter(11, channel=Channel(424242))
    await press("refused outside the photo channels", cog.photo_menu(i, Msg(attachments=two[:1])))
    await press("…with a reason", _expect("works on photos" in (i.said[-1] or ""), f"said {i.said}"))
    i = Inter(11, channel=photo)
    await press("a message with no photo", cog.photo_menu(i, Msg()))

    print("\nmanaging your own")
    await press("open_manage", cog.open_manage(Inter()))
    await press("show_manage_pet", cog.show_manage_pet(Inter(), mochi.pet_id))
    await press("show_manage_pet (confirming)", cog.show_manage_pet(Inter(), mochi.pet_id, confirming=True))
    album_files = list(pet_registry.get_pet(G, braylee.pet_id).album)
    await press("remove_pet", cog.remove_pet(Inter(22), braylee.pet_id))
    await press("…takes the album's files with it", _expect(
        not any((pet_registry.ALBUM_DIR / n).exists() for n in album_files),
        "album photos left on the volume"))

    print("\na placement during a placement")
    # **This is the regression for the cancel-and-replace bug**: a second move
    # asked for while the worker is inside `_place_panel`, mid `channel.send`.
    # The old code cancelled the worker there, so the placement died half done
    # and the move that triggered it got no board at all. The invariant: every
    # request gets a panel, and every panel sent but the last is taken down.
    #
    # A stub `_place_panel` was tried first and was worthless — it passed
    # against the broken version, because the damage is all in the half of the
    # method a stub replaces.
    sent, deleted = [], []

    class SlowMsg(Msg):
        def __init__(self, n):
            super().__init__()
            self.id = 9000 + n

        async def delete(self):
            deleted.append(self.id)

    class SlowChannel(Channel):
        async def send(self, *a, **k):
            await asyncio.sleep(0.05)     # the window the old code died in
            msg = SlowMsg(len(sent) + 1)
            sent.append(msg.id)
            return msg

    race = P.PetCare(Bot())
    channel = SlowChannel()
    race._channel = lambda: channel
    debounce, floor = P.REPOST_DEBOUNCE, P.MIN_PLACE_INTERVAL
    P.REPOST_DEBOUNCE, P.MIN_PLACE_INTERVAL = 0.01, 0.0
    try:
        race._schedule_repost()
        await asyncio.sleep(0.04)     # the worker is now inside channel.send
        race._schedule_repost()       # …and this is the request that killed it
        await race._repost
    finally:
        P.REPOST_DEBOUNCE, P.MIN_PLACE_INTERVAL = debounce, floor

    await press(
        "a move during a placement is not swallowed",
        _expect(len(sent) == 2, f"{len(sent)} panel(s) for 2 requests"),
    )
    await press(
        "and the panel it replaced is taken down",
        _expect(deleted == sent[:-1],
                f"{len(sent)} panels sent, {len(deleted)} deleted — "
                "one is stranded in the channel"),
    )
    await press(
        "the worker stops asking once it has caught up",
        _expect(race._repost_wanted is False, "the worker would spin"),
    )

    print("\nthe board follows the channel")
    # Anything posted in the channel moves the board — except the bot's own
    # posts, because the gateway can deliver MESSAGE_CREATE for a panel before
    # `channel.send` has returned, and a panel that reacts to its own arrival
    # posts a new one every few seconds forever. This cog shipped that once.
    class Talker(Bot):
        user = Member(4242)

    async def _moves_for(author_id, channel_id=P.PET_CARE_CHANNEL_ID):
        """Post one message in the channel; did the board ask to move?"""
        listener = P.PetCare(Talker())
        msg = Msg(author=author_id)
        msg.guild = Guild()
        msg.channel = type("Chan", (), {"id": channel_id})()
        await listener._on_message(msg)
        wanted = listener._repost_wanted
        if listener._repost and not listener._repost.done():
            listener._repost.cancel()
        return wanted

    await press(
        "a member's message moves the board",
        _expect(await _moves_for(11), "the panel stayed put behind the message"),
    )
    await press(
        "our own panel does not (the forever-loop)",
        _expect(not await _moves_for(4242), "the panel reacts to its own arrival"),
    )
    await press(
        "and neither does another channel",
        _expect(not await _moves_for(11, P.PET_CARE_CHANNEL_ID + 1),
                "chatter elsewhere moves the board"),
    )

    print()
    if fails:
        print(f"{len(fails)} path(s) failed: " + ", ".join(fails))
    else:
        print("Every pet screen builds and every action runs.")
    sys.exit(1 if fails else 0)


asyncio.run(main())

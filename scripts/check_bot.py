"""Load the whole bot without connecting, and exercise the parts that broke before.

Importing a cog says nothing about a name that is only looked up when a command
runs, so this scans every function for names that don't exist, then runs the
risky paths against stand-ins and a scratch data directory.

    python scripts/check_bot.py
"""
import asyncio
import builtins
import dis
import io
import json
import logging
import os
import pathlib
import sys
import tempfile
import traceback
import types
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest import mock

SCRATCH = pathlib.Path(tempfile.mkdtemp(prefix="check-bot-"))
os.environ["DATA_DIR"] = str(SCRATCH)
os.environ.setdefault("OPENAI_API_KEY", "not-a-key")
os.environ["MESSAGE_CONTENT_INTENT"] = "true"      # as in production
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

import discord  # noqa: E402
from discord import app_commands  # noqa: E402
from PIL import Image  # noqa: E402

import bot as entry  # noqa: E402
from common import ids, images, lines, mod_history, settings, storage  # noqa: E402

fails = []


def check(name, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"  {detail}"))
    if not ok:
        fails.append(name)


# ── stand-ins ────────────────────────────────────────────────────────────────

class Role:
    def __init__(self, rid, position=1):
        self.id, self.position, self.name, self.mention = rid, position, str(rid), f"<@&{rid}>"

    def __ge__(self, other):
        return self.position >= other.position

    def __gt__(self, other):
        return self.position > other.position

    def __le__(self, other):
        return self.position <= other.position

    def __lt__(self, other):
        return self.position < other.position


def member(uid, *roles, rank=1, admin=False):
    m = mock.MagicMock(spec=discord.Member)
    m.id, m.display_name, m.mention, m.bot = uid, f"user{uid}", f"<@{uid}>", False
    m.roles = [Role(r) for r in roles]
    m.top_role = Role(0, rank)
    m.guild_permissions = discord.Permissions.all() if admin else discord.Permissions.none()
    m.guild = NS(id=ids.GUILD_ID, name="Test", owner_id=999, me=None)
    m.__str__ = lambda self: f"user{uid}"
    for name in ("add_roles", "remove_roles", "send", "timeout"):
        setattr(m, name, mock.AsyncMock())
    return m


class Inter:
    def __init__(self, user, guild=None, channel_id=ids.ADMIN_COMMAND_CHANNEL_ID):
        self.user, self.guild, self.said, self.answered = user, guild or user.guild, [], False
        self.channel = NS(id=channel_id)
        self.channel_id = channel_id
        self.command, self.client = None, entry.bot
        self.response = NS(
            send_message=self._answer, defer=self._answer, edit_message=self._answer,
            send_modal=self._answer, is_done=lambda: self.answered,
        )
        self.followup = NS(send=self._say)
        self.edit_original_response = self._say

    async def _answer(self, *a, **k):
        assert not self.answered, "answered twice"
        self.answered = True
        await self._say(*a, **k)

    async def _say(self, *a, **k):
        self.said.append((a, k))
        for f in [k.get("file"), *(k.get("files") or [])]:
            if f:
                k.setdefault("raw", []).append(f.fp.read())

    @property
    def text(self):
        return " | ".join(str(a[0]) if a else str(k.get("content") or "") for a, k in self.said)


def forbidden():
    return discord.Forbidden(NS(status=403, reason="no"), "no")


# ── checks ───────────────────────────────────────────────────────────────────

def undefined_names():
    missing = set()

    def walk(code, scope, where):
        for op in dis.get_instructions(code):
            if op.opname == "LOAD_GLOBAL" and op.argval not in scope and not hasattr(builtins, op.argval):
                missing.add(f"{where}:{code.co_name} -> {op.argval}")
        for const in code.co_consts:
            if isinstance(const, types.CodeType):
                walk(const, scope, where)

    root = pathlib.Path(entry.__file__).parent
    for name, module in list(sys.modules.items()):
        path = getattr(module, "__file__", None)
        if name.split(".")[0] in ("bot", "cogs", "common", "petcare", "staffpanel") and path and root in pathlib.Path(path).parents:
            walk(compile(pathlib.Path(path).read_text(encoding="utf-8"), path, "exec"), vars(module), name)
    check("no undefined names", not missing, sorted(missing))


def storage_checks():
    p = SCRATCH / "t.json"
    storage.save_json(p, {"a": 1})
    with mock.patch.object(pathlib.Path, "read_text", side_effect=OSError("disk")):
        got = storage.load_json(p, default={})
    check("unreadable file gives the default", got == {})
    check("and is not saved over", storage.save_json(p, {"b": 2}) is False and json.loads(p.read_text()) == {"a": 1})
    check("until it reads again", storage.load_json(p) == {"a": 1} and storage.save_json(p, {"c": 3}))
    p.write_bytes(b"\xff\xfe{")
    check("bad bytes are set aside", storage.load_json(p, default={}) == {} and (SCRATCH / "t.json.corrupt").exists())
    p.write_text("{")
    storage.load_json(p)
    check("a second bad file keeps the first", len(list(SCRATCH.glob("t.json*.corrupt"))) == 2)
    check("a fresh file saves", storage.save_json(p, {}))


def picture(size, fmt="PNG", exif=None, left=(255, 0, 0), right=(0, 0, 255)):
    im = Image.new("RGB", size, left)
    im.paste(right, (size[0] // 2, 0, size[0], size[1]))
    buf = io.BytesIO()
    im.save(buf, fmt, **({"exif": exif} if exif else {}))
    return buf.getvalue()


def image_checks():
    from cogs import seasonal_avatar
    from petcare import pet_registry
    from petcare import storage as pet_images

    exif = Image.Exif()
    exif[274] = 6       # stored sideways: left becomes top
    raw = picture((400, 400), "JPEG", exif)
    big = io.BytesIO()
    Image.new("1", (13000, 13000)).save(big, "PNG")
    for name, fn, error in (
        ("pet face", pet_images.prepare_image, pet_images.PetError),
        ("album", pet_registry.prepare_album_image, pet_registry.PetError),
        ("avatar", seasonal_avatar._encode_bytes, images.ImageTooLarge),
    ):
        im = Image.open(io.BytesIO(fn(raw))).convert("RGB")
        w, h = im.size
        top, bottom = im.getpixel((w // 2, h // 5)), im.getpixel((w // 2, h * 4 // 5))
        check(f"{name} comes out upright", top[0] > 200 and bottom[2] > 200, (top, bottom))
        try:
            fn(big.getvalue())
            check(f"{name} refuses a huge image", False)
        except error:
            check(f"{name} refuses a huge image", True)
        fn(picture((4000, 3000), "JPEG"))
        fn(picture((3000, 3000)))
    for path in (pathlib.Path(entry.__file__).parent / "assets" / "avatars").iterdir():
        seasonal_avatar._encode_avatar(path)
    check("every bundled avatar encodes", True)


def lines_checks():
    for bad in ("{", "{}", "{user.x}", "{user!r}", "}"):
        try:
            lines.check("moderation.timeout", bad + " hello {user} {duration}")
            check(f"line {bad!r} refused", False)
        except lines.LineError:
            check(f"line {bad!r} refused", True)
    with mock.patch.object(lines, "pick", return_value="broken {"):
        check("a broken saved line falls back", "<@1>" in lines.render("moderation.timeout", user="<@1>", duration="5m"))


async def xfix_checks():
    from cogs import x_fix
    cog = entry.bot.get_cog("XFixCog")
    for text, gone in (
        ("I hate private parties", False), ("an error occurred in my life", False), ("nice cat", False),
        ("Post not found", True), ("This tweet is unavailable", True), ("Error", True),
        ("Sorry, that post doesn't exist", True), ("This account is private.", True),
    ):
        page = f'<meta property="og:title" content="{text}">'.encode()
        check(f"x_fix {'rejects' if gone else 'keeps'} {text!r}", bool(x_fix.OG_MISSING_RE.search(page)) is gone)
    check("x_fix spots a mirror link", x_fix._has_skip_domain("https://" + next(iter(x_fix.SKIP_DOMAINS)) + "/a"))

    sent = mock.AsyncMock()
    user = member(5)
    msg = mock.MagicMock(spec=discord.Message)
    msg.guild, msg.author, msg.content, msg.webhook_id = user.guild, user, "look https://x.com/a/status/12345", None
    msg.attachments, msg.embeds, msg.reference, msg.stickers = [], [], None, []
    msg.channel = mock.MagicMock(spec=discord.TextChannel)
    msg.channel.id = next(iter(x_fix.ALLOWED_CHANNEL_IDS))
    msg.id = 123
    msg.channel.permissions_for.return_value = discord.Permissions.all()
    msg.channel.send = msg.reply = sent
    msg.edit = msg.delete = mock.AsyncMock()
    hook = mock.MagicMock()
    hook.send = sent
    with mock.patch.object(x_fix, "_probe_embeddable", mock.AsyncMock(return_value=True)), \
            mock.patch.object(x_fix, "_get_or_create_webhook", mock.AsyncMock(return_value=hook)), \
            mock.patch.object(cog, "_history_has_same_fp", mock.AsyncMock(return_value=False)), \
            mock.patch.object(cog, "_session", return_value=None):
        await cog.fix_x_links(msg)
    said = " ".join(str(c) for c in sent.call_args_list)
    check("x_fix reposts a link", "status/12345" in said and any(h in said for h in x_fix.MIRROR_HOSTS), said)


async def mod_checks():
    from cogs import mittens_wallofshame as wall
    cog = entry.bot.get_cog("MittensModeration")
    logged = mock.AsyncMock()
    mod = member(1, ids.GHOUL_ROLE_ID, ids.COZY_GREMLINS_ROLE_ID, rank=5)
    plain, target = member(2, ids.COZY_GREMLINS_ROLE_ID), member(3, ids.COZY_GREMLINS_ROLE_ID)
    check("Ghoul who is also a Gremlin may moderate", await cog.interaction_check(Inter(mod)))
    check("a Gremlin alone may not", not await cog.interaction_check(Inter(plain)))
    with mock.patch.object(entry.bot.get_cog("ModLogs"), "_send_log", logged):
        i = Inter(mod)
        await cog.warn.callback(cog, i, target, "spam")
        check("warn saves and DMs", "#1" in i.text and target.send.await_count == 1, i.text)
        target.send.side_effect = forbidden()
        i = Inter(mod)
        await cog.warn.callback(cog, i, target, "again")
        check("warn says when DMs are closed", "don't know yet" in i.text and "makes 2" in i.text, i.text)
        i = Inter(mod)
        await cog.warn.callback(cog, i, member(4, rank=9), "no")
        check("warn won't go upwards", "isn't below" in i.text)
        i = Inter(mod)
        await cog.history.callback(cog, i, target)
        embed = i.said[0][1]["embed"]
        check("history lists them, privately", "spam" in embed.description and i.said[0][1]["ephemeral"])
        i = Inter(mod)
        await cog.warning_remove.callback(cog, i, target, 1)
        left = [r["id"] for r in mod_history.entries(ids.GUILD_ID, 3)]
        check("warning_remove takes back one", left == [2], left)
        check("each is in the mod log with the mod", logged.await_count == 3 and "<@1>" in str(logged.call_args_list))
        with mock.patch.object(storage, "save_json", return_value=False):
            i = Inter(mod)
            await cog.warn.callback(cog, i, target, "lost")
        check("a warning that can't be saved is not given", "no warning was given" in i.text)

    channel = mock.MagicMock(spec=discord.TextChannel)
    channel.permissions_for.return_value = discord.Permissions.none()
    check("shame refuses a channel you can't read", not wall.can_read(plain, channel))
    channel.permissions_for.return_value = discord.Permissions(view_channel=True, read_message_history=True)
    check("shame allows one you can", wall.can_read(plain, channel))

    logs = entry.bot.get_cog("ModLogs")
    act = discord.AuditLogAction.member_role_update
    guild = NS(id=ids.GUILD_ID, me=NS(guild_permissions=discord.Permissions.all()))
    logs._audit.append(NS(action=act, created_at=discord.utils.utcnow(), target=NS(id=3), extra=None, user_id=1))
    check("mod log names who changed a role", "<@1>" in logs._actor(await logs._recent_entry(guild, {act}, 3)))


async def birthday_checks():
    from cogs import birthday as B
    cog = entry.bot.get_cog("BirthdayCog")
    cog.store.set_birthday(member(1), "29", "02")
    cog.store.set_birthday(member(2), "28", "02")
    at = lambda y, d: datetime(y, 2, d, 9, 1, tzinfo=B.BIRTHDAY_TZ)  # noqa: E731
    count = lambda y, d: len(cog.store.entries_for_today(at(y, d)))  # noqa: E731
    check("29 Feb shares the 28th in 2027", count(2027, 28) == 2)
    check("and keeps the 29th in 2028", (count(2028, 28), count(2028, 29)) == (1, 1))

    channel = mock.MagicMock(spec=discord.TextChannel)
    channel.send = mock.AsyncMock(side_effect=[forbidden(), None, None])
    guild = mock.MagicMock()
    guild.get_channel.return_value = channel
    with mock.patch.object(entry.bot, "get_guild", return_value=guild), \
            mock.patch.object(cog, "_resolve_member", mock.AsyncMock(return_value=None)), \
            mock.patch.object(B, "datetime", mock.MagicMock(now=lambda tz=None: at(2027, 28))):
        for _ in range(3):
            await cog.birthday_loop.coro(cog)
    check("a failed birthday is retried once, nobody twice", channel.send.await_count == 3, channel.send.await_count)

    i = Inter(member(2), channel_id=B.BOT_COMMAND_CHANNEL_ID)
    await cog.birthday_forget.callback(cog, i)
    check("a member can remove their own", "Forgotten" in i.text and count(2027, 28) == 1, i.text)
    i = Inter(member(2), channel_id=B.BOT_COMMAND_CHANNEL_ID)
    await cog.birthday_forget.callback(cog, i)
    check("and nobody else's", "weren't" in i.text and count(2027, 28) == 1, i.text)


async def event_checks():
    from cogs import events as E
    cog = entry.bot.get_cog("EventsCog")
    uk = E._tz(E.UK_TZ_NAME)
    start = datetime(2030, 3, 27, 19, 30, tzinfo=uk).astimezone(timezone.utc)
    later = E._weeks_later(start, 1)
    check("repeats keep UK time over a clock change",
          later.astimezone(uk).strftime("%d %H:%M") == "03 19:30" and later - start == timedelta(days=7, hours=-1))
    for h, m in ((0, 0), (0, 5), (12, 0), (19, 30)):
        when = datetime(2030, 5, 5, h, m, tzinfo=uk)
        check(f"edit form time {h}:{m:02d} reads back",
              E._parse_start_utc("2030-05-05", E._time_text(when)) == when)

    thread = mock.MagicMock(spec=discord.Thread)
    thread.id, thread.name = 77, "Raid"
    thread.send = mock.AsyncMock()
    thread.edit = mock.AsyncMock()
    url = f"https://discord.com/channels/{ids.GUILD_ID}/77"
    general = mock.MagicMock(spec=discord.TextChannel)
    general.send = mock.AsyncMock()

    def make(eid=50):
        ev = mock.MagicMock()
        ev.id, ev.name, ev.start_time, ev.end_time = eid, "Raid", start, start + timedelta(hours=2)
        ev.description, ev.status = E._with_thread_link("Bring snacks", url), discord.EventStatus.scheduled
        ev.entity_type, ev.location, ev.cover_image = discord.EntityType.external, "Eorzea", None
        ev.edit, ev.cancel = mock.AsyncMock(), mock.AsyncMock()
        return ev

    ev = make()
    guild = mock.MagicMock()
    guild.id, guild.scheduled_events = ids.GUILD_ID, [ev]
    guild.get_scheduled_event.return_value = ev
    guild.fetch_scheduled_event = mock.AsyncMock(return_value=ev)
    guild.get_thread.return_value = thread
    guild.get_channel.return_value = general
    made = iter(range(60, 70))
    guild.create_scheduled_event = mock.AsyncMock(side_effect=lambda **k: NS(id=next(made)))
    cog._save_state({"sent": {"50:" + E.REMINDER_OFFSET_KEY: True}, "threads": {"50": url}, "dms": {}})
    host, plain = member(1, ids.EVENT_MANAGER_ROLE_ID), member(2, ids.COZY_GREMLINS_ROLE_ID)

    for cmd, extra in ((cog.event_edit, ()), (cog.event_cancel, ()),
                       (cog.event_repeat, (app_commands.Choice(name="w", value=1), 2))):
        i = Inter(plain, guild)
        await cmd.callback(cog, i, "50", *extra)
        check(f"{cmd.name} refuses members", "paws" in i.text, i.text)
        i = Inter(host, guild)
        guild.fetch_scheduled_event.side_effect = discord.NotFound(NS(status=404, reason=""), "")
        await cmd.callback(cog, i, "typed words", *extra)
        guild.fetch_scheduled_event.side_effect = None
        check(f"{cmd.name} survives nonsense", "can't find" in i.text, i.text)

    choices = await cog._event_choices(Inter(host, guild), "rai")
    check("the picker lists events", [c.value for c in choices] == ["50"])

    i = Inter(host, guild)
    await cog.event_edit.callback(cog, i, "50")
    modal = i.said[0][0][0]
    modal.to_dict()
    check("the edit form is filled in", modal.description.default == "Bring snacks" and modal.time.default == "7:30pm"
          and modal.duration.default == "120")
    for box in (modal.name, modal.date, modal.time, modal.description, modal.duration):
        box._value = box.default
    i = Inter(host, guild)
    await cog._edit_event(i, modal)
    sent = ev.edit.call_args.kwargs
    check("an unchanged edit moves nothing", "start_time" not in sent and general.send.await_count == 0
          and sent["description"] == ev.description, sent)
    modal.time._value = "8:30pm"
    i = Inter(host, guild)
    await cog._edit_event(i, modal)
    sent = ev.edit.call_args.kwargs
    check("moving it keeps the length and says so", sent["start_time"] == start + timedelta(hours=1)
          and sent["end_time"] - sent["start_time"] == timedelta(hours=2)
          and general.send.await_count == 1 and thread.send.await_count == 1, i.text)
    check("and the reminder is armed again", not cog._load_state()["sent"])

    i = Inter(host, guild)
    await cog.event_repeat.callback(cog, i, "50", app_commands.Choice(name="w", value=2), 3)
    starts = [c.kwargs["start_time"].astimezone(uk).strftime("%d %b %H:%M") for c in guild.create_scheduled_event.call_args_list]
    check("repeat makes the copies", starts == ["10 Apr 19:30", "24 Apr 19:30", "08 May 19:30"], starts)
    check("which share the thread", list(cog._load_state()["threads"].values()).count(url) == 4)

    i = Inter(host, guild)
    await cog.event_cancel.callback(cog, i, "50")
    check("cancel asks first", ev.cancel.await_count == 0 and i.said[0][1]["view"] is not None)
    await cog._cancel_event(Inter(host, guild), 50)
    check("then cancels and says so", ev.cancel.await_count == 1 and "cancelled" in str(general.send.call_args))

    # Reminders: post once, DM once each, and carry on after an interruption.
    soon = make(90)
    soon.start_time = datetime.now(timezone.utc) + E.REMINDER_OFFSET - timedelta(minutes=1)
    soon.end_time = None
    people = [member(n) for n in (1, 2, 3)]
    people[1].send.side_effect = forbidden()

    async def users():
        for p in people:
            yield p

    soon.users = users
    guild.fetch_scheduled_events = mock.AsyncMock(return_value=[soon])
    general.send.reset_mock()
    with mock.patch.object(entry.bot, "get_guild", return_value=guild):
        await cog.reminder_loop.coro(cog)
        await cog.reminder_loop.coro(cog)
        check("one reminder, one DM each", general.send.await_count == 1
              and [p.send.await_count for p in people] == [1, 1, 1])
        state = cog._load_state()
        state["dms"]["90"] = [1, 2]
        cog._save_state(state)
        await cog.reminder_loop.coro(cog)
    check("an interrupted one resumes where it stopped", [p.send.await_count for p in people] == [1, 1, 2])
    check("and is then finished", cog._load_state()["dms"] == {})


async def role_checks():
    from cogs import gatekeeper, onboarding
    who, order = member(9), []
    add, drop = Role(1), Role(2)
    who.roles = [drop]
    who.add_roles.side_effect = lambda *a, **k: order.append("add")
    who.remove_roles.side_effect = lambda *a, **k: order.append("remove")
    i = Inter(who)
    await onboarding._change_roles(i, add=add, remove=(drop,), reason="r", done="Added")
    check("role menu adds before removing", order == ["add", "remove"] and i.text.endswith("Added"), i.text)
    who.add_roles.side_effect = forbidden()
    who.remove_roles.reset_mock()
    i = Inter(who)
    await onboarding._change_roles(i, add=add, remove=(drop,), reason="r", done="Added")
    check("role menu admits a failure", "couldn't" in i.text and who.remove_roles.await_count == 0, i.text)
    src = pathlib.Path(gatekeeper.__file__).read_text(encoding="utf-8")
    check("the gate adds before removing", src.index("member.add_roles(cozy") < src.index("member.remove_roles(fresh"))


async def panel_checks():
    from cogs import admin_panel as A
    from cogs import pet_care as P
    from staffpanel import core, forms, layout, screens

    def every(sections):
        for s in sections:
            yield from s.actions
            yield from every(s.subs)

    boss, gone = member(1, ids.GHOUL_ROLE_ID), member(1)
    screen = screens.HomeScreen(core.Session(entry.bot.get_cog("AdminPanel"), boss))
    check("panel lets staff press", await screen.interaction_check(Inter(boss)))
    check("but not once the role is gone", not await screen.interaction_check(Inter(gone)))

    count = 0
    for action in every(layout.SECTIONS + (core.Section('home', '', layout.HOME_ACTIONS),)):
        if not action.command:
            continue
        count += 1
        cmd = core._find_command(entry.bot, action.command, None)
        check(f"panel: /{action.command} exists", cmd is not None)
        if action.modal and action.modal in forms._MODALS:
            forms._MODALS[action.modal]("title", action, {}).to_dict()
    check("panel has its commands", count > 10, count)

    for name, cog, module in (("staff", entry.bot.get_cog("AdminPanel"), A), ("pet", entry.bot.get_cog("PetCare"), P)):
        place = "_place" if name == "staff" else "_place_panel"
        for results, want in (([None], 1), ([False, True], 2)):
            cog._last_place = -1000.0
            fake = mock.AsyncMock(side_effect=results + [True] * 5)
            quick = {k: 0.0 for k in vars(module) if k in ("REPOST_DEBOUNCE", "MIN_PLACE_INTERVAL")}
            with mock.patch.object(cog, place, fake), mock.patch.multiple(module, **quick), \
                    mock.patch.object(cog, "_channel", mock.MagicMock(return_value=mock.MagicMock())), \
                    mock.patch.object(cog, "_needs_moving", mock.AsyncMock(return_value=True), create=True):
                cog._repost_wanted = True
                try:
                    await asyncio.wait_for(cog._repost_soon(), 3)
                except asyncio.TimeoutError:
                    pass
            check(f"{name} panel tries {want}x after {results[0]}", fake.await_count == want, fake.await_count)


async def ship_checks():
    from cogs import shipping as Z
    cog = entry.bot.get_cog("MittensShipping")
    people = [member(n) for n in range(1, 6)]
    bot_user = member(9)
    bot_user.bot = True
    guild = NS(members=[*people, bot_user], get_member=lambda i: next((m for m in people if m.id == i), None))
    made = []

    async def fake(_i, left, right):
        made.append((left.user.id, right.user.id))

    def inter(uid=1):
        return Inter(people[uid - 1], guild, channel_id=Z.SHIPPING_CHANNEL_ID)

    with mock.patch.object(cog, "_run_ship", fake):
        await cog.ship.callback(cog, inter(), people[1], people[2])
        check("ship takes two names", made[-1] == (2, 3))
        await cog.ship.callback(cog, inter(), people[1], None)
        check("one name gets a random partner", made[-1][0] == 2 and made[-1][1] not in (2, 9))
        await cog.ship.callback(cog, inter(), None, people[1])
        check("whichever box it was in", made[-1][0] == 2 and made[-1][1] not in (2, 9))
        await cog.ship_optout.callback(cog, inter(4))
        for _ in range(60):
            await cog.ship.callback(cog, inter(), None, None)
        check("no names picks two people, never a bot or an opt-out",
              all(a != b and not {a, b} & {4, 9} for a, b in made[-60:]))
        count = len(made)
        i = inter()
        await cog.ship.callback(cog, i, people[3], None)
        check("an opted-out member can't be shipped by others", len(made) == count and "left out" in i.text, i.text)
        await cog.ship.callback(cog, inter(4), people[3], people[0])
        check("but can ship themselves", made[-1] == (4, 1))
        await cog.ship_optout.callback(cog, inter(4))
        await cog.ship.callback(cog, inter(), people[3], people[0])
        check("and can come back", made[-1] == (4, 1) and len(made) == count + 2)


async def wall_checks():
    from cogs import mittens_wallofshame as wall
    channel = mock.MagicMock(spec=discord.TextChannel)
    channel.send = mock.AsyncMock()
    guild = mock.MagicMock()
    guild.get_channel.return_value = channel

    def message(adult=False, spoiler=False):
        m = mock.MagicMock(spec=discord.Message)
        m.content, m.created_at, m.author, m.jump_url = "oh no", discord.utils.utcnow(), member(3), "https://x"
        m.author.display_avatar.url = "https://a"
        m.channel = NS(mention="#c", is_nsfw=lambda: adult)
        a = mock.MagicMock()
        a.filename, a.content_type, a.size = "cat.png", "image/png", 100
        a.is_spoiler.return_value, a.read = spoiler, mock.AsyncMock(return_value=b"png")
        m.attachments = [a]
        return m

    i = Inter(member(2, ids.COZY_GREMLINS_ROLE_ID), guild)
    await wall.send_to_wall_ctx.callback(i, message())
    sent = channel.send.call_args.kwargs
    check("the wall shows the picture", sent["embed"].image.url == "attachment://evidence.png" and sent["file"], i.text)
    check("and has a take-down button", sent["view"].children[0].custom_id == "cozywall:takedown")
    await wall.send_to_wall_ctx.callback(Inter(member(2), guild), message(spoiler=True))
    check("a spoilered picture stays hidden", channel.send.call_args.kwargs["embed"].image.url is None)
    count = channel.send.await_count
    i = Inter(member(2), guild)
    await wall.send_to_wall_ctx.callback(i, message(adult=True))
    check("nothing leaves an age-restricted channel", channel.send.await_count == count and "age-restricted" in i.text)
    for who, gone in ((member(2, ids.COZY_GREMLINS_ROLE_ID), 0), (member(1, ids.GHOUL_ROLE_ID), 1)):
        i = Inter(who, guild)
        i.message = NS(id=1, delete=mock.AsyncMock())
        await wall.TakeDownButton().callback(i)
        check(f"take down {'works for staff' if gone else 'refuses members'}", i.message.delete.await_count == gone)


async def event_create_checks():
    from cogs import events as E
    cog = entry.bot.get_cog("EventsCog")
    forum = mock.MagicMock(spec=discord.ForumChannel)
    forum.available_tags = []
    forum.flags.require_tag = False
    url = f"https://discord.com/channels/{ids.GUILD_ID}/88"
    forum.create_thread = mock.AsyncMock(return_value=NS(thread=NS(jump_url=url)))
    general, pings = mock.MagicMock(spec=discord.TextChannel), mock.MagicMock(spec=discord.TextChannel)
    general.send, pings.send = mock.AsyncMock(), mock.AsyncMock()
    pings.mention = "#pings"
    made = NS(id=70, edit=mock.AsyncMock())
    guild = mock.MagicMock()
    guild.id = ids.GUILD_ID
    guild.create_scheduled_event = mock.AsyncMock(return_value=made)
    guild.get_channel.side_effect = {settings.channel_id("event_forum"): forum, E.GENERAL_CHANNEL_ID: general,
                                     settings.channel_id("activity_pings"): pings}.get
    modal = NS(image=None, **{k: NS(value=v) for k, v in dict(
        name="Raid", date="2030-06-01", time="7:30pm", description="Snacks", duration="").items()})
    i = Inter(member(1, ids.EVENT_MANAGER_ROLE_ID), guild)
    await cog._build_event(i, modal)
    check("creating an event still works", "Done" in i.text and general.send.await_count == 1
          and made.edit.await_count == 1 and forum.create_thread.await_count == 1, i.text)
    view = i.said[-1][1]["view"]
    view.to_components()
    role = NS(id=5, name="Treasure Maps", mention="<@&5>", mentionable=False)
    guild.get_role.return_value = role
    view.pick._values = ["5"]
    pings.permissions_for.return_value = discord.Permissions.none()
    i = Inter(member(1), guild)
    await view._ping(i)
    check("an activity ping says when it isn't allowed", "Mention All Roles" in i.text and not pings.send.await_count)
    pings.permissions_for.return_value = discord.Permissions.all()
    i = Inter(member(1), guild)
    await view._ping(i)
    call = pings.send.call_args
    check("and otherwise pings that one role, in the ping channel",
          call.args[0].startswith("<@&5> **Raid**") and call.kwargs["allowed_mentions"].roles == [role]
          and general.send.await_count == 1)


async def panel_event_checks():
    """The event buttons, pressed the way staff press them."""
    from staffpanel import core, layout, screens
    ev = mock.MagicMock()
    ev.id, ev.name, ev.status = 50, "Raid", discord.EventStatus.scheduled
    ev.start_time = datetime(2030, 3, 27, 19, 30, tzinfo=timezone.utc)
    boss = member(1, ids.GHOUL_ROLE_ID)
    boss.guild = mock.MagicMock()
    boss.guild.scheduled_events = [ev]
    session = core.Session(entry.bot.get_cog("AdminPanel"), boss)
    actions = {a.command: a for a in layout._all_actions()}
    called = {}
    for command, picks in (("event_edit", {"event": "50"}), ("event_cancel", {"event": "50"}),
                           ("event_repeat", {"event": "50", "every": "2", "times": "3"})):
        session.values.clear()
        screen = screens.PickScreen(session, actions[command])
        screen.to_components()
        session.values.update(picks)
        check(f"panel {command} is ready once picked", screen.ready())
        with mock.patch.object(screens, "_call", mock.AsyncMock()) as call:
            await screens._run(session, Inter(boss), actions[command])
        called[command] = call.call_args.kwargs
    check("panel passes what the commands expect", called["event_edit"] == {"event": "50"}
          and called["event_repeat"]["every"].value == 2 and called["event_repeat"]["times"] == 3, called)
    check("every panel button matches its command", entry.bot.get_cog("AdminPanel")._audit() == [],
          entry.bot.get_cog("AdminPanel")._audit())
    for section in layout._walk_sections(layout.SECTIONS):
        view = screens.SectionScreen(session, section)
        view.to_components()
        view.embed()
    screens.HomeScreen(session).to_components()


def permission_checks():
    from common import permissions as X
    manager = member(5)
    manager.guild_permissions = discord.Permissions(manage_guild=True)
    who = {"ghoul": member(1, ids.GHOUL_ROLE_ID), "cat": member(2, ids.MAMA_CAT_ROLE_ID),
           "events": member(3, ids.EVENT_MANAGER_ROLE_ID), "gremlin": member(4, ids.COZY_GREMLINS_ROLE_ID),
           "manager": manager, "fresh": member(6, ids.FRESH_MEAT_ROLE_ID), "admin": member(7, admin=True)}
    want = {"has_staff_role": "ghoul cat", "is_staff": "ghoul cat manager admin", "is_admin": "manager admin",
            "is_administrator": "admin", "can_run_events": "ghoul cat events",
            "may_open_panel": "ghoul cat manager admin", "can_shame": "ghoul cat events gremlin manager admin"}
    for rule, names in want.items():
        got = [n for n, m in who.items() if getattr(X, rule)(m)]
        check(f"{rule}: {names}", sorted(got) == sorted(names.split()), got)


def fake_guild(private=(), public=(), forums=()):
    """A guild whose channels are staff-only or open to members."""
    g = mock.MagicMock()
    g.id = ids.GUILD_ID
    g.default_role, g.me = Role(1), member(500, rank=50)
    g.get_role.side_effect = lambda rid: Role(rid)
    channels = {}
    for cid in (*private, *public, *forums):
        c = mock.MagicMock(spec=discord.ForumChannel if cid in forums else discord.TextChannel)
        c.id, c.guild, c.mention, c.send = cid, g, f"<#{cid}>", mock.AsyncMock()
        c.permissions_for.side_effect = lambda who, cid=cid: (
            discord.Permissions.all() if who is g.me or cid not in private else discord.Permissions.none())
        channels[cid] = c
    g.get_channel.side_effect = channels.get
    return g, channels


async def settings_checks():
    from cogs import onboarding as O
    from staffpanel import core, settings_screens as V
    admin_id = ids.ADMIN_COMMAND_CHANNEL_ID
    others = [c.default for c in settings.CHANNELS if c.default and not c.forum]
    forum = settings.channel_id("event_forum")
    g, _ = fake_guild(private=others, forums=[forum])
    check("the default channels have no problems", settings.problems(g) == [], settings.problems(g))
    g, _ = fake_guild(private=[600], public=[*others, 601], forums=[forum])
    check("a staff channel members can see is reported", len(settings.problems(g)) == 2, settings.problems(g))
    check("defaults hold until changed", settings.channel_id("reports") == admin_id
          and settings.channel_id("backup") is None and settings.is_on("links"))

    boss = member(1, admin=True)
    boss.guild = g
    session = core.Session(entry.bot.get_cog("AdminPanel"), boss)
    screen = V.ChannelScreen(session, "backup")
    screen.pick._values = [NS(id=601)]
    i = Inter(boss)
    await screen._chosen(i)
    check("the backup refuses a public channel", settings.channel_id("backup") is None and "Ordinary" in i.text, i.text)
    screen.pick._values = [NS(id=600)]
    i = Inter(boss)
    await screen._chosen(i)
    check("and takes a private one", settings.channel_id("backup") == 600)
    await V.ChannelScreen(session, "backup")._reset(Inter(boss))
    check("and can be turned off again", settings.channel_id("backup") is None)
    switches = V.SwitchesScreen(session)
    switches.pick._values = ["links"]
    for want in (False, True):
        await switches._chosen(Inter(boss))
        check(f"a switch turns {'on' if want else 'off'}", settings.is_on("links") is want)
    for view in (V.ChannelsScreen(session), V.ChannelScreen(session, "events"), switches, V.RoleMenusScreen(session),
                 V.RoleMenuScreen(session, "servers"), V.RoleMenuScreen(session, "activities"), V.HealthScreen(session)):
        view.to_components()
        check(f"{type(view).__name__} fits", len(view.embed()) <= 6000)
    ghoul = member(3, ids.GHOUL_ROLE_ID)
    ghoul.guild = g
    i = Inter(ghoul)
    allowed = await V.SwitchesScreen(core.Session(session.panel, ghoul)).interaction_check(i)
    check("changing settings needs an admin", allowed is False and i.said)

    class R:
        def __init__(self, rid, position=2, managed=False, **powers):
            self.id, self.name, self.position, self.managed, self.guild = rid, "New", position, managed, g
            self.permissions = discord.Permissions(**powers)

        def is_default(self):
            return False

        def __ge__(self, other):
            return self.position >= other.position

    bad = [R(rid=ids.GHOUL_ROLE_ID), R(rid=ids.EVENT_MANAGER_ROLE_ID), R(rid=70, manage_messages=True),
           R(rid=70, administrator=True), R(rid=70, managed=True), R(rid=70, position=99)]
    check("no staff role can go on a menu", all(V.role_problem(r) for r in bad))
    good = R(rid=71)
    check("an ordinary role can", V.role_problem(good) is None)

    before = O.activity_roles()
    g.get_role.side_effect = lambda rid: good if rid == 71 else Role(rid)
    menu = V.RoleMenuScreen(session, "activities")
    menu.adding._values = [NS(id=71)]
    i = Inter(boss, g)
    i.client = entry.bot
    with mock.patch.object(O.WelcomeSetup, "refresh_role_menus", mock.AsyncMock(return_value=True)):
        await menu._add(i)
    check("a role is added to the menu", O.activity_roles() == [*before, ("New", 71)])
    check("and shown on it", any(c.custom_id == "roles_activity:71" for c in O.activity_menu().children))
    with mock.patch.object(O, "_toggle_role", mock.AsyncMock()) as toggle:
        await O.ActivityButton(71).callback(Inter(member(2)))
        i = Inter(member(2))
        await O.ActivityButton(ids.GHOUL_ROLE_ID).callback(i)
        check("a button only gives what's on the menu", toggle.await_count == 1 and "any more" in i.text)
    settings.set_role_menu("activities", before)
    menus = {}
    get_roles, old = mock.MagicMock(spec=discord.TextChannel), g.get_channel.side_effect
    get_roles.get_partial_message.side_effect = lambda n: menus.setdefault(n, mock.MagicMock(edit=mock.AsyncMock()))
    g.get_channel.side_effect = lambda c: get_roles if c == O.GET_ROLES_CHANNEL_ID else old(c)
    cog = entry.bot.get_cog("WelcomeSetup")
    with mock.patch.object(cog, "config", NS(server_message_id=11, activity_message_id=12)):
        done = await cog.refresh_role_menus(g)
    check("the posted menus are updated in place", done and menus[11].edit.await_count == 1
          and str(settings.channel_id("activity_pings")) in menus[12].edit.call_args.kwargs["embed"].description)
    check("old menu buttons still have handlers",
          any(isinstance(v, O.ActivityPingView) for v in entry.bot.persistent_views))


async def report_checks():
    from cogs import reports as Z
    cog = entry.bot.get_cog("Reports")
    msg = mock.MagicMock(spec=discord.Message)
    msg.content, msg.created_at, msg.jump_url, msg.attachments = "rude", discord.utils.utcnow(), "https://j", []
    msg.author = member(3)
    home = settings.channel_id("reports")
    g, channels = fake_guild(private=[home])

    async def submit(guild, uid=2):
        modal = Z.ReportModal(cog, msg)
        modal.reason._value = "because"
        i = Inter(member(uid), guild)
        await modal.on_submit(i)
        return i

    i = await submit(g)
    call = channels[home].send.call_args
    check("a report reaches the staff channel", channels[home].send.await_count == 1 and "Staff have it" in i.text)
    check("without pinging anyone", call.kwargs["allowed_mentions"].to_dict() == {"parse": []})
    check("and says who and why", "<@2>" in str(call.kwargs["embed"].to_dict()) and "because" in str(call.kwargs["embed"].to_dict()))
    open_g, open_channels = fake_guild(public=[home])
    i = await submit(open_g)
    check("a report never goes to a public channel", not open_channels[home].send.await_count and "message a mod" in i.text)
    for _ in range(4):
        await submit(g)
    i = Inter(member(2), g)
    await cog.report(i, msg)
    check("too many reports are slowed down", "a lot of reports" in i.text)
    for who, n in ((member(2), 0), (member(1, ids.GHOUL_ROLE_ID), 1)):
        i = Inter(who, g)
        i.message = NS(embeds=[discord.Embed(title="x")])
        await Z.HandledButton().callback(i)
        done = [k for _, k in i.said if "embed" in k]
        check(f"handled button {'works for staff' if n else 'refuses members'}", len(done) == n)


async def levelup_checks():
    from cogs import levelups as L
    from common import ffxiv, optout
    check("the cap moves by itself", [ffxiv.cap_for(n) for n in (0, 90, 100, 101, 110)] == [100, 100, 100, 110, 110]
          and ffxiv.cap_for(100, 110) == 110)
    cog = entry.bot.get_cog("LevelUps")
    storage.save_json(SCRATCH / "member_cards.json", {str(ids.GUILD_ID): {
        str(u): {"char_id": str(u), "char_name": f"C{u}", "world": "W"} for u in (2, 3)}})
    levels = {"2": {"WHM": 100, "BLU": 80, "BRD": 99}, "3": {"PLD": 90}}

    async def profile(char_id, *_):
        return {"JobsByRole": {"x": [(j, lv, None) for j, lv in levels[char_id].items()]}} if levels[char_id] else None

    home = settings.channel_id("levelups")
    g, channels = fake_guild(public=[home])
    people = {2: member(2), 3: member(3)}
    g.get_member.side_effect = people.get
    send = channels[home].send
    now = datetime(2027, 1, 1, 19, tzinfo=timezone.utc)

    async def day(when):
        state = cog._load()
        await cog.check(state)
        await cog.post(state, when)

    with mock.patch.object(entry.bot.get_cog("MemberCards"), "_profile", profile), \
            mock.patch.object(entry.bot, "get_guild", lambda _i: g), mock.patch.object(L, "BETWEEN_PAGES", 0):
        await day(now)
        check("the first look posts nothing", send.await_count == 0)
        levels["2"]["BRD"] = 100
        await day(now + timedelta(days=1))
        text = send.call_args.kwargs["embed"].description if send.await_count else ""
        check("a new max level is posted once, by name", send.await_count == 1 and "**user2**: BRD 100" in text
              and "WHM" not in text and "BLU" not in text, text)
        check("and pings nobody", send.call_args.kwargs["allowed_mentions"].to_dict() == {"parse": []} and "<@" not in text)
        kept, levels["3"] = levels["3"], {}
        await day(now + timedelta(days=2))
        levels["3"] = {**kept, "PLD": 101}
        await day(now + timedelta(days=3))
        check("nobody at 100 is news once the cap is 110", send.await_count == 1 and cog._load()["cap"] == 110)
        levels["3"]["PLD"] = 110
        levels["2"].update({f"J{n}": 110 for n in range(7)})
        await day(now + timedelta(days=4))
        check("launch week is held for the weekly post", send.await_count == 1 and len(cog._load()["waiting"]) == 8)
        await day(now + timedelta(days=9))
        text = send.call_args.kwargs["embed"].description
        check("then everyone is in one post", send.await_count == 2 and "PLD 110" in text and "and 3 more" in text, text)
        optout.toggle("levelups", 3)
        levels["3"]["WAR"] = 110
        await day(now + timedelta(days=20))
        check("an opt-out is respected", send.await_count == 2)


async def profile_checks():
    cog = entry.bot.get_cog("Profile")
    from cogs import onboarding as O
    who = member(2, O.THEY_THEM_ID)
    who.colour, who.joined_at, who.guild.id = discord.Colour(0), discord.utils.utcnow(), ids.GUILD_ID
    who.display_avatar.url = "https://a"
    i = Inter(who)
    await cog.show(i, who)
    check("a profile only opens in bot-commands", f"<#{ids.BOT_COMMANDS_CHANNEL_ID}>" in i.text and len(i.said) == 1)
    with mock.patch.object(entry.bot.get_cog("MemberCards"), "_profile", mock.AsyncMock(return_value=None)):
        i = Inter(who, channel_id=ids.BOT_COMMANDS_CHANNEL_ID)
        await cog.show(i, who)
    shown = str(i.said[-1][1]["embed"].to_dict())
    check("it shows pronouns and the character, even with the Lodestone down",
          "They/Them" in shown and "C2 (W)" in shown, shown)
    check("and leaves birthdays out", "irthday" not in shown)


async def alert_checks():
    from common.alerts import collector
    cog = entry.bot.get_cog("Alerts")
    home = settings.channel_id("alerts")
    g, channels = fake_guild(private=[home])
    collector.waiting.clear()
    test = logging.getLogger("cozy.test")
    test.propagate = False
    test.addHandler(collector)
    hook = "https://discord.com/api/webhooks/123/" + "s3cret" * 5
    for n in range(3):
        test.error("broke on %s", f"{n} {hook}")
    with mock.patch.object(entry.bot, "get_guild", lambda _i: g):
        await cog.tell_staff.coro(cog)
        await cog.tell_staff.coro(cog)
        test.error("broke on %s", "4")
        await cog.tell_staff.coro(cog)
    send = channels[home].send
    text = str(send.call_args.kwargs["embed"].to_dict()) if send.await_count else ""
    check("an error is told to staff once", send.await_count == 1 and "3 times" in text, text)
    check("with secrets hidden", "s3cret" not in text and "[hidden]" in text)
    collector.waiting.clear()


async def weekly_backup_checks():
    cog = entry.bot.get_cog("Backup")
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    g, channels = fake_guild(private=[600])
    with mock.patch.object(entry.bot, "get_guild", lambda _i: g):
        check("no channel, no weekly copy", await cog.weekly_copy(now) is False)
        settings.set_channel("backup", 600)
        check("a private channel gets one", await cog.weekly_copy(now) and channels[600].send.await_count >= 1)
        check("and not again for a week", await cog.weekly_copy(now + timedelta(days=6)) is False)
    g, channels = fake_guild(public=[600])
    with mock.patch.object(entry.bot, "get_guild", lambda _i: g):
        check("nothing if the channel was opened up", await cog.weekly_copy(now + timedelta(days=8)) is False
              and not channels[600].send.await_count)
    settings.set_channel("backup", None)


async def new_job_checks():
    cards = entry.bot.get_cog("MemberCards")
    jobs = {"Tank": [("BAS", 110, None), ("PLD", 100, None)], "Other": [("NEW", 3, None)]}
    base = cards._parse("1", "<html></html>", None)
    page = "".join(f'<li><img data-tooltip="{t}" src="s{n}">{lv}</li>' for n, (t, lv) in enumerate(
        (("Paladin / Gladiator", 100), ("Gladiator", 24), ("Beastmaster (Limited Job)", 50), ("Zephyr", 90), ("Newjob", 1))))
    got = cards._parse("1", f'<div class="character__level__list"><ul>{page}</ul></div>', None)["JobsByRole"]
    got = {r: [(a, lv) for a, lv, _ in v] for r, v in got.items() if v}
    check("jobs are read right, starter classes left out", got == {
        "Tank": [("PLD", 100)], "Phys Ranged": [("ZEP", 90)], "Other": [("BST", 50), ("NEW", 1)]}, got)
    base["JobsByRole"] = jobs
    file = await cards._card_file(base)
    check("a card draws with a job nobody has heard of", Image.open(file.fp).size[0] > 100)


async def backup_checks():
    from cogs import backup as K
    (SCRATCH / "pets").mkdir(exist_ok=True)
    for n in range(3):
        (SCRATCH / "pets" / f"{n}.bin").write_bytes(os.urandom(4000))
    (SCRATCH / "a.json").write_text("{}")
    for n in range(1, 21):
        K.write_snapshot(f"2030-01-{n:02d}")
    names = sorted(p.name for p in K.BACKUP_DIR.iterdir())
    check("two weeks of snapshots are kept", len(names) == K.KEEP and names[-1] == "data-2030-01-20.zip", names)
    cog = entry.bot.get_cog("Backup")
    i = Inter(member(1, admin=True))
    with mock.patch.object(K, "PART_BYTES", 10_000):
        await cog.backup.callback(cog, i)
    raws = [r for _, k in i.said for r in k.get("raw", [])]
    inside = [n for r in raws for n in zipfile.ZipFile(io.BytesIO(r)).namelist()]
    check("backup has everything once, in parts", len(raws) > 1 and {"a.json", "pets/0.bin", "pets/2.bin"} <= set(inside)
          and len(inside) == len(set(inside)) and not any("backups" in n for n in inside), inside)
    check("backup is only shown to the admin", all(k.get("ephemeral") for _, k in i.said))


async def misc_checks():
    from cogs import help as H
    from cogs import onboarding, pet_care
    check("help's channel ids match the cogs", (H.GET_ROLES_CHANNEL_ID, H.PET_CARE_CHANNEL_ID, H.PET_PHOTO_CHANNEL_ID)
          == (onboarding.GET_ROLES_CHANNEL_ID, pet_care.PET_CARE_CHANNEL_ID, pet_care.PET_PHOTO_CHANNEL_ID))
    i = Inter(member(2))
    await entry.on_app_command_error(i, app_commands.CheckFailure())
    check("a refused command answers", "paws" in i.text)
    cog = entry.bot.get_cog("StatusSuggester")
    from cogs import status_suggester as Q
    for want in ([2], []):
        await cog.status_optout.callback(cog, Inter(member(2)))
        check(f"status opt-out toggles to {want}", storage.load_json(Q.OPTOUT_PATH) == want)


async def website_checks():
    from cogs import _site, _site_people as P, _site_server as S, support_tickets as T
    site, tickets = entry.bot.get_cog("Website"), entry.bot.get_cog("SupportTickets")
    g, channels = fake_guild(private=[ids.ADMIN_COMMAND_CHANNEL_ID], public=[ids.TICKET_CHANNEL_ID])
    g.owner_id, g.chunked, g.name = 999, True, "Test"
    ghoul, plain, high = member(61, ids.GHOUL_ROLE_ID, rank=5), member(62, rank=1), member(63, ids.MAMA_CAT_ROLE_ID, rank=9)
    owner, boss = member(ids.OWNER_USER_ID, ids.GHOUL_ROLE_ID, rank=5), member(999, rank=20)
    folk = {m.id: m for m in (ghoul, plain, high, owner, boss)}
    for m in folk.values():
        m.guild = g
    g.get_member.side_effect = folk.get
    sent, answers = [], {}

    async def post(path, **what):
        sent.append((path, what))
        return answers.get(path, {})

    async def run(kind, by=ghoul, **more):
        jid = f"job{len(sent)}-{kind}-{by.id}-{sorted(more.items())}"
        await site.work(g, [{"id": jid, "kind": kind, "by": str(by.id), **more}])
        return site._results.pop(jid)

    with mock.patch.object(_site, "TOKEN", ""), mock.patch.object(site, "sync", mock.AsyncMock()) as sync:
        await site.poll.coro(site)
        check("without a token the website is left alone", sync.await_count == 0)
    with mock.patch.object(_site, "TOKEN", "t"), mock.patch.object(entry.bot, "get_guild", return_value=g), \
            mock.patch.object(tickets.site, "post", post), mock.patch.object(site.site, "post", post), \
            mock.patch.object(entry.bot.get_cog("ModLogs"), "_send_log", mock.AsyncMock()):
        # ── what staff press ──
        got = await run("warn", who="62", reason="spam")
        check("a warning from the website is saved and sent", got["ok"] and plain.send.await_count == 1, got)
        check("and written down as theirs", mod_history.entries(g.id, 62)[-1]["by"] == 61)
        got = await run("warn", who="63", reason="up")
        check("a Ghoul can't reach up from the website", not got["ok"] and not mod_history.entries(g.id, 63), got)
        check("the owner of Mittens can", (await run("warn", by=owner, who="63", reason="up"))["ok"])
        check("but not the server's owner", not (await run("warn", by=owner, who="999", reason="up"))["ok"])
        check("nobody acts for somebody who isn't there", not (await run("warn", by=member(70), who="62", reason="x"))["ok"])
        row = mod_history.entries(g.id, 62)[-1]
        check("a warning that moved isn't removed", not (await run("unwarn", who="62", n="0", at="5"))["ok"])
        check("the right one is", (await run("unwarn", who="62", n="0", at=str(row["at"])))["ok"] and 62 not in mod_history.warned(g.id))
        n = plain.send.await_count
        job = {"id": "twice", "kind": "warn", "by": "61", "who": "62", "reason": "once"}
        await site.work(g, [job])
        site._results.clear()           # as after a restart
        await site.work(g, [job])
        check("a job cut off by a restart isn't done twice", plain.send.await_count == n + 1 and not site._results.pop("twice")["ok"])
        check("a Ghoul can't change settings there", not (await run("switch_set", switch="links", on="0"))["ok"] and settings.is_on("links"))
        check("the owner can", (await run("switch_set", by=owner, switch="links", on="0"))["ok"] and not settings.is_on("links"))
        settings.set_switch("links", True)
        got = await run("setting_save", by=owner, setting="backup", value=str(ids.TICKET_CHANNEL_ID))
        check("a public channel is refused for the backup there too", not got["ok"] and settings.channel_id("backup") is None, got)
        was = lines.pool("status")
        check("a line can be added", (await run("line_add", pool="status", text="on the website now"))["ok"] and lines.pool("status") == [*was, "on the website now"])
        check("and only the right one removed", not (await run("line_remove", pool="status", n="0", was="nope"))["ok"])
        await run("lines_reset", pool="status")
        check("what Mittens can't do is refused", not (await run("kick", who="62"))["ok"])
        ping = S.pinged("hi <@123456789012345678>")
        check("a post pings only who it names", not ping.everyone and [u.id for u in ping.users] == [123456789012345678] and ping.roles == [])
        link = P.link_words({"kind": "invite_dm", "token": "abc"}, "Bob", "Ann")
        check("an invite leads to Cozy's own page, its key after the #", "/admin/invite/?community=cozy#abc>" in link, link)

        await website_setup_checks(g, site, run, ghoul, plain, owner)

        # ── tickets ──
        room = channels[ids.TICKET_CHANNEL_ID]
        room.name, room.send.return_value = "support", mock.MagicMock(id=700)
        await tickets.post_button()
        check("the ticket button is posted", room.send.await_count == 1 and T._state()["panel"]["message"] == 700)
        answers["ticket"] = {"num": 4, "key": "S9"}
        plain.send.return_value = NS(id=801)
        modal = T.TicketModal(tickets)
        modal.subject._value, modal.body._value = "Help", "Private words"
        i = Inter(plain, g)
        i.id = 9
        await modal.on_submit(i)
        staff = channels[ids.ADMIN_COMMAND_CHANNEL_ID].send
        check("a ticket is handed over and numbered", sent[-1][1]["json"]["text"] == "Private words" and "COZY-4" in i.text, i.text)
        check("staff hear of it without what it says", staff.await_count == 1 and "Private" not in str(staff.call_args))
        plain.send.return_value = NS(id=802)
        got = await run("ticket_dm", who="62", key="S9", num=4, title="Help", text="On it")
        check("an answer reaches them", got["ok"] and T._state()["sent"]["802"] == "S9", got)
        say = mock.MagicMock(spec=discord.Message)
        say.guild, say.author, say.type, say.id = None, plain, discord.MessageType.reply, 803
        say.content, say.attachments, say.reference = "thanks", [], NS(message_id=802)
        say.add_reaction = mock.AsyncMock()
        await tickets.on_message(say)
        check("and their reply goes on the same ticket", sent[-1][1]["json"]["to"] == "S9" and say.add_reaction.await_count == 1)
        plain.send.side_effect = forbidden()
        check("closed DMs are said", "closed" in (await run("ticket_dm", who="62", key="S9", num=4, text="hi"))["note"])
        plain.send.side_effect = None
        with mock.patch.object(tickets, "hand_over", mock.AsyncMock(side_effect=_site.Oops("No."))):
            i = Inter(plain, g)
            i.id = 10
            await modal.on_submit(i)
        check("what they wrote comes back if it can't be sent", "Private words" in i.text)


async def server_log_checks():
    """What the log channel got now goes to the website, and waits if that is away."""
    from cogs import _site_log as L
    from scripts import import_server_log as old
    logs, web = entry.bot.get_cog("ModLogs"), entry.bot.get_cog("Website")
    g, who, room = fake_guild_for_logs()
    L._waiting = None
    message = mock.MagicMock(guild=g, channel=room, content="you **are** <@3> `x`", attachments=[], id=5, created_at=discord.utils.utcnow())
    message.author = who
    with mock.patch.object(logs, "_recent_entry", mock.AsyncMock(return_value=None)):
        await logs.on_message_delete(message)
    row = L.waiting()[-1]
    check("a deleted message is kept word for word, with names", dict(map(tuple, row["fields"]))["Message"] == "you **are** @Kit `x`", row)
    check("and who it was, without Discord's shorthand", row["title"] == "Message deleted" and row["kind"] == "messages"
          and row["who"] == str(who.id) and dict(map(tuple, row["fields"]))["Author"] == f"Kit ({who.id})" and "<" not in str(row["fields"]), row)
    check("nothing is posted in Discord", not room.send.await_count)
    await logs._send_log(g, "⚠️ Warning", fields=[("Member", f"<@{who.id}>", True)])
    check("a warning is a staff action", L.waiting()[-1]["kind"] == "staff" and L.waiting()[-1]["title"] == "Warning")
    n = len(L.waiting())
    with mock.patch.object(web, "_state", return_value={}), mock.patch("cogs._site_people.listing", return_value=None):
        g.chunked = False
        with mock.patch.object(web.site, "post", mock.AsyncMock(return_value={"jobs": []})):
            await web.sync(g)
        check("they wait until the website says it has them", len(L.waiting()) == n)
        L._waiting = None
        check("also over a restart", len(L.waiting()) == n)
        with mock.patch.object(web.site, "post", mock.AsyncMock(return_value={"jobs": [], "logged": n})) as post:
            await web.sync(g)
        check("and are then let go of", not L.waiting() and len(post.call_args.kwargs["json"]["log"]) == n)
    was = {"title": "✏️ Message edited", "description": "**Before:**\n```a```\n**After:**\n```b```",
           "fields": [{"name": "Jump", "value": "[Jump to message](https://discord.com/channels/1/2/3)"}]}
    row = old.read({"id": "123456789012", "timestamp": "2026-12-01T10:00:00+00:00"}, was, lambda *_: "")
    check("an old one from the channel reads the same", row["fields"] == [["Before", "a"], ["After", "b"], ["Link", "https://discord.com/channels/1/2/3"]]
          and row["kind"] == "messages" and row["id"] == "123456789012", row)


def fake_guild_for_logs():
    g, who = mock.MagicMock(), mock.MagicMock()
    g.id, who.id, who.display_name = ids.GUILD_ID, 123456789012345678, "Kit"
    who.mention = f"<@{who.id}>"
    g.get_member.side_effect = lambda uid: who if uid in (3, who.id) else None
    room = mock.MagicMock(spec=discord.TextChannel)
    room.id, room.name, room.mention, room.send = 9, "general", "<#9>", mock.AsyncMock()
    g.get_channel_or_thread.side_effect = lambda cid: room if cid == 9 else None
    return g, who, room


async def channel_checks():
    from cogs import _site_channels as C
    from cogs._site import Oops
    role = lambda i: mock.MagicMock(spec=discord.Role, id=i)  # noqa: E731
    everyone, mama, ghoul, gremlin = role(1), role(ids.MAMA_CAT_ROLE_ID), role(ids.GHOUL_ROLE_ID), role(ids.COZY_GREMLINS_ROLE_ID)
    me, asker = mock.MagicMock(id=500, roles=[]), mock.MagicMock(id=7)
    g, ch = mock.MagicMock(default_role=everyone, me=me), mock.MagicMock(spec=discord.TextChannel)
    g.get_role.side_effect = lambda i: {r.id: r for r in (everyone, mama, ghoul, gremlin)}.get(i)
    g.get_member.side_effect = lambda i: {500: me, 7: asker}.get(i)
    g.get_channel.return_value = ch
    ch.id, ch.name, ch.topic, ch.guild, ch.mention = 77, "general", "", g, "#general"
    ch.permissions_for.return_value = discord.Permissions.all()
    first = {gremlin: discord.PermissionOverwrite(send_messages=True, view_channel=True), ghoul: discord.PermissionOverwrite(view_channel=True)}
    ch.overwrites = dict(first)
    ch.overwrites_for.side_effect = lambda t: discord.PermissionOverwrite(**dict(ch.overwrites.get(t) or {}))
    order = []

    async def put(target, *, overwrite, reason):
        order.append(target.id)
        if overwrite is None:
            ch.overwrites.pop(target, None)
        else:
            ch.overwrites[target] = overwrite
    ch.set_permissions, ch.edit = put, mock.AsyncMock()
    bot = mock.MagicMock()
    bot.get_cog.return_value._send_log = mock.AsyncMock()
    run = lambda kind, **more: C.do(bot, g, {"id": "j", "kind": kind, "channel": "77", "by": "7", **more})  # noqa: E731
    writes = lambda t: ch.overwrites[t].send_messages  # noqa: E731
    await run("lock")
    await run("lock")
    check("a locked channel is for staff alone", [writes(t) for t in (everyone, gremlin, mama, ghoul, me)] == [False, False, True, True, True])
    check("Mittens keeps his own way in before shutting it", order[0] == 500 and "77" in C.locked())
    await run("unlock")
    check("unlocking puts it back just as it was", {k: dict(v) for k, v in ch.overwrites.items()} == {k: dict(v) for k, v in first.items()} and not C.locked(), ch.overwrites)
    try:
        await run("unlock")
        again = False
    except Oops:
        again = True
    check("what isn't locked from here is left alone", again)
    await run("slow", seconds="30")
    check("slow mode is set", ch.edit.call_args.kwargs["slowmode_delay"] == 30)
    await run("room_edit", name="general", about_text="hello")
    check("only what changed is sent", set(ch.edit.call_args.kwargs) == {"topic", "reason"})
    ch.permissions_for.return_value = discord.Permissions.none()
    check("a missing permission is said", set(C.refused(ch)) == {"lock", "slow", "edit"})


async def leavers_checks():
    from cogs import _site_leavers as L, _site_past as Q, events as E
    act, now = discord.AuditLogAction, int(datetime.now(timezone.utc).timestamp())
    g = mock.MagicMock()
    g.id, g.me.id = ids.GUILD_ID, 1
    gone = NS(id=222222222222222222, display_name="Kit", name="kit", joined_at=None, roles=[])
    L.note(gone)
    made = lambda eid, action, by, reason, at=now: NS(id=eid, action=action, target=NS(id=gone.id), user=by, reason=reason,  # noqa: E731
                                                      created_at=datetime.fromtimestamp(at, timezone.utc))
    check("somebody who walks out just left", L.everyone()[0]["how"] == "left")
    L.noticed(g, made(1, act.ban, NS(id=9, display_name="Ghoul", name="g"), "spam"))
    L.noticed(g, made(1, act.ban, NS(id=9, display_name="Ghoul", name="g"), "spam"))
    out = L.removed(g)
    check("a ban is written down once, with who and why", [(r["name"], r["how"], r["by"], r["reason"]) for r in out["list"]] == [("Kit", "banned", "Ghoul", "spam")]
          and out["banned"] == [str(gone.id)], out)
    check("and shows on who left", (L.everyone()[0]["how"], L.everyone()[0]["by"]) == ("banned", "Ghoul"))
    L.noticed(g, made(2, act.unban, NS(id=1, display_name="Mittens", name="m"), f"by Cookie ({10 ** 17}): sorry", now + 900))
    out = L.removed(g)
    check("an unban lifts it, in the name of who asked", out["banned"] == [] and (out["list"][0]["by"], out["list"][0]["reason"]) == ("Cookie", "sorry"), out)

    async def each(rows):
        for r in rows:
            yield r
    old = NS(user=NS(id=5, display_name="Old", name="old"), reason="ages ago")
    g.me.guild_permissions = discord.Permissions(view_audit_log=True, ban_members=True)
    g.audit_logs = lambda limit, action: each([made(3, act.kick, NS(id=9, display_name="Ghoul", name="g"), None)] if action is act.kick else [])
    g.bans = lambda limit: each([old])
    await L.catch_up(g)
    await L.catch_up(g)
    out = L.removed(g)
    check("what happened while away is caught up with, once", sorted(r["how"] for r in out["list"]) == ["banned", "banned", "kicked", "unbanned"]
          and out["banned"] == ["5"] and not out["trouble"], out)
    g.me.guild_permissions = discord.Permissions.none()
    await L.catch_up(g)
    check("a missing permission is said", "View Audit Log and Ban Members" in L.removed(g)["trouble"])
    post = discord.Embed(title="Ann", description="**Ann left the server**").set_thumbnail(url=f"https://cdn.discordapp.com/avatars/{10 ** 17}/a.png")
    check("a goodbye post is read back", (L.from_post(post, 5)["id"], L.from_post(post, 5)["name"]) == (str(10 ** 17), "Ann") and not L.from_post(discord.Embed(description="hi"), 5))

    live = {"id": "1", "name": "Raid", "notes": "", "at": now - 60, "ends": 0, "started": True, "thread": "t"}
    Q.compare([live, {**live, "id": "2", "at": now + 9999, "started": False}])
    Q.compare([])
    check("an event that is gone is over, or was cancelled", {e["id"]: e["how"] for e in Q.everything()} == {"1": "ended", "2": "cancelled"}, Q.everything())
    opening = E._opening_post("Raid", "Bring food", 1000, "link")
    rows = Q.from_thread(7, "Raid", "link", opening, E.notes_of(opening), ["🔁 **Raid** will be back:\n• <t:2000:F>\n• <t:3000:F>", "❌ **Raid** on <t:2000:F> has been cancelled."])
    check("older ones are read from their thread", [(e["at"], e["how"], e["notes"]) for e in rows] == [(1000, "ended", "Bring food"), (2000, "cancelled", "Bring food"), (3000, "ended", "Bring food")], rows)


async def website_setup_checks(g, site, run, ghoul, plain, owner):
    """What the staff panel in Discord does, asked for on the website."""
    from cogs import _site_events as V, _site_pets as W, _site_setup as U, events as E, seasonal_avatar as A
    from cogs import onboarding
    from petcare import pet_registry as registry
    raw = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 90, 110)).save(raw, "PNG")
    picture = "0" * 8 + "-0000-0000-0000-" + "0" * 12 + ".png"
    cog, soon = entry.bot.get_cog("EventsCog"), int(datetime.now(timezone.utc).timestamp()) + 7200
    event = mock.MagicMock()
    event.id, event.name, event.status, event.location = 900, "Movie night", discord.EventStatus.scheduled, "Somewhere"
    event.description, event.creator_id, event.user_count, event.url = "Bring snacks", 61, 3, "https://discord.com/events/1/900"
    event.start_time = datetime.fromtimestamp(soon, timezone.utc)
    event.end_time, event.channel_id = event.start_time + timedelta(hours=2), None
    event.end = mock.AsyncMock()
    g.fetch_scheduled_events = mock.AsyncMock(return_value=[event])
    g.fetch_scheduled_event = mock.AsyncMock(return_value=event)
    g.voice_channels, g.forums = [], []

    with mock.patch.object(site.site, "fetch", mock.AsyncMock(return_value=raw.getvalue())):
        # ── events ──
        shown = (await V.picture(g))["natives"][0]
        check("an event is shown with its words and its host", (shown["notes"], shown["at"], shown["keen"], shown["host"])
              == ("Bring snacks", soon, 3, ghoul.display_name), shown)
        with mock.patch.object(cog, "make", mock.AsyncMock(return_value=(NS(id=901), "link", True))) as make:
            got = await run("native_make", name=" Movie  night ", at=str(soon), ends="", notes="x", files=picture)
            told = make.call_args.args
            check("an event can be made, two hours long unless said", got["ok"] and told[1] == "Movie night"
                  and told[4] - told[3] == timedelta(hours=2) and told[5] == raw.getvalue() and told[6] == "cover.png", got)
            check("one that ends first is refused", not (await run("native_make", name="x", at=str(soon), ends=str(soon - 5)))["ok"])
            check("a member can't make one", not (await run("native_make", by=plain, name="x", at=str(soon)))["ok"])
            check("nor is just any role pinged", not (await run("native_make", name="x", at=str(soon), ping="5"))["ok"] and make.await_count == 1)
        check("one in the past is refused, with Mittens' own words", "past" in (await run("native_make", name="x", at="5"))["note"])
        with mock.patch.object(cog, "change", mock.AsyncMock(return_value=True)) as change:
            await run("native_edit", event="900", name="Later", at=str(soon + 60), ends="", notes="x")
            check("moving one keeps its length", change.call_args.args[5] == timedelta(hours=2))
        with mock.patch.object(cog, "repeat", mock.AsyncMock(return_value=([1, 2], ""))) as repeat:
            check("one can be repeated", (await run("native_repeat", event="900", every="2", times="2"))["ok"] and repeat.call_args.args[2:] == (2, 2))
            got = await run("native_repeat", event="900", every="1", times="30")
            await asyncio.gather(*V._adding)
            check("many are added without holding up the rest", got["ok"] and repeat.call_args.args[2:] == (1, 30) and not V.notice, got)
            repeat.return_value = ([1], "Too many")
            await run("native_repeat", event="900", every="1", times="31")
            await asyncio.gather(*V._adding)
            check("and it is said when Discord stops it", "Only 1 of the 31" in V.notice, V.notice)
            check("but not every three weeks", not (await run("native_repeat", event="900", every="3", times="2"))["ok"])
        event.location = "https://discord.com/channels/1/2"
        after = mock.MagicMock()
        after.id, after.name, after.status, after.location = 901, "Movie night", discord.EventStatus.scheduled, event.location
        after.start_time, after.description = event.start_time + timedelta(weeks=1), ""
        g.fetch_scheduled_events.return_value = [event, after]
        with mock.patch.object(cog, "change", mock.AsyncMock(return_value=True)) as change, mock.patch.object(cog, "call_off", mock.AsyncMock()) as off:
            got = await run("native_move", event="900", at=str(soon + 3600), all="1")
            check("a whole series can be moved", got["ok"] and [c.args[4] - c.args[1].start_time for c in change.call_args_list] == [timedelta(hours=1)] * 2, got)
            check("or only the one", (await run("native_move", event="900", at=str(soon + 7200), all=""))["ok"] and change.await_count == 3)
            check("or called off", (await run("native_cancel_all", event="900"))["ok"] and off.await_count == 2)
            check("never into the past", not (await run("native_move", event="900", at="5"))["ok"])
        with mock.patch.object(cog, "call_off", mock.AsyncMock(side_effect=E.EventProblem("No **way**."))):
            check("what stops it is said plainly", (await run("native_cancel", event="900"))["note"] == "No way.")

        # ── pets ──
        with mock.patch.object(entry.bot.get_cog("PetCare"), "_schedule_repost", mock.MagicMock()):
            got = await run("pet_add", who="62", name="Biscuit", species="cat", like="Loud", files=picture)
            pet = registry.find_by_name(ids.GUILD_ID, "Biscuit", 62)
            check("a pet can be added for somebody", got["ok"] and pet and pet.species == "cat" and len(pet.album) == 1, got)
            check("and only once by that name", not (await run("pet_add", who="62", name="biscuit", files=picture))["ok"])
            check("it can be given to somebody else", (await run("pet_owner", pet=pet.pet_id, who="61"))["ok"]
                  and registry.get_pet(ids.GUILD_ID, pet.pet_id).owner_id == 61)
            check("its bio can be changed", (await run("pet_edit", pet=pet.pet_id, name="Bisc", like="Quiet"))["ok"]
                  and registry.get_pet(ids.GUILD_ID, pet.pet_id).known_for == "Quiet")
            W.held, kept = None, []

            async def keep(path, **what):
                kept.append((path, what["params"]["id"], what["data"][8:12]))
                return {}
            with mock.patch.object(site.site, "ask", mock.AsyncMock(return_value={"held": ["gone"]})), mock.patch.object(site.site, "post", keep):
                await W.send_pictures(site.site)
                await W.send_pictures(site.site)
            mine = next(p for p in W.picture(g)["list"] if p["id"] == pet.pet_id)
            check("its photos are sent, once each, as the page wants them", mine["seen"] and mine["album"][0]["seen"]
                  and len(kept) == len(W.held) and all(k[0] == "pet" and k[2] == b"WEBP" for k in kept), kept)
            check("it can be removed", (await run("pet_remove", pet=pet.pet_id))["ok"] and not registry.get_pet(ids.GUILD_ID, pet.pet_id))

        # ── his picture ──
        face = entry.bot.get_cog("SeasonalAvatar")
        first, last = "2031-09-10", "2031-09-11"
        check("a Ghoul can't change his picture", not (await run("avatar_add", key="party", start=first, end=last, files=picture))["ok"])
        got = await run("avatar_add", by=owner, key="Party", start=first, end=last, files=picture)
        check("the owner can add one for some days", got["ok"] and ("party", A.parse_day(first), A.parse_day(last)) in A.custom_windows(), got)
        check("and it is on the page", any(c["key"] == "party" and c["added"] for c in U._avatar(mock.MagicMock(get_cog=lambda n: face, user=None))["coming"]))
        check("days that are taken are refused", "taken" in (await run("avatar_add", by=owner, key="other", start=first, end=last, files=picture))["note"])
        with mock.patch.object(face, "_apply", mock.AsyncMock(return_value=("party", True, "x"))) as apply:
            check("one can be held", (await run("avatar_set", by=owner, key="party"))["ok"] and apply.call_args.kwargs == {"set_override": "party", "force": True})
            check("and given back to the calendar", (await run("avatar_set", by=owner, key=""))["ok"] and apply.call_args.kwargs == {"clear_override": True})
        check("an added one can go", (await run("avatar_remove", by=owner, key="party"))["ok"] and "party" not in A.known_keys())
        check("a built-in one can't", not (await run("avatar_remove", by=owner, key=A.DEFAULT_KEY))["ok"])

        # ── menus, panels and the backup ──
        role = mock.MagicMock(spec=discord.Role)
        role.id, role.name, role.managed, role.permissions = 4242, "Movie nights", False, discord.Permissions.none()
        role.is_default.return_value, role.guild = False, g
        role.__ge__ = lambda *_: False
        before = onboarding.activity_roles()
        with mock.patch.object(g, "get_role", mock.MagicMock(return_value=role)), \
                mock.patch.object(entry.bot.get_cog("WelcomeSetup"), "refresh_role_menus", mock.AsyncMock(return_value=True)):
            check("a Ghoul can't change the role menus", not (await run("menu_add", menu="activities", role="4242"))["ok"])
            check("the owner can add to one", (await run("menu_add", by=owner, menu="activities", role="4242"))["ok"]
                  and onboarding.activity_roles() == [*before, ("Movie nights", 4242)])
            check("and take it off", (await run("menu_remove", by=owner, menu="activities", role="4242"))["ok"] and onboarding.activity_roles() == before)
            role.permissions = discord.Permissions(kick_members=True)
            check("never one with staff powers", "staff powers" in (await run("menu_add", by=owner, menu="activities", role="4242", again="1"))["note"])
        got = await run("post_again", by=owner, post="doors")
        check("the gate says when it can't be posted", not got["ok"] and "landing zone gate" in got["note"], got)
        check("a Ghoul can't have the backup", not (await run("backup_send"))["ok"] and not ghoul.send.await_count)
        owner.send.reset_mock()
        got = await run("backup_send", by=owner)
        check("the owner gets it in a DM", got["ok"] and owner.send.call_args.kwargs["file"].filename.endswith(".zip"), got)
        with mock.patch.object(entry.bot.get_cog("FFXIVResets"), "_post_embed", mock.AsyncMock()) as sent:
            got = await run("reset_test")
            check("staff output goes to the command channel once the panel's is gone",
                  got["ok"] and sent.call_args.kwargs["channel_id"] == ids.ADMIN_COMMAND_CHANNEL_ID, got)
        rows = P_past(g)
        check("past time outs are on the page", rows and rows[0]["what"].startswith("Timed out for"), rows)


def P_past(g):
    from cogs import _site_people as P
    mod_history.record(g.id, 62, "timeout", 61, "noise", "10 minutes")
    return P._past(g, mod_history.everybody(g.id)[62])


async def main():
    log = logging.getLogger("discord")
    log.setLevel(logging.ERROR)
    await entry.bot._async_setup_hook()     # what login does before loading cogs
    # Background loops would wait for a login that never comes.
    with mock.patch("discord.ext.tasks.Loop.start"), \
            mock.patch.object(entry.bot, "wait_until_ready", mock.AsyncMock(side_effect=asyncio.CancelledError)):
        await entry.load_all_cogs()
        await asyncio.sleep(0)      # let each cog's start-up task reach that and stop
    wanted = {f"cogs.{p.stem}" for p in (pathlib.Path(entry.__file__).parent / "cogs").glob("*.py") if p.name[0] != "_"}
    check("every cog loads", wanted <= set(entry.bot.extensions), wanted - set(entry.bot.extensions))
    commands_ = entry.bot.tree.get_commands()
    for cmd in commands_:
        cmd.to_dict(entry.bot.tree)
    check("commands serialise", len(commands_) > 10)
    print("     commands:", " ".join(sorted(c.name for c in commands_)))
    for part in (undefined_names, storage_checks, image_checks, lines_checks, xfix_checks, mod_checks, server_log_checks, channel_checks, leavers_checks,
                 birthday_checks, event_checks, role_checks, panel_checks, permission_checks,
                 ship_checks, wall_checks, event_create_checks, panel_event_checks, settings_checks,
                 report_checks, levelup_checks, profile_checks, alert_checks, weekly_backup_checks, new_job_checks,
                 backup_checks, misc_checks, website_checks):
        try:
            result = part()
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            traceback.print_exc()
            check(part.__name__, False, "raised")
    for name in list(entry.bot.extensions):
        await entry.bot.unload_extension(name)


asyncio.run(main())
print(f"\n{len(fails)} failed" if fails else "\nall good")
sys.exit(bool(fails))

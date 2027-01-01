# cogs/website.py
# -*- coding: utf-8 -*-
"""Cozy's side of the admin panel on wonderlandmayhem.com.

Every few seconds it hands over what changed in the server, collects whatever
staff pressed on the page, does it, and says how it went. The website decides
who may open the page and ask for what. What Discord and Mittens allow is
checked again here, in the name of whoever asked.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord.ext import commands, tasks

from cogs import _site, _site_channels, _site_events, _site_leavers, _site_log, _site_past, _site_people, _site_pets, _site_server, _site_setup
from cogs._site import Oops
from common import ids, storage

log = logging.getLogger("cozy.site")

POLL_SECONDS = 10
# The page says Mittens is away when this goes quiet, so it is sent even when
# nothing has changed.
STATE_EVERY = 5 * 60
LOOK_EVERY = 15 * 60
DONE_PATH = storage.DATA_DIR / "site_jobs.json"
MOST_DONE = 100


class Website(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.site = _site.Website()
        # Answers by job id, kept until the website has them.
        self._results: dict[str, dict[str, Any]] = {}
        self._sent: dict[str, Any] = {}
        self._sent_at = 0.0
        self._trouble: list[dict[str, Any]] = []
        self._looked_at = 0.0
        self._quiet = False
        self._unread: set[str] = set()

    async def cog_load(self) -> None:
        self.poll.start()

    async def cog_unload(self) -> None:
        self.poll.cancel()
        await self.site.close()

    # ── what the page shows ───────────────────────────────────────────────

    def _look(self, guild: Any) -> None:
        from staffpanel.settings_screens import troubles  # noqa: PLC0415  (the page must work without it)
        self._trouble = [
            {"kind": "unsure", "title": "Something needs a look", "text": f"{t}.", "link": "", "when": 0}
            for t in troubles(self.bot, guild)
        ]
        newest = self._newest_backup()
        if newest and datetime.now(timezone.utc) - newest > timedelta(days=2):
            self._trouble.append({"kind": "backup", "text": "The daily backup hasn't been made lately.", "link": "", "when": 0})
        self._looked_at = time.time()

    @staticmethod
    def _newest_backup() -> Any:
        from cogs import backup  # noqa: PLC0415
        made = sorted(backup.BACKUP_DIR.glob("data-*.zip"))
        return datetime.fromtimestamp(made[-1].stat().st_mtime, timezone.utc) if made else None

    def _state(self, guild: Any) -> dict[str, Any]:
        if time.time() - self._looked_at > LOOK_EVERY:
            self._look(guild)
        newest = self._newest_backup()
        return {
            "todo": self._trouble, "backup": newest.isoformat() if newest else "", "parts": [],
            "channels": _site_server.postable(guild),
            "emojis": [
                {"id": str(e.id), "name": e.name, "animated": e.animated}
                for e in sorted(guild.emojis, key=lambda e: e.name.lower()) if e.is_usable()
            ],
            "categories": [], "resources": [], "enquiries": [], "suggestions": [],
        }

    # ── what the page asks for ────────────────────────────────────────────

    async def _do(self, guild: Any, job: dict[str, Any]) -> str:
        kind, tickets = job.get("kind"), self.bot.get_cog("SupportTickets")
        if kind == "ticket_dm":
            if tickets is None:
                raise Oops("The ticket part isn't running.")
            return await tickets.deliver(guild, job)
        if kind == "assigned_dm":
            return await _site_people.send_assigned(guild, job)
        if kind in _site_people.LINKS:
            return await _site_people.send_link(guild, job, tickets)
        if kind == "post":
            return await _site_server.post(guild, self.site, job)
        if kind in _site_people.KINDS:
            return await _site_people.do(self.bot, guild, job)
        for part in (_site_events, _site_pets, _site_setup):
            if kind in part.KINDS:
                return await part.do(self.bot, guild, self.site, job)
        if kind in _site_channels.KINDS:
            return await _site_channels.do(self.bot, guild, job)
        if kind in _site_server.KINDS:
            return await _site_server.do(self.bot, guild, job)
        if kind == "look":
            self._looked_at = 0.0
            return "Checked everything again."
        if kind == "backup":
            from cogs import backup  # noqa: PLC0415
            today = datetime.now(timezone.utc).date().isoformat()
            if not await asyncio.to_thread(backup.write_snapshot, today, again=True):
                raise Oops("There's nothing saved yet to back up.")
            self._looked_at = 0.0
            return "Backed up."
        raise Oops("Mittens can't do that.")

    async def work(self, guild: Any, jobs: list[dict[str, Any]]) -> bool:
        """Do what is new. True if anything was."""
        new = [j for j in jobs if j["id"] not in self._results]
        for job in new:
            # Written down first. One that comes round again was cut off by a
            # restart, and doing it twice could warn or delete twice.
            begun = storage.load_json(DONE_PATH, default=[])
            begun = begun if isinstance(begun, list) else []
            try:
                if job["id"] in begun:
                    raise Oops("Mittens restarted in the middle of that. Check whether it went through before trying again.")
                if not storage.save_json(DONE_PATH, [*begun, job["id"]][-MOST_DONE:]):
                    raise Oops("Mittens can't save anything just now, so nothing was done.")
                note, ok = await self._do(guild, job), True
            except Oops as exc:
                note, ok = str(exc).replace("**", "").replace("`", ""), False
            except discord.Forbidden:
                note, ok = "Discord won't let Mittens do that.", False
            except discord.HTTPException as exc:
                # The text only: what was being sent can have somebody's link in it.
                note, ok = f"Discord wouldn't take it: {exc.text or exc.status}", False
            except Exception:
                log.exception("the page asked for %s, and it failed", job.get("kind"))
                note, ok = "Something went wrong. The log says what.", False
            self._results[job["id"]] = {"id": job["id"], "ok": ok, "note": note}
        return bool(new)

    # ── the round trip ────────────────────────────────────────────────────

    async def _server(self, guild: Any) -> dict[str, Any]:
        """One part that can't be read leaves the others to be shown."""
        out = _site_server.picture(self.bot, guild)
        for name, look in (
            ("events", lambda: _site_events.picture(guild)),
            ("pets", lambda: asyncio.to_thread(_site_pets.picture, guild)),
            ("setup", lambda: asyncio.to_thread(_site_setup.picture, self.bot, guild)),
        ):
            try:
                more = await look()
                self._unread.discard(name)
            except Exception:
                if name not in self._unread:        # once, and not every ten seconds
                    log.exception("could not read the %s for the admin panel", name)
                self._unread.add(name)
                continue
            out.update({"pets": more} if name == "pets" else more)
        return out

    async def sync(self, guild: Any) -> list[dict[str, Any]]:
        now = {
            "state": self._state(guild), "members": _site_people.listing(self.bot, guild),
            "server": await self._server(guild) if guild.chunked else None,
        }
        late = time.time() - self._sent_at > STATE_EVERY
        news = {k: v for k, v in now.items() if v is not None and (v != self._sent.get(k) or (k == "state" and late))}
        logged = _site_log.waiting()
        body = {"results": list(self._results.values()), **news, **({"log": logged} if logged else {})}
        if "state" in body:
            body["state"] = {**body["state"], "at": int(time.time())}
        answer = await self.site.post("sync", json=body)
        if logged and answer.get("logged"):
            _site_log.sent(logged)
        self._sent.update(news)
        if "state" in news:
            self._sent_at = time.time()
        for result in body["results"]:
            self._results.pop(result["id"], None)
        return answer.get("jobs", [])

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll(self) -> None:
        guild = self.bot.get_guild(ids.GUILD_ID)
        if not _site.TOKEN or guild is None:
            return
        try:
            if await self.work(guild, await self.sync(guild)):
                await self.sync(guild)
            # After everything that somebody is waiting for.
            await _site_pets.send_pictures(self.site)
            self._quiet = False
        except Oops:
            self._quiet = True      # _site has said so in the log
        except Exception:
            # Once, and not six times a minute until it is mended.
            if not self._quiet:
                log.exception("could not keep the admin panel up to date")
            self._quiet = True

    @poll.before_loop
    async def _before(self) -> None:
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(ids.GUILD_ID)
        if guild is None:
            return
        for what, look in (("who left", _site_leavers.fill), ("who was banned", _site_leavers.catch_up), ("the past events", _site_past.fill)):
            try:
                await look(guild)
            except Exception:
                log.exception("could not read back %s", what)

    # ── what has to be written down as it happens ─────────────────────────

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.guild.id == ids.GUILD_ID:
            _site_leavers.note(member)

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        if entry.guild.id == ids.GUILD_ID:
            _site_leavers.noticed(entry.guild, entry)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Website(bot))

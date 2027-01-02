"""Ties everything together and runs the tasks. Button taps are resolved here, without an LLM."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import shutil
from collections import defaultdict
from datetime import timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx
from langchain_core.messages import HumanMessage

from ..agents.archivist import Archivist
from ..agents.checker import Checker
from ..agents.nino import Context, converse, create_nino
from ..agents.host import Host
from ..agents.mediator import Mediator
from ..agents.writer import Writer
from ..agents import prompts
from ..agents.photo_editor import PhotoEditor
from ..agents.podcaster import Podcaster
from ..agents.reporter import Reporter, SearchDown
from .. import bubbles, costs, interest, language, leads, links, stories, trace
from ..community import Community
from ..config import Config
from ..db import Database, now, iso, new_id
from ..groups import Groups
from ..language import tr
from ..llm import LLM
from ..memory import Memory
from ..news import News
from ..render import Renderer
from ..transcribe import Ears
from ..voice import Voice
from ..whatsapp import Incoming, WhatsApp
from . import edition, fact_check, group, onboarding, podcast

log = logging.getLogger(__name__)
PAUSE = 1.5  # seconds between two messages: WhatsApp may swap messages sent together
NEWS_KEPT = timedelta(days=3)  # how late a held edition is still worth delivering
MORE_A_DAY = 3  # extra editions: each one costs as much as the one of the day

_SHOW = re.compile(r"\W*(eu )?(quero( ver)?|mostra|manda|sim|show( me)?|yes)( sim| please| por favor)?\W*", re.I)
_ASKS_TASTE = re.compile(r"acompanh|tema|assunto|interess|curte|gosta|follow|subject|topic|into|like", re.I)


class Core:
    def __init__(self, cfg: Config, db: Database, memory: Memory, llm: LLM, web: News, whatsapp: WhatsApp, render: Renderer, voice: Voice, groups: Groups | None = None, community: Community | None = None, ears: Ears | None = None):
        self.cfg, self.db, self.memory, self.llm, self.whatsapp, self.render = cfg, db, memory, llm, whatsapp, render
        self.reporter, self.checker = Reporter(llm, web), Checker(llm)
        self.writer, self.archivist = Writer(llm, render), Archivist(llm, memory, db)
        self.host, self.photo_editor = Host(llm), PhotoEditor(llm)
        db.timezone = cfg.timezone
        self.mediator, self.groups, self.community = Mediator(llm), groups, community
        self.podcaster, self.voice, self.ears = Podcaster(llm), voice, ears
        self.wake = asyncio.Event()
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._agents: dict[str, object] = {}  # one per language

    # ── helpers ──
    def lock(self, reader: str) -> asyncio.Lock:
        return self._locks[reader]

    def today(self) -> str:
        return now().astimezone(ZoneInfo(self.cfg.timezone)).date().isoformat()

    def save_image(self, jpg: bytes) -> str:
        return self.save_media(jpg, "jpg")

    def save_media(self, content: bytes, extension: str) -> str:
        """Unguessable name: the folder is public so that WhatsApp can download from it."""
        self.cfg.media.mkdir(parents=True, exist_ok=True)
        name = f"{new_id()}{new_id()}.{extension}"
        (self.cfg.media / name).write_bytes(content)
        return name

    def url(self, name: str) -> str:
        return f"{self.cfg.public_url.rstrip('/')}/media/{name}"

    def request_edition(self, reader: str, first: bool = False) -> bool:
        """The first one goes out as soon as somebody arrives. Before the hour of the edition it belongs to the day before, so it does not
        take the place of the one of that morning."""
        day, local = self.today(), now().astimezone(ZoneInfo(self.cfg.timezone))
        if first and local.hour < self.cfg.edition_hour:
            day = (local.date() - timedelta(days=1)).isoformat()
        ok = self.db.enqueue("edition", reader, {"day": day, **({"first": True} if first else {})}, dedupe=f"edition:{reader}:{day}")
        self.wake.set()
        return ok

    def request_more(self, reader: str, subjects: list[str]) -> str:
        """Another edition right now, for who asked. Returns what is true, for the agent to say: making, edition (the one of the day is still to come), busy or limit."""
        day = self.today()
        if self.request_edition(reader):
            return "edition"
        if self.db.one("SELECT 1 FROM tasks WHERE reader=? AND kind IN ('edition','more_news') AND status IN ('pending','running')", reader):
            return "busy"
        k = self.db.one("SELECT COUNT(*) c FROM tasks WHERE reader=? AND kind='more_news' AND json_extract(data,'$.day') LIKE ?", reader, f"{day}#%")["c"]  # type: ignore[index]
        if k >= MORE_A_DAY:
            return "limit"
        self.db.enqueue("more_news", reader, {"day": f"{day}#{k + 1}", "subjects": subjects}, dedupe=f"more:{reader}:{day}:{k + 1}")
        self.wake.set()
        return "making"

    async def stay_awake(self, minutes: int) -> None:
        await keep_sprite_awake(minutes)

    async def tell(self, reader: dict, text: str) -> None:
        text, _ = links.extract(text)
        if not text:
            return
        await self.whatsapp.text(reader["phone"], text)
        self.db.say(reader["id"], "nino", text)

    async def show(self, reader: dict, text: str, urls: list[tuple[str, str]], image: str | None = None, before: list[str] = []) -> None:
        """A message with its links as buttons. urls: (address, text of its message). The first one goes with `text`, under the image;
        WhatsApp takes one link button per message, so each of the others is a short message of its own.
        `before` are messages of the same answer that go first, one by one."""
        phone, ours = reader["phone"], self.cfg.site_url.rstrip("/") + "/"
        text, _ = links.extract(text)
        unique: dict[str, str] = {}
        for url, label in urls:
            if url:
                unique.setdefault(url, links.extract(label)[0])
        urls = list(unique.items())
        said = "\n".join(["\n\n".join([*before, text]), *(u for u, _ in urls)])  # one answer in the history; the agent still needs the addresses
        for k, t in enumerate(before):
            try:
                await self.whatsapp.text(phone, t)
            except httpx.HTTPError as ex:
                if not k:
                    raise
                log.warning("part of an answer not sent: %s", type(ex).__name__)  # repeating the task would send the others twice
            await asyncio.sleep(PAUSE)

        async def plain(t: str) -> None:
            await (self.whatsapp.image(phone, image, t) if image else self.whatsapp.text(phone, t))

        try:
            await self._main(phone, text, urls, image, plain, ours)
        except httpx.HTTPError as ex:
            if not before:
                raise
            log.warning("end of an answer not sent: %s", type(ex).__name__)
        self.db.say(reader["id"], "nino", said)
        for url, t in urls[1:]:
            await asyncio.sleep(PAUSE)
            try:
                await self.whatsapp.link(phone, t or tr("Another source.", "Outra fonte."), links.button(url, ours), url)
            except httpx.HTTPError as ex:  # the main message is out: repeating the task would send it twice
                log.warning("extra link not sent: %s", type(ex).__name__)

    async def _main(self, phone: str, text: str, urls: list[tuple[str, str]], image: str | None, plain: Callable[[str], Awaitable[None]], ours: str) -> None:
        if not urls:
            return await plain(text)
        (url, _), body = urls[0], text
        if not image and len(text) > 1024:  # more than a message with a button holds
            await self.whatsapp.text(phone, text)
            body = tr("The source:", "A fonte:")
        try:
            await self.whatsapp.link(phone, body or tr("Here it is:", "Aqui está:"), links.button(url, ours), url, image)
        except httpx.HTTPStatusError as ex:
            log.warning("link button refused (%s): sending the message without the URL", ex.response.status_code)
            await plain(body or tr("the link is unavailable right now.", "o link está indisponível agora."))

    # ── incoming ──
    def receive(self, e: Incoming, key: str) -> bool:
        """Records and returns at once. The work waits in the queue, which survives a restart."""
        if self.cfg.allowed_phones and e.phone not in self.cfg.allowed_phones:
            return False
        with self.db.transaction():
            added = [self.db.run("INSERT OR IGNORE INTO events(key,at) VALUES(?,?)", c, iso(now())).rowcount for c in {key, e.id}]
            if not all(added):
                return False
            reader, _ = self.db.reader(e.phone, e.name)
            self.db.run("UPDATE readers SET last_incoming=? WHERE phone=?", iso(now()), e.phone)
            self.db.enqueue("incoming", reader["id"], {"e": e.__dict__})
        self.wake.set()
        return True

    # ── clock ──
    def tick(self) -> dict:
        """Called by the external alarm clock and by an internal loop. Safe to repeat: nothing is duplicated."""
        local = now().astimezone(ZoneInfo(self.cfg.timezone))
        n = {"editions": 0, "fact_checks": 0}
        if local.hour >= self.cfg.edition_hour:
            for l in self.db.all("SELECT id FROM readers WHERE active=1 AND onboarding_status='done'"):
                n["editions"] += self.request_edition(l["id"])
        for a in self.db.all("SELECT a.id,a.reader,a.checks FROM fact_checks a JOIN readers l ON l.id=a.reader "
                                  "WHERE a.status='open' AND l.active=1 AND a.next_check<=?", iso(now())):
            n["fact_checks"] += self.db.enqueue("recheck", a["reader"], {"id": a["id"]}, dedupe=f"recheck:{a['id']}:{a['checks']}")
        if self.community and self.community.on and 0 <= self.cfg.group_hour <= local.hour:
            self.db.enqueue("group_match", None, dedupe=f"group_match:{self.today()}")
        self.db.cleanup()
        self.wake.set()
        return n

    # ── execution ──
    async def execute(self, t: dict) -> None:
        if t["kind"].startswith("group_"):  # belongs to a group, not to one reader
            costs.task(t["kind"], t["id"], None)
            return await group.execute(self, t)
        reader = self.db.by_id(t["reader"]) if t["reader"] else None
        if not reader:
            return
        if not reader["active"] and t["kind"] != "incoming":
            return
        costs.task(t["kind"], t["id"], reader["id"])
        language.use(reader["language"])  # everything below, agents included, speaks it
        d = t["data"]
        if t["kind"] == "incoming":
            async with self._locks[reader["id"]]:
                await self._incoming(reader, Incoming(**d["e"]))
        elif t["kind"] in ("release_news", "welcome_read", "welcome_checks", "welcome_go"):
            async with self.lock(reader["id"]):
                reader = self.db.by_id(reader["id"])
                if not reader or not reader["active"]:
                    return
                if t["kind"] == "release_news":
                    await edition.send_news(self, reader, d["edition"])
                elif t["kind"] == "welcome_go":
                    await onboarding.go(self, reader)
                else:
                    await onboarding.follow_up(self, reader, d)
        elif t["kind"] == "archive":
            await self.archivist.archive(reader["id"])
        elif t["kind"] == "edition":
            with trace.record(self.db, reader["id"], t["kind"], d["day"]):
                await edition.make(self, reader, d["day"], last=t["attempts"] >= 3)
        elif t["kind"] == "more_news":
            with trace.record(self.db, reader["id"], t["kind"], d["day"]):
                await edition.make_more(self, reader, d["day"], d["subjects"])
        elif t["kind"] == "game":
            await edition.single_game(self, reader, d["kind"])
        elif t["kind"] == "challenge":
            await edition.make_challenge(self, reader["id"], d["edition"])
        elif t["kind"] == "podcast":
            await keep_sprite_awake(45)  # longer than the usual 15 minutes: many turns, then the recording
            await podcast.make(self, reader, d["story"], d["format"])
        elif t["kind"] == "audio_game":
            await edition.game_after_audio(self, reader, d["story"], d["format"])
        elif t["kind"] == "check_claim":
            await fact_check.start(self, reader, d["text"], t["id"], asked=d.get("asked", False))
        elif t["kind"] == "recheck":
            await fact_check.recheck(self, reader, d["id"])

    async def report_failure(self, t: dict) -> None:
        """After the last attempt, tells the person who asked."""
        texts = {"incoming": ("I tripped and could not answer. Can you send it again?", "Tropecei aqui e não consegui responder. Pode mandar de novo?"),
                  "check_claim": ("I could not check that one now. Forward it again in a while.", "Não consegui apurar essa agora. Me encaminhe de novo daqui a pouco."),
                  "game": ("The game did not work out this time. Try again in a while.", "O jogo não saiu desta vez. Tente de novo daqui a pouco."),
                  "podcast": ("The audio did not work out this time. Tap the button again in a while.", "O áudio não saiu desta vez. Toque no botão de novo daqui a pouco."),
                  "more_news": ("My search is not working right now. Ask me again in a while.", "Minha busca não está funcionando agora. Me peça de novo daqui a pouco."),
                  "edition": ("No edition today: I found no story that passed the check. Back tomorrow.",
                              "A edição de hoje não saiu: não achei notícia que passasse na checagem. Amanhã eu volto.")}
        reader = self.db.by_id(t["reader"]) if t["reader"] else None
        if reader and t["kind"] in texts and self.db.window_open(reader["id"]):
            language.use(reader["language"])
            try:
                await self.tell(reader, tr(*texts[t["kind"]]))
            except Exception as ex:
                log.warning("could not send the failure notice either: %s", type(ex).__name__)

    async def _incoming(self, reader: dict, e: Incoming) -> None:
        command = e.text.strip().casefold().rstrip(".!") if e.kind == "text" else ""
        if not reader["active"]:  # silenced by "It wasn't me": writing to us undoes it
            self.db.run("UPDATE readers SET active=1 WHERE id=?", reader["id"])
        await self.whatsapp.mark_read(e.id)
        await self.memory.ensure(reader["id"])
        # whatever was held while the window was closed
        waiting = self.db.one("SELECT 1 FROM held WHERE reader=? AND kind='news'", reader["id"])
        await self.deliver_held(reader)
        if waiting and e.kind == "text" and _SHOW.fullmatch(e.text):  # the cards were the answer
            return self.db.say(reader["id"], "reader", e.text)
        seal, e.text = leads.unseal(e.text)
        if seal or e.button == "hi:start" or (e.kind == "text" and not e.forwarded and not self._looks_forwarded(e.text)):
            if lead := leads.find(self.db, reader["phone"], seal):  # they already told the site what they want
                return await onboarding.from_site(self, reader, lead, e.text)
        if e.kind == "button":
            return await self._button(reader, e)
        if command in language.COMMANDS and not onboarding.waiting(self, reader["id"]):
            return await onboarding.switch(self, reader, language.COMMANDS[command])
        if e.kind == "image" and e.media:
            e.text = (await self._read_image(e)) or e.text
            if e.text:
                e.forwarded = True
        if not e.text.strip():
            return await self.tell(reader, tr("I cannot read that format. Send text, a short audio or a clear screenshot.",
                                              "Não consegui entender esse formato. Me mande em texto, áudio curto ou um print legível."))
        self.db.say(reader["id"], "reader", ("[forwarded] " if e.forwarded else "") + e.text)
        # An introduction can be a long voice note. Only explicit forwards and URLs take priority here.
        introducing = onboarding.pending(self, reader["id"]) and not onboarding.waiting(self, reader["id"])
        if e.forwarded or (self._looks_forwarded(e.text) and (not introducing or e.text.strip().startswith("http"))):
            self.db.enqueue("check_claim", reader["id"], {"text": e.text})  # starts with triage: what is not worth checking comes back as conversation
            self.wake.set()
            return
        listen = re.fullmatch(r"(?:ouvir|listen):\s*([A-Za-z0-9_-]{20,64})", e.text.strip(), re.IGNORECASE) if e.kind == "text" else None
        if listen:
            story = stories.by_token(self.db, listen[1])
            if story and story["reader"] == reader["id"] and story["sent"]:
                return await podcast.choose(self, reader, story["id"])
            return await self.tell(reader, tr(*edition.GONE))
        if onboarding.pending(self, reader["id"]):
            return await onboarding.message(self, reader, e.text)
        if not await edition.typed_choice(self, reader, e.text):
            await self.converse(reader)

    @staticmethod
    def _looks_forwarded(t: str) -> bool:
        """Kapso does not document the forwarded flag. A long text or a bare link goes through triage too."""
        s = t.strip()
        return len(s) > 280 or (s.startswith("http") and len(s.split()) == 1)

    async def converse(self, reader: dict) -> None:
        agent = self._agents.get(language.current()) or self._agents.setdefault(language.current(), create_nino(self.llm.chat("agent"), self.memory.store))
        interests = await interest.refresh(self.db, self.memory, reader["id"])
        ask = interest.unasked(self.db, reader["id"])
        wide, blank = interest.broad(interests) if ask else [], ask and interest.unknown(interests)
        with costs.step("agent", "Conversation"):
            r, opened = await converse(agent, Context(reader["id"], self), self.db.conversation(reader["id"]))
        if any(p.startswith("/stories/") for p in opened):  # they talked about a story: that is interest too
            stories.mark_asked(self.db, reader["id"], [s["id"] for s in stories.activity(self.db, reader["id"]) if interest.path(s) in opened])
        text, urls = links.extract(r or tr("I got lost. Can you say it another way?", "Me perdi aqui. Pode dizer de outro jeito?"))
        if "?" in text and (any(w.casefold() in text.casefold() for w in wide) or blank and _ASKS_TASTE.search(text)):  # once is enough
            interest.mark_asked(self.db, reader["id"])
        *before, text = bubbles.split(text) or [""]
        titles = {s["data"]["url"]: s["data"]["headline"] for s in stories.activity(self.db, reader["id"])} if len(urls) > 1 else {}
        await self.show(reader, text, [(u, links.lead(titles.get(u, ""))) for u in urls], before=before)
        self.db.enqueue("archive", reader["id"])
        self.wake.set()

    async def _read_image(self, e: Incoming) -> str:
        try:
            b, kind = await self.whatsapp.download(e.media)
            with costs.step("agent", "ReadImage"):
                r = await self.llm.chat("agent").ainvoke([HumanMessage([
                    {"type": "text", "text": prompts.TRANSCRIBE + (f"\n<message>\nCaption: {e.text}\n</message>" if e.text else "")},
                    {"type": "image_url", "image_url": {"url": f"data:{kind};base64,{base64.b64encode(b).decode()}"}}])])
            return str(r.text).strip()
        except Exception as ex:
            log.warning("image not read: %s", type(ex).__name__)
            return ""

    async def _button(self, reader: dict, e: Incoming) -> None:
        self.db.say(reader["id"], "reader", f"[tapped “{e.text}”]")
        p = e.button.split(":")
        if p[0] == "hi":
            return await onboarding.button(self, reader, e)
        elif p[0] == "lang" and p[-1] in language.NAMES:
            return await onboarding.switch(self, reader, p[-1])
        elif p[0] == "skip" and len(p) == 2:
            return await edition.skip(self, reader, p[1])
        elif p[0] == "game" and len(p) == 3:
            return await edition.respond(self, reader, p[1], p[2])
        elif p[0] in ("like", "dislike") and len(p) == 2:
            return await edition.react(self, reader, p[1], "more" if p[0] == "like" else "less")
        elif p[0] == "read" and len(p) == 2:
            return await edition.open_story(self, reader, p[1])
        elif p == ["listen", "today"]:
            return await edition.listen_today(self, reader)
        elif p[0] == "listen" and len(p) == 2:
            return await podcast.choose(self, reader, p[1])
        elif p[0] == "listen" and len(p) == 3 and p[1] in podcast.FORMATS:
            return await podcast.button(self, reader, p[1], p[2])
        elif p[0] == "play" and p[-1] in ("fake", "gap", "no"):
            if p[-1] == "no":
                return await self.tell(reader, tr("Deal. Just the news.", "Fechado. Fico nas notícias."))
            self.db.enqueue("game", reader["id"], {"kind": p[-1]})
            self.wake.set()
            return await self.tell(reader, tr("Making the game. It takes a minute.", "Fazendo o jogo. Leva um minuto."))
        elif p[0] == "check" and len(p) == 3:
            return await fact_check.button(self, reader, p[1], p[2])
        elif p == ["news", "show"]:  # the held edition already went out with this tap
            if not self.db.one("SELECT 1 FROM stories WHERE reader=? AND sent>?", reader["id"], iso(now() - timedelta(minutes=5))):
                await self.tell(reader, tr("You already got those. Want other news? Just ask.", "Essas você já recebeu. Quer outras? É só pedir."))
            return
        elif p[0] == "open":  # template button: the window opened and held items already went out
            return
        await self.tell(reader, tr("That button has expired. Tell me in a message what you want.", "Esse botão já passou da validade. Me diga por texto o que você quer."))

    # ── outside the 24h window ──
    def hold(self, reader: str, kind: str, data: dict) -> None:
        self.db.run("INSERT INTO held(reader,kind,data,at) VALUES(?,?,?,?)", reader, kind, json.dumps(data), iso(now()))

    async def deliver_held(self, reader: dict) -> None:
        """The news go without a game before: a message already promised them."""
        held = self.db.all("SELECT * FROM held WHERE reader=? ORDER BY id", reader["id"])
        latest = max((g["id"] for g in held if g["kind"] == "news"), default=0)
        for g in held:
            stale = g["at"] < iso(now() - (NEWS_KEPT if g["kind"] == "news" else timedelta(hours=30)))
            if g["kind"] == "followup":
                await fact_check.report(self, reader, json.loads(g["data"])["id"])
            elif not stale and (g["kind"] != "news" or g["id"] == latest):  # only the latest edition, and old games no longer count
                deliver = edition.send_game if g["kind"] != "news" else edition.send_news
                await deliver(self, reader, json.loads(g["data"])["id"])
            self.db.run("DELETE FROM held WHERE id=?", g["id"])


def retry_in(t: dict) -> int:
    """Seconds before searching again. Nobody is looking at the clock for the edition of the morning."""
    return 600 if t["kind"] == "edition" and not t["data"].get("first") else 60


async def keep_sprite_awake(minutes: int = 15) -> None:
    """Without this the Sprite suspends 30 s after the last request, in the middle of the work."""
    if shutil.which("sprite-env"):
        p = await asyncio.create_subprocess_exec("sprite-env", "keep-awake", "--for", f"{minutes}m",
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await p.wait()


async def work(n: Core, concurrency: int = 4) -> None:
    n.db.resume()
    slots, running = asyncio.Semaphore(concurrency), set()

    async def run_one(t: dict) -> None:
        try:
            await n.execute(t)
            n.db.finish(t["id"])
        except Exception as ex:
            log.exception("task %s (%s) failed", t["id"], t["kind"])
            if n.db.fail(t, f"{type(ex).__name__}: {ex}", wait=retry_in(t) if isinstance(ex, SearchDown) else None):
                await n.report_failure(t)
        finally:
            slots.release()
            n.wake.set()

    last = 0.0
    while True:
        await slots.acquire()
        t = n.db.take()
        if t:
            if (now_s := asyncio.get_running_loop().time()) - last > 300 or not last:
                last = now_s
                await keep_sprite_awake()
            k = asyncio.create_task(run_one(t))
            running.add(k)
            k.add_done_callback(running.discard)
            continue
        slots.release()
        n.wake.clear()
        try:
            await asyncio.wait_for(n.wake.wait(), 5)
        except TimeoutError:
            pass

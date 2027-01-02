"""Prepare verified stories, optionally play before delivery, then send the edition."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import textwrap
from datetime import date, timedelta
from typing import TYPE_CHECKING

import httpx

from .. import interest, photos, stories, streak, taste, trace
from ..db import now, iso, new_id
from ..language import current, tr
from ..memory import EMPTY_PROFILE, slug
from ..render import ready_made
from ..render.engine import Picture
from ..render.photo import Photo, usable
from ..agents import prompts
from . import podcast
from ..schemas import Excerpt, FakeStory, GapStory, NewsItem, Source
from ..whatsapp import CAROUSEL_BODY_LIMIT

if TYPE_CHECKING:
    from .core import Core

log = logging.getLogger(__name__)
LETTERS = "ABC"
# (English, Portuguese)
NEWS_TEXT = ("*Your news today.*", "*Suas notícias de hoje.*")
LISTEN = ("Rather listen? Tap one.", "Prefere ouvir? Toque em uma.")
LISTEN_ONE = ("Rather listen?", "Prefere ouvir?")
MORE_TEXT = ("*More news for you.*", "*Mais notícias para você.*")
NO_MORE = ("I looked through the last month and found nothing new{} that passed the check. Tell me another part of it, or a subject close to it, and I look again.",
           "Procurei no último mês e não achei nada novo{} que passasse na checagem. Me diga outra parte desse tema, ou um tema próximo, que eu procuro de novo.")
TEASER = ("I picked today's news for you.\n\n*{{1}}*\n\nAlso: {{2}}.\n\nWant to see them?", "Separei as notícias de hoje para você.\n\n*{{1}}*\n\nE mais: {{2}}.\n\nQuer ver?")
TEASER_ONE = ("I picked a story for you today.\n\n*{{1}}*\n\nWant to see it?", "Separei uma notícia para você hoje.\n\n*{{1}}*\n\nQuer ver?")
SHOW = ("Show me", "Quero ver")
NEWS_CTA = ("See more", "Ver mais")
MAX_NEWS = 3
FIRST, SPARE = 3, 2  # stories written at first, and those kept for when the Checker refuses some
SENT_DAYS = 60  # longer than the oldest story a search may bring (Reporter.MONTH)
COVER_LIGHTS = ["first-light", "clear", "blossom"]
GAME_EVERY = 3
EXPLORE = "Bring something new today: one story from a subject that is not listed here."
FAKE_TEXT = ("*Spot the fake.* Two are true, one is not. Swipe and tap the lie.", "*Qual é a falsa?* Duas são verdade, uma não. Passe os cartões e toque na mentira.")
HEARD = ("*Fill the gap.* It is about the story you just heard. What is missing here?", "*Manchete furada.* É sobre a notícia que você acabou de ouvir. O que falta aqui?")
GONE = ("I cannot find that story anymore. Tap one from the latest edition.", "Não achei mais essa notícia. Toque em uma da edição mais recente.")


class NoStory(Exception):
    pass


async def _brief(n: "Core", reader: str, interests: list[interest.Interest], explore: bool) -> str:
    """What the Reporter knows about the reader: what they said, and what they do."""
    lines = [x for x in (interest.briefing(interests), EXPLORE if explore else "") if x]
    profile = await n.memory.read(reader, "/profile.md") or EMPTY_PROFILE
    if t := await taste.ensure(n, reader):
        profile += f"\nTaste: {t['description']}\nTags: {', '.join(t['tags'])}\n"
    return profile + ("\n<interests>\n" + "\n".join(lines) + "\n</interests>" if lines else "")


def _explores(n: "Core", reader: str) -> bool:
    """One new subject in three of every four editions of three stories: about one story in four. Never in the first one, right after they said what they want."""
    return _count(n, reader) % 4 != 0


def _count(n: "Core", reader: str, extra: bool = False) -> int:
    """Editions sent. Those that were asked for on top of the one of the day have a # in the day."""
    return n.db.one("SELECT COUNT(*) c FROM editions WHERE reader=? AND status='sent'" + ("" if extra else " AND day NOT LIKE '%#%'"), reader)["c"]  # type: ignore[index]


def _received(n: "Core", reader: str) -> list[str]:
    """What they already got in this chat. Another outlet tells the same event at another address, so the headlines go to the Reporter."""
    rows = n.db.all("SELECT json_extract(data,'$.headline') h, json_extract(data,'$.summary') s FROM stories WHERE reader=? AND created>=? ORDER BY created DESC LIMIT 120",
                    reader, iso(now() - timedelta(days=SENT_DAYS)))
    return [f"{r['h']}. {r['s']}" for r in rows]


async def _sources(n: "Core", reader: str, spare: int = 0, subjects: list[str] | None = None, last: bool = True) -> list[Source]:
    """`subjects` is for who asked for more right now: only stories about them."""
    seen = {v["url"] for v in n.db.all("SELECT url FROM seen WHERE reader=?", reader)}
    interests = await interest.refresh(n.db, n.memory, reader)
    asked = subjects or interest.asked(interests, _count(n, reader, extra=True))
    explore = not asked and bool(interests) and _explores(n, reader)  # who said what they want gets what they want
    sources = await n.reporter.of_the_day(await _brief(n, reader, interests, explore), seen, today=date.fromisoformat(n.today()),
                                          asked=asked, explore=explore, sent=_received(n, reader), spare=spare, strict=bool(subjects is not None and asked), last=last)
    if not sources:
        raise NoStory("no story with a verified fact")
    return sources


async def _write_gap(n: "Core", sources: list[Source], ask: str = "", also: Source | None = None) -> tuple[GapStory, Source] | None:
    """`also` is a second source that must support the headline too."""
    note = ""
    for _ in range(3):
        p = await n.writer.gap(sources, ask + note)
        if not 0 <= p.source < len(sources):
            note = "\nThe story index does not exist."
            continue
        options = [p.answer, *p.wrong]
        if len({o.casefold() for o in options}) < 3 or len(p.sentence) > 90:
            log.warning("gap rejected (format): %s | %s", p.sentence, options)
            note = f"\nYour last headline was “{p.sentence}” with options {options}. Options must differ and the headline must be shorter."
            continue
        c = await n.checker.check(f"{p.sentence}. {p.context}", sources[p.source])
        if c.result == "supports" and also:
            c = await n.checker.check(f"{p.sentence}. {p.context}", also)
        if c.result == "supports":
            return p, sources[p.source]
        note = f"\nThe checker rejected “{p.sentence}”: {c.reason} Write another one."
        log.warning("gap rejected (%s): %s | %s | %s", c.result, p.sentence, p.context, c.reason)
    return None


async def _write_fake(n: "Core", sources: list[Source], seen: set[str]) -> tuple[FakeStory, Source | None] | None:
    if len(sources) < 2:
        return None
    rumor = await n.reporter.rumor(seen)
    note = ""
    for attempt in range(3):
        if attempt == 2:
            rumor = None  # the rumor did not pass: use the company that does not exist
        p = await n.writer.fake(sources, rumor, note)
        a, b = p.real
        if a.source == b.source or not all(0 <= r.source < len(sources) for r in p.real):
            note = "\nUse two different, existing stories for the true headlines."
            continue
        bad = [(r, c) for r in p.real if (c := await n.checker.check(f"{r.headline}. {r.context}", sources[r.source])).result != "supports"]
        if bad:
            note = "\n" + "\n".join(f"The checker rejected the true headline “{r.headline}”: {c.reason}" for r, c in bad)
            log.warning("fake rejected (true headline): %s", note.strip())
            continue
        if rumor:
            c = await n.checker.check(p.fake_headline, rumor[0])
            if c.result != "contradicts":
                note = f"\nThe fact-check page does not debunk “{p.fake_headline}” as written: {c.reason}"
                log.warning("fake rejected (rumor): %s", note.strip())
                continue
        elif "capivara ai" not in p.fake_headline.casefold():
            note = "\nThe false headline must name Capivara AI."
            continue
        return p, rumor[0] if rumor else None
    return None


async def create_gap(n: "Core", reader: str, sources: list[Source], edition: str | None = None) -> str | None:
    r = await _write_gap(n, sources)
    if not r:
        return None
    return await _save_gap(n, reader, *r, edition)


async def _save_gap(n: "Core", reader: str, p: GapStory, f: Source, edition: str | None = None, id_: str | None = None, illustrated: bool = True, **more) -> str:
    before, after = p.before.strip(), p.after.strip()
    options = [p.answer, *p.wrong]
    random.shuffle(options)
    question = await n.writer.ready(ready_made.gap(before, after), [tr(*ready_made.GAP), *(t for t in (before, after) if t)])
    photo, drawing = await _hero(n, f, f"{p.sentence}. {p.context}") if illustrated else (None, None)  # the answer opens onto the real thing
    reveal = await n.writer.ready(ready_made.gap_reveal(before, p.answer, after, f.outlet, "photo" if photo else "drawing" if drawing else "peek"),
                                  [tr(*ready_made.GAP), p.sentence, f.outlet], photo, drawing)
    names = [n.save_image(question.jpg), n.save_image(reveal.jpg)]
    return _save(n, reader, edition, "gap", {
        "images": names, "options": options, "correct_index": options.index(p.answer), "sentence": p.sentence, "context": p.context, "url": f.url, "outlet": f.outlet, **more}, id_)


async def _fake_items(n: "Core", reader: str, sources: list[Source]) -> tuple[list[dict], int] | None:
    seen = {v["url"] for v in n.db.all("SELECT url FROM seen WHERE reader=?", reader)}
    r = await _write_fake(n, sources, seen)
    if not r:
        return None
    p, rumor = r
    items = [{"headline": x.headline, "context": x.context, "url": sources[x.source].url, "outlet": sources[x.source].outlet, "fake": False} for x in p.real]
    items.append({"headline": p.fake_headline, "context": p.fake_context, "url": rumor.url if rumor else "", "outlet": rumor.outlet if rumor else "", "fake": True})
    random.shuffle(items)
    if rumor:
        _mark_seen(n, reader, [rumor.url])
    return items, next(i for i, x in enumerate(items) if x["fake"])


async def create_fake(n: "Core", reader: str, sources: list[Source], edition: str | None = None) -> str | None:
    r = await _fake_items(n, reader, sources)
    if not r:
        return None
    items, k = r
    if edition and not items[k]["url"]:
        return None
    card, label = ready_made.fake_template(), tr(*ready_made.FAKE)
    pics = [await n.writer.ready(card, [label, "{{letter}}", "{{headline}}"], values={"letter": LETTERS[i], "headline": x["headline"]}) for i, x in enumerate(items)]
    pics.append(await n.writer.ready(ready_made.fake_reveal(LETTERS[k], items[k]["headline"]), [label, ready_made.was_fake(LETTERS[k]), tr(*ready_made.FALSE), items[k]["headline"]]))
    return _save(n, reader, edition, "fake", {"images": [n.save_image(i.jpg) for i in pics], "items": items, "correct_index": k})


def request_challenge(n: "Core", reader: str, edition: str) -> bool:
    """“Qual é a falsa?” on the page. Made when the reader opens the game, so nobody pays for one that is never played.
    Returns False when it could not be made."""
    key = f"challenge:{edition}"
    if n.db.enqueue("challenge", reader, {"edition": edition}, dedupe=key):
        n.wake.set()
    t = n.db.one("SELECT status FROM tasks WHERE dedupe=?", key)
    return bool(t and t["status"] in ("pending", "running"))


async def make_challenge(n: "Core", reader: str, edition: str) -> None:
    if n.db.one("SELECT id FROM games WHERE edition=? AND kind='challenge'", edition):
        return
    sources = await _sources(n, reader)  # other stories: today's news would give the answer away
    r = await _fake_items(n, reader, sources)
    if not r:
        raise NoStory("the challenge did not pass the Checker")
    _mark_seen(n, reader, [f.url for f in sources])
    _save(n, reader, edition, "challenge", {"language": current(), "items": r[0], "correct_index": r[1]})


def _save(n: "Core", reader: str, edition: str | None, kind: str, data: dict, id_: str | None = None) -> str:
    id_ = id_ or new_id()
    n.db.run("INSERT INTO games(id,reader,edition,kind,data,created) VALUES(?,?,?,?,?,?)", id_, reader, edition, kind,
                  json.dumps(data, ensure_ascii=False), iso(now()))
    return id_


def _mark_seen(n: "Core", reader: str, urls: list[str]) -> None:
    for u in urls:
        n.db.run("INSERT OR IGNORE INTO seen(reader,url,at) VALUES(?,?,?)", reader, u, iso(now()))


async def send_game(n: "Core", reader: dict, id_: str) -> None:
    j = n.db.one("SELECT * FROM games WHERE id=? AND reader=?", id_, reader["id"])
    current = n.db.by_id(reader["id"])  # they may have been silenced while the game was being made
    if not j or j["sent"] or not current or not current["active"]:
        return
    d, phone = json.loads(j["data"]), reader["phone"]
    if j["kind"] == "gap":
        if not n.db.window_open(reader["id"]):
            return n.hold(reader["id"], "game", {"id": id_})
        text = tr("*Fill the gap.* What is missing here?", "*Manchete furada.* O que falta aqui?")
        if d.get("heard"):
            text = tr(*HEARD)
        await n.whatsapp.buttons(phone, text, [(f"game:{id_}:{i}", o) for i, o in enumerate(d["options"])], n.url(d["images"][0]))
    else:
        text = tr(*FAKE_TEXT)
        cards = [{"image": n.url(d["images"][i]), "id": f"game:{id_}:{i}", "button": tr(f"{LETTERS[i]} is the fake", f"A falsa é a {LETTERS[i]}")} for i in range(3)]
        if j["edition"]:
            text = tr("i found today's top stories. first, a game! *which one is fake?*",
                      "encontrei as principais notícias do dia. antes, bora jogar? *qual é a notícia falsa?*")
            for card in cards:
                card["buttons"] = [(card.pop("id"), card.pop("button")), (f"skip:{id_}", tr("Skip", "Pular"))]
        if n.db.window_open(reader["id"]):
            await n.whatsapp.carousel(phone, text, cards)
        elif n.cfg.template_fake:
            await n.whatsapp.template_carousel(phone, n.cfg.template_fake, [], cards)
        else:
            return n.hold(reader["id"], "game", {"id": id_})
    with n.db.transaction():
        n.db.run("UPDATE games SET sent=? WHERE id=?", iso(now()), id_)
        if j["kind"] == "fake" and j["edition"]:
            n.db.enqueue("release_news", reader["id"], {"edition": j["edition"]},
                         dedupe=f"release:{j['edition']}", after=now() + timedelta(seconds=60))
    n.db.say(reader["id"], "nino", text + (" " + " / ".join(x["headline"] for x in d["items"]) if j["kind"] == "fake" else ""))


async def _write_news(n: "Core", sources: list[Source], profile: str, known_tags: list[str], avoided: set[str]) -> list[tuple[NewsItem, Source]]:
    approved: dict[int, NewsItem] = {}
    note = ""
    for _ in range(2):
        items = [i for i in (await n.writer.news(sources, profile, note, known_tags)).items if 0 <= i.source < len(sources) and i.source not in approved]
        checks = await asyncio.gather(*(n.checker.check(_news_claims(i), sources[i.source]) for i in items))
        rejected = [(i, c) for i, c in zip(items, checks) if c.result != "supports"]
        approved |= {i.source: i for i, c in zip(items, checks) if c.result == "supports"}
        if len(approved) >= min(MAX_NEWS, len(sources)) or not rejected:
            break
        note = "\n" + "\n".join(f"The checker rejected story {i.source}, “{i.headline}”: {c.reason}" for i, c in rejected) + "\nWrite only these again."
        log.warning("news rejected: %s", note.strip())
        for i, c in rejected:
            trace.note("dropped", f"checker: {i.headline}: {c.reason}")
    wanted = [i for i in approved.values() if not avoided & {slug(t) for t in (i.topic, *i.tags)}]
    if len(wanted) < len(approved):
        log.info("dropped %d stories on subjects the reader avoids", len(approved) - len(wanted))
    return [(i, sources[i.source]) for i in sorted(wanted, key=lambda i: i.source)[:MAX_NEWS]]  # the Reporter's order: what they asked for comes first


def _news_claims(item: NewsItem) -> str:
    lines = [item.headline, item.summary]
    for index, paragraph in enumerate(item.article):
        if item.section_headings and (heading := item.section_headings[index]):
            lines.append(heading)
        lines.append(paragraph)
    return "\n".join(lines)


async def _quiz(n: "Core", i: NewsItem, source: Source) -> dict | None:
    """Every story has its game, except the heavy ones. When the one that came with the article is no good, another is written from the article."""
    if i.heavy:
        return None
    q = i.quiz
    if q and q.playable() and quiz_place(i.article, q.sentence, q.answer) is not None and (await n.checker.check(q.sentence, source)).result == "supports":
        return _game(q.before, q.answer, q.after, q.wrong)
    log.info("writing another game (%s): %s", "refused" if q else "none came", i.headline)
    try:
        told = source.model_copy(update={"title": i.headline, "more": [], "excerpts": [Excerpt(fact=p, quote=p) for p in i.article]})
        r = await _write_gap(n, [told], prompts.READ_ASK, also=source)
    except Exception as ex:  # a game is never worth losing the edition
        log.warning("no game (%s): %s", type(ex).__name__, i.headline)
        return None
    if not r:
        log.warning("no game passed the Checker: %s", i.headline)
        return None
    return _game(r[0].before, r[0].answer, r[0].after, r[0].wrong)


def _game(before: str, answer: str, after: str, wrong: list[str]) -> dict:
    options = [x.strip() for x in (answer, *wrong)]
    random.shuffle(options)
    return {"before": before.strip(), "after": after.strip(), "options": options, "correct_index": options.index(answer.strip())}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"\w+", text.replace("**", "").casefold()) if len(w) > 3}


def quiz_place(article: list[str], sentence: str, answer: str) -> int | None:
    """The block the game comes before: right after the one that told its fact, so it is always about what was just read. Never inside
    a list. None when no block tells it."""
    words, answer = _words(sentence), answer.strip().casefold()
    shared = [len(words & _words(b)) for b in article]
    told = [k for k, b in enumerate(article) if answer in b.replace("**", "").casefold()] or [k for k, x in enumerate(shared) if words and x * 2 >= len(words)]
    if not told:
        return None
    at = max(told, key=lambda k: (shared[k], -k)) + 1
    while at < len(article) and article[at].startswith("- "):
        at += 1
    return at


async def _photos(n: "Core", i: NewsItem, source: Source) -> list[dict]:
    """A story without a photo is fine; one with the wrong photo is not."""
    try:
        pages = [source, *source.more]
        by_page = await asyncio.gather(*(n.reporter.web.photos(f.url) for f in pages))
        found, owner = [p for ps in by_page for p in ps[:3]], [f.outlet for f, ps in zip(pages, by_page) for _ in ps[:3]]
        chosen = await n.photo_editor.choose(i.headline, i.article, found)
    except Exception as ex:
        log.warning("no photos (%s): %s", type(ex).__name__, i.headline)
        return []
    log.info("%d of %d photos kept: %s", len(chosen), len(found), i.headline)
    return [{"name": n.save_media(p.webp, "webp"), "width": p.width, "height": p.height, "alt": c.alt, "credit": photos.credit(p.found) or owner[c.photo], "at": c.paragraph}
            for c in chosen for p in [found[c.photo]]]


async def _photo(n: "Core", source: Source, story: str) -> Photo | None:
    """The photo of the story's own page. The outlet's name on the piece is its source. Without a good one, the piece uses the design that needs none."""
    if not n.cfg.story_photos or not source.photo:
        return None
    try:
        content = await n.reporter.web.photo(source.photo)
        if not content or not await asyncio.to_thread(usable, content):
            log.info("photo of %s %s", source.outlet, "not usable" if content else "not downloaded")
            return None
        c = await n.writer.look(content, story)
    except Exception as ex:  # a photo is never worth losing the edition
        log.warning("photo of %s lost: %s", source.outlet, type(ex).__name__)
        return None
    log.info("photo of %s %s: %s", source.outlet, "used" if c.usable else "refused", c.reason)
    if not c.usable:
        return None
    return Photo(content, "", (min(1, max(0, c.x)), min(1, max(0, c.y))))


async def _hero(n: "Core", source: Source, story: str, heavy: bool = False) -> tuple[Photo | None, bytes | None]:
    """What the reader sees beside the headline: the outlet's photo, or a drawing. Nobody draws a tragedy."""
    photo = await _photo(n, source, story)
    return photo, None if photo or heavy else await n.writer.illustrate(story)


async def _covers(n: "Core", news: list[tuple[NewsItem, Source]]) -> list[Picture]:
    """A photo lights its own page. Code deals the lights of the ones without a photo, so two of the same carousel never look alike."""
    lights = random.sample(COVER_LIGHTS, len(COVER_LIGHTS))

    async def one(k: int, i: NewsItem, f: Source) -> Picture:
        photo, drawing = await _hero(n, f, "\n".join([i.headline, i.summary, *i.article]), i.heavy)
        light = "overcast" if i.heavy else lights[k % len(lights)]
        return await n.writer.ready(ready_made.news(i.headline, f.outlet, light, "photo" if photo else "drawing" if drawing else "peek"), [i.headline, f.outlet], photo, drawing)

    return list(await asyncio.gather(*(one(k, i, f) for k, (i, f) in enumerate(news))))


async def create_news(n: "Core", reader: str, subjects: list[str] | None = None, last: bool = True) -> dict:
    found = await _sources(n, reader, SPARE, subjects, last)
    asks = bool(subjects or interest.asked(interest.of(n.db, reader)))
    interests = interest.of(n.db, reader)
    known = [i.name for i in interests][:40]
    profile, news = await n.memory.read(reader, "/profile.md") or EMPTY_PROFILE, []
    for part in (found[:FIRST], found[FIRST:]):
        if part and len(news) < min(MAX_NEWS, len(found)):
            sources = list(await asyncio.gather(*(n.reporter.deepen(f) for f in part)))
            news = [*news, *await _write_news(n, sources, profile, known, interest.avoided(interests))][:MAX_NEWS]
    if not news:
        raise NoStory("no news passed the Checker")
    pics, quizzes, shots = await asyncio.gather(_covers(n, news), asyncio.gather(*(_quiz(n, i, f) for i, f in news)), asyncio.gather(*(_photos(n, i, f) for i, f in news)))
    _mark_seen(n, reader, [f.url for _, f in news])
    return {"items": [{"story": new_id(), "language": current(), "token": stories.new_token(), "headline": i.headline, "summary": i.summary, "label": i.label, "topic": i.topic,
                       "tags": i.tags, "why": f.subject, "general": asks and not f.subject, "published": f.published, "heavy": i.heavy, "article": i.article, "section_headings": i.section_headings,
                       "quiz": q, "outlet": f.outlet, "url": f.url, "image": n.save_image(p.jpg), "photos": ph,
                       "facts": [x.model_dump() for s in (f, *f.more) for x in s.excerpts],
                       "also": [{"outlet": s.outlet, "url": s.url} for s in f.more]} for (i, f), p, q, ph in zip(news, pics, quizzes, shots)]}


async def make(n: "Core", reader: dict, day: str, subjects: list[str] | None = None, last: bool = True) -> None:
    """Safe to repeat: what was already created or sent is not redone. `subjects` is for an extra edition, asked for in the conversation."""
    id_ = reader["id"]
    await n.memory.ensure(id_)
    n.db.run("INSERT OR IGNORE INTO editions(id,reader,day,status,created) VALUES(?,?,?,?,?)", new_id(), id_, day, "making", iso(now()))
    row = n.db.one("SELECT * FROM editions WHERE reader=? AND day=?", id_, day)
    if row["status"] != "making":  # type: ignore[index]
        return
    if not row["data"]:  # type: ignore[index]
        data = await create_news(n, id_, subjects, last)
        with n.db.transaction():
            n.db.run("UPDATE editions SET data=? WHERE id=?", json.dumps(data, ensure_ascii=False), row["id"])  # type: ignore[index]
            stories.save(n.db, id_, row["id"], max(day[:10], n.today()), data["items"])  # type: ignore[index]  # the readers see the real date
    async with n.lock(id_):
        await (send_news if "#" in day else present)(n, reader, row["id"])  # type: ignore[index]  # who asked for more waits for no game


async def make_more(n: "Core", reader: dict, day: str, subjects: list[str]) -> None:
    try:
        await make(n, reader, day, subjects)
    except NoStory:  # searching again in a minute finds the same
        n.db.run("UPDATE editions SET status='empty' WHERE reader=? AND day=? AND status='making'", reader["id"], day)
        about = tr(" and ", " e ").join(subjects[:3])
        await n.tell(reader, tr(*NO_MORE).format(tr(f" about {about}", f" sobre {about}") if about else ""))


def _played(n: "Core", reader: str, day: str) -> bool:
    """Whether they answered the game that came before that day's edition. It is not a streak: the only one is in nino/streak.py."""
    return bool(n.db.one("SELECT 1 FROM games g JOIN editions e ON e.id=g.edition WHERE g.reader=? AND e.day=? AND g.kind='fake' AND g.answer IS NOT NULL",
                         reader, day))


async def present(n: "Core", reader: dict, edition: str) -> None:
    """Called under the reader lock, including when a held edition is released."""
    row = n.db.one("SELECT * FROM editions WHERE id=? AND reader=?", edition, reader["id"])
    if not row or row["status"] == "sent":
        return
    if not n.db.window_open(reader["id"]) or n.db.one(
        "SELECT 1 FROM stories WHERE edition=? AND sent IS NOT NULL", edition
    ):
        return await send_news(n, reader, edition)
    first = n.db.one("SELECT 1 FROM onboarding WHERE reader=? AND step='preparing'", reader["id"])
    yesterday = (date.fromisoformat(n.today()) - timedelta(days=1)).isoformat()
    if not first and not _played(n, reader["id"], yesterday):
        return await send_news(n, reader, edition)
    game = n.db.one("SELECT id,sent,answer FROM games WHERE edition=? AND kind='fake'", edition)
    if game and game["sent"]:
        if game["answer"] is not None:
            await send_news(n, reader, edition)
        return  # An unanswered game already has a release task.
    try:
        items = json.loads(row["data"])["items"]
        sources = [Source(url=x["url"], outlet=x["outlet"], title=x["headline"], excerpts=x["facts"]) for x in items]
        game_id = game["id"] if game else await create_fake(n, reader["id"], sources, edition)
        if game_id and n.db.window_open(reader["id"]):
            await send_game(n, reader, game_id)
            return
    except Exception:
        log.exception("optional game unavailable for edition %s", edition)
    await send_news(n, reader, edition)


async def skip(n: "Core", reader: dict, game_id: str) -> None:
    game = n.db.one("SELECT edition FROM games WHERE id=? AND reader=? AND kind='fake' AND sent IS NOT NULL",
                    game_id, reader["id"])
    if game and game["edition"]:
        await send_news(n, reader, game["edition"])


async def typed_choice(n: "Core", reader: dict, text: str) -> bool:
    choice = text.strip().casefold().rstrip(".!")
    if choice not in ("a", "b", "c", "pular", "skip"):
        return False
    game = n.db.one("SELECT g.id FROM games g JOIN editions e ON e.id=g.edition WHERE g.reader=? "
                    "AND g.kind='fake' AND g.sent IS NOT NULL AND g.answer IS NULL AND e.status!='sent'", reader["id"])
    if not game:
        return False
    if choice in ("pular", "skip"):
        await skip(n, reader, game["id"])
    else:
        await respond(n, reader, game["id"], str("abc".index(choice)))
    return True


def page(n: "Core", item: dict) -> str:
    return f"{n.cfg.site_url.rstrip('/')}/n/{item['token']}"


async def send_news(n: "Core", reader: dict, id_: str) -> None:
    row = n.db.one("SELECT * FROM editions WHERE id=? AND reader=?", id_, reader["id"])
    current = n.db.by_id(reader["id"])  # they may have been silenced while it was being made
    if not row or row["status"] == "sent" or not current or not current["active"]:
        return
    items, phone = json.loads(row["data"])["items"], reader["phone"]
    sent = {s["id"] for s in n.db.all("SELECT id FROM stories WHERE edition=? AND sent IS NOT NULL", id_)}
    pending = [x for x in items if x["story"] not in sent]
    window_open, extra = n.db.window_open(reader["id"]), "#" in row["day"]
    title = tr(*(MORE_TEXT if extra else NEWS_TEXT))
    title += reasons(items, extra, date.fromisoformat(n.today()))
    if window_open:
        await _send_news_cards(n, phone, pending, id_, title)
    elif pending:
        if row["status"] == "held":
            return
        if len(pending) == len(items):  # when part of them already went, the rest waits without another message
            await _tease(n, reader, items)
        return _hold_news(n, reader["id"], id_)
    listing = "\n\n".join(f"*{x['headline']}*\n{x['summary']}\n{tr('Source', 'Fonte')}: {x['outlet']}, {page(n, x)}" for x in items)
    with n.db.transaction():
        n.db.run("UPDATE editions SET status='sent' WHERE id=?", id_)
        n.db.say(reader["id"], "nino", f"{title}\n\n{listing}")
        first = n.db.run("UPDATE onboarding SET step='sent' WHERE reader=? AND step='preparing'", reader["id"]).rowcount
        if first:
            n.db.enqueue("welcome_read", reader["id"], {"edition": id_}, after=now() + timedelta(hours=2),
                         dedupe=f"read:{id_}")
    if not window_open:
        return
    played = n.db.one("SELECT 1 FROM games WHERE edition=? AND kind='fake' AND sent IS NOT NULL", id_)
    if first or played or extra or not await _maybe_invite(n, reader):
        try:
            await offer_audio(n, reader, items)
        except httpx.HTTPError as ex:  # the news already went out
            log.warning("audio not offered: %s", type(ex).__name__)


def _hold_news(n: "Core", reader: str, edition: str) -> None:
    with n.db.transaction():
        n.hold(reader, "news", {"id": edition})
        n.db.run("UPDATE editions SET status='held' WHERE id=?", edition)


def reasons(items: list[dict], extra: bool, today: date) -> str:
    """Why each story is there, and its day when it is not of this week. It goes above the cards: inside them it would take the place of the news."""
    lines, whys = [], []
    for x in items:
        why = tr(f"you asked for {x['why']}" if extra else f"you follow {x['why']}", f"você pediu {x['why']}" if extra else f"você acompanha {x['why']}") if x.get("why") else \
            tr("top story of the day", "destaque do dia") if x.get("general") else ""
        day = date.fromisoformat(x["published"]) if x.get("published") else today
        old = day.strftime(tr("%m/%d", "%d/%m")) if today - day > timedelta(days=7) else ""
        whys.append(why if not old else "")
        if why or old:
            lines.append(f"{x['label']}: {', '.join(p for p in (why, old) if p)}")
    if whys and whys[0] and len(set(whys)) == 1:  # the same for all of them: said once
        lines = [tr(f"Because {whys[0]}.", f"Porque {whys[0]}.") if items[0].get("why") else tr("Top stories of the day.", "Destaques do dia.")]
    return "\n\n" + "\n".join(lines) if lines else ""


async def _tease(n: "Core", reader: dict, items: list[dict]) -> None:
    """Outside the 24h window only an approved template goes out, and it has no pictures. So one message tells the headlines and asks for an answer,
    which opens the window for the cards. Until Meta approves the one with the button, nino_news_url does it: the invitation goes in its text."""
    first, *others = [" ".join(x["headline"].split()) for x in items]
    rest = tr(" and ", " e ").join([", ".join(others[:-1]), others[-1]] if len(others) > 1 else others)
    name = n.cfg.template_teaser and (n.cfg.template_teaser if others else f"{n.cfg.template_teaser}_one")
    with_button = bool(name) and await n.whatsapp.approved(name)
    invite = (tr(f"Also: {rest}. ", f"E mais: {rest}. ") if others else "") + tr('Reply "show me" and I send the cards with pictures here.', "Responda “quero ver” e eu mando os cards com imagens aqui.")
    text = " ".join(items[0]["summary"].split()) + " " + invite
    for button in ([True] if with_button else []) + ([False] if n.cfg.template_news_url else []):
        try:
            if button:
                await n.whatsapp.template_text(reader["phone"], name, [first, rest] if others else [first], "news:show")
                said = (tr(*TEASER) if others else tr(*TEASER_ONE)).replace("{{1}}", first).replace("{{2}}", rest)
            else:
                await n.whatsapp.template_link(reader["phone"], n.cfg.template_news_url, [first, text], items[0]["token"])
                said = f"*{first}*\n{text}"
            return n.db.say(reader["id"], "nino", said)
        except httpx.HTTPStatusError as ex:
            if not 400 <= ex.response.status_code < 500 or ex.response.status_code == 429:
                raise
            log.warning("teaser refused (%s)", ex.response.status_code)


def _card_text(x: dict) -> str:
    """Fits the card of a carousel. One letter too many used to send the stories apart, as loose messages. The page has the whole sentence."""
    head = f"*{x['headline']}*\n"
    return head + textwrap.shorten(x["summary"], CAROUSEL_BODY_LIMIT - len(head), placeholder="…") if len(head) + len(x["summary"]) > CAROUSEL_BODY_LIMIT else head + x["summary"]


async def _send_news_cards(n: "Core", phone: str, items: list[dict], edition: str, title: str) -> None:
    cards = [{"image": n.url(x["image"]), "text": f"*{x['headline']}*\n{x['summary']}",
              **read_button(page(n, x))} for x in items]
    if len(cards) > 1:
        try:
            await n.whatsapp.carousel(phone, title, [{**c, "text": _card_text(x)} for x, c in zip(items, cards)])
        except httpx.HTTPStatusError as ex:
            if not 400 <= ex.response.status_code < 500 or ex.response.status_code == 429:
                raise
            log.warning("news carousel refused, using individual link buttons")
        else:
            stories.mark_sent(n.db, edition)
            return
    for x, card in zip(items, cards):
        if len(cards) == 1 and (why := title.partition("\n\n")[2]):
            card["text"] += f"\n\n{why}"
        try:
            await n.whatsapp.link(phone, card["text"], card["button"], card["url"], card["image"])
        except httpx.HTTPStatusError as ex:
            if not 400 <= ex.response.status_code < 500 or ex.response.status_code == 429:
                raise
            log.warning("news link with a cover refused (%s), retrying without the cover", ex.response.status_code)
            await n.whatsapp.link(phone, card["text"], card["button"], card["url"])
        stories.mark_item_sent(n.db, x["story"])


def read_button(url: str) -> dict:
    """Opens the page at once. A card takes one link or reply buttons, never both, so listening comes in the next message (offer_audio)."""
    return {"button": tr(*NEWS_CTA), "url": url}


async def open_story(n: "Core", reader: dict, story: str) -> None:
    """For the cards sent before the button became a link."""
    s = stories.get(n.db, reader["id"], story)
    if not s:
        return await n.tell(reader, tr(*GONE))
    await n.whatsapp.link(reader["phone"], f"*{s['data']['headline']}*", tr(*NEWS_CTA), page(n, s))


async def offer_audio(n: "Core", reader: dict, items: list[dict]) -> None:
    """Opening a page does not count as a message. This tap is what keeps the 24h window open."""
    if len(items) == 1:
        text, bs = f"{tr(*LISTEN_ONE)}\n\n{tr(*podcast.HOW)}", [(f"listen:{k}:{items[0]['story']}", tr(*label)) for k, label in podcast.BUTTONS.items()]
    else:
        labels = [x["label"].casefold() for x in items]
        text, bs = tr(*LISTEN), [(f"listen:{x['story']}", x["label"] if labels.count(x["label"].casefold()) == 1 else tr(f"Story {k}", f"Notícia {k}"))
                                 for k, x in enumerate(items, 1)]
    await n.whatsapp.buttons(reader["phone"], text, bs)
    n.db.say(reader["id"], "nino", f"{text} ({', '.join(b for _, b in bs)})")


async def listen_today(n: "Core", reader: dict) -> None:
    row = n.db.one("SELECT data FROM editions WHERE reader=? AND status='sent' ORDER BY created DESC", reader["id"])
    if not row:
        return await n.tell(reader, tr(*GONE))
    await offer_audio(n, reader, json.loads(row["data"])["items"])


async def react(n: "Core", reader: dict, story: str, value: str) -> None:
    s = stories.set_feedback(n.db, reader["id"], story, value)
    if not s:
        return await n.tell(reader, tr("I cannot find that story anymore. Tell me the subject and I will note it.", "Não achei mais essa notícia. Me diga o assunto que eu anoto."))
    subject = (s["tags"] or [s["topic"]])[0]
    await n.tell(reader, tr(f"Noted: {value} about *{subject}* in the next editions.", f"Anotado: {'mais' if value == 'more' else 'menos'} sobre *{subject}* nas próximas edições."))


async def _maybe_invite(n: "Core", reader: dict) -> bool:
    """Now and then, and only an invitation: nothing is made until they accept."""
    count = _count(n, reader["id"])
    if count % GAME_EVERY:
        return False
    kind, name = (("fake", tr(*ready_made.FAKE)), ("gap", tr(*ready_made.GAP)))[count // GAME_EVERY % 2]
    try:
        await n.whatsapp.buttons(reader["phone"], tr(f"Got a minute? Today there is *{name}*", f"Sobrou um minuto? Hoje tem *{name}*"),
                                 [(f"play:{kind}", tr("Let's play", "Bora jogar")), ("listen:today", tr("Listen to the news", "Ouvir as notícias"))])
    except httpx.HTTPError as ex:  # the news already went out
        log.warning("invitation not sent: %s", type(ex).__name__)
        return False
    return True


async def single_game(n: "Core", reader: dict, kind: str) -> None:
    ready = n.db.one("SELECT id FROM games WHERE reader=? AND kind=? AND edition IS NULL AND sent IS NULL ORDER BY created DESC", reader["id"], kind)
    if not ready:
        sources = await _sources(n, reader["id"])
        id_ = await (create_fake if kind == "fake" else create_gap)(n, reader["id"], sources)
        if not id_:
            raise NoStory("the game did not pass the Checker")
        _mark_seen(n, reader["id"], [f.url for f in sources])
        ready = {"id": id_}
    await send_game(n, reader, ready["id"])


async def game_after_audio(n: "Core", reader: dict, story_id: str, format_: str) -> None:
    """The game lives in the page. Who listened and never opened the page gets it here, about what they heard. It moves the same streak."""
    s, id_ = stories.get(n.db, reader["id"], story_id), f"audio-{story_id}"
    if not s or s["data"].get("heavy", not s["data"].get("quiz")) or _opened_page(n, story_id):
        return
    if not n.db.one("SELECT 1 FROM games WHERE id=?", id_):
        heard = podcast.heard(n, s, format_)
        if not heard:
            return
        r = await _write_gap(n, [heard], prompts.HEARD_ASK, also=podcast.own_source(s))
        if not r:
            return
        await _save_gap(n, reader["id"], *r, id_=id_, illustrated=False, heard=True)
    async with n.lock(reader["id"]):
        if not _opened_page(n, story_id):  # they may have gone there while it was being made
            await send_game(n, reader, id_)


def _opened_page(n: "Core", story: str) -> bool:
    return bool(n.db.one("SELECT 1 FROM visits WHERE story=?", story))


async def _sealed(n: "Core", image: str, text: tuple[str, str]) -> str:
    """The answer was drawn before anyone played, so the streak of the day goes on top of it now. Without the seal the picture is still good."""
    try:
        return n.save_image(await n.render.seal((n.cfg.media / image).read_bytes(), *text))
    except Exception as ex:
        log.warning("answer sent without the streak: %s", type(ex).__name__)
        return image


async def respond(n: "Core", reader: dict, id_: str, choice: str) -> None:
    j = n.db.one("SELECT * FROM games WHERE id=? AND reader=?", id_, reader["id"])
    if not j or not choice.isdigit() or int(choice) > 2:
        return await n.tell(reader, tr("I cannot find that game anymore. Ask for another anytime.", "Não achei mais esse jogo. Peça outro quando quiser."))
    daily = j["kind"] == "fake" and j["edition"]
    if daily:
        issue = n.db.one("SELECT status FROM editions WHERE id=?", j["edition"])
        if not issue or issue["status"] == "sent" or not j["sent"]:
            return
    if j["answer"] is not None:
        if daily:
            return await send_news(n, reader, j["edition"])
        return await n.tell(reader, tr("You already answered that one. The first answer counts.", "Essa você já respondeu. Vale a primeira."))
    d, e = json.loads(j["data"]), int(choice)
    correct = e == d["correct_index"]
    if j["kind"] == "gap":
        answer, s = d["options"][d["correct_index"]], streak.of(n.db, reader["id"])
        opening = tr("Spot on.", "Na mosca.") if correct else tr(f"Not this time. It was *{answer}*.", f"Não foi dessa vez. Era *{answer}*.")
        caption, urls = f"{opening}\n\n{d['context']}\n\n{streak.line(s)}", [(d["url"], "")]
        image = await _sealed(n, d["images"][1], streak.seal(streak.after(s)))
    else:
        f = d["items"][d["correct_index"]]
        real = "\n".join(f"{LETTERS[i]}: {tr('true', 'verdade')}. {x['context']}" for i, x in enumerate(d["items"]) if not x["fake"])
        opening = tr("You caught the lie.", "Você pegou a mentira.") if correct else tr("That one was true.", "Essa era verdade.")
        caption = (f"{opening} {ready_made.was_fake(LETTERS[d['correct_index']])}\n{f['context']}\n\n{real}")
        urls = [(x["url"], f"{LETTERS[i]}: {x['headline']}") for i, x in sorted(enumerate(d["items"]), key=lambda p: not p[1]["fake"])]
        image = d["images"][3]
    await n.show(reader, caption, urls, n.url(image))
    # counts only once sent: if sending fails, the task repeats and the answer is not lost
    n.db.run("UPDATE games SET answer=?, correct=?, answered=? WHERE id=? AND answer IS NULL", str(e), int(correct), iso(now()), id_)
    if daily:
        await n.tell(reader, tr("haha, another game tomorrow morning!", "hahaha, amanhã cedo eu volto com outro jogo!"))
        await send_news(n, reader, j["edition"])

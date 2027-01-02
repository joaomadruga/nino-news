"""What each person gets is about what that person follows: the searches do not fail in silence, and what does not fit stays out."""
import json
from datetime import date

import httpx
import pytest
from conftest import PAGE, PAGE2, FakeLLM, FakeWeb
from test_agent import AIMessage, ScriptedModel, call
from test_flows import says

from nino import community, interest, language, taste, trace
from nino import schemas as S
from nino.agents.reporter import Reporter, SearchDown
from nino.cli import template_bodies
from nino.flows import edition
from nino.news import Hit, News, day_in_address, when
from nino.whatsapp import WhatsApp

TODAY = date(2027, 1, 2)
PHONE = "5583999990000"


def test_dates_as_pages_and_searches_write_them():
    for text, day in (("6 days ago", "2026-12-27"), ("17 hours ago", "2027-01-02"), ("há 2 semanas", "2026-12-19"), ("Dec 27, 2026", "2026-12-27"), ("December 27, 2026", "2026-12-27"),
                      ("27 de dezembro de 2026 às 9h", "2026-12-27"), ("2026-12-27T10:00:00Z", "2026-12-27"), ("27/12/2026 10h", "2026-12-27"), ("ontem", "2027-01-01")):
        assert str(when(text, TODAY)) == day, text
    assert when("", TODAY) is when("31/31/2026", TODAY) is when("sem data", TODAY) is None
    assert str(day_in_address("https://noticias.uol.com.br/cotidiano/2026/12/27/alertas.htm")) == "2026-12-27" and day_in_address("https://x.com/2026/13/40/a") is None


class Web(FakeWeb):
    """hits: period → what it finds"""
    def __init__(self, fails=False, **hits):
        super().__init__()
        self.hits, self.fails, self.asked = hits, fails, []
        self.pages = {h.url: PAGE for hs in hits.values() for h in hs}

    async def front_page(self, queries, today):
        return [Hit("https://thenewscc.beehiiv.com/p/1#a", "geral", "", "2027-01-01")]

    async def page(self, url):
        self.pages.setdefault("https://thenewscc.beehiiv.com/p/1#a", PAGE2)
        return await super().page(url)

    async def search(self, query, period=None, **k):
        self.asked.append((period, k.get("domains")))
        if self.fails:
            trace.add("searches failed")
        return self.hits.get(period, [])


def llm(fits=lambda text: True):
    """Picks everything: as the first subject when there is one."""
    m = FakeLLM()
    m.overrides[S.NewsSelection] = lambda u: S.NewsSelection(picks=[S.NewsPick(index=i, asked=0 if "<asked>" in u and not x.endswith("geral") else -1)
                                                                    for i, x in enumerate(l.split(" (")[0] for l in u.split("<sources>")[1].split("\n") if l.startswith("["))])
    return m


async def choose(m, w, **k):
    with language.using("pt"):
        return await Reporter(m, w).of_the_day("", set(), today=TODAY, asked=["fintechs"], **k)


async def test_the_month_completes_a_thin_week_and_old_stories_keep_their_day():
    w = Web(w=[Hit("https://a.com/2026/12/27/coaf", "coaf", "", "")], m=[Hit("https://b.com/x", "crédito", "", "2 weeks ago"), Hit("https://b.com/old", "velha", "", "Jan 2, 2020")])
    got = await choose(llm(), w)
    assert [(f.url, f.published, f.subject) for f in got] == [("https://a.com/2026/12/27/coaf", "2026-12-27", "fintechs"), ("https://b.com/x", "2026-12-19", "fintechs")]
    assert w.asked == [("w", None), ("m", None)]  # every outlet, and only two searches
    w = Web(w=[Hit(f"https://a.com/{i}", "x", "", "1 day ago") for i in range(3)])
    assert len(await choose(llm(), w)) == 3 and w.asked == [("w", None)]  # a good week is enough


async def test_what_does_not_fit_stays_out_and_general_news_are_the_last_resort():
    m, hit = llm(), [Hit("https://a.com/1", "loja hackeada", "", "1 day ago")]
    m.overrides[S.FitReview] = lambda u: S.FitReview(stories=[S.Fit(index=0, reason="é sobre uma loja", fits=False)])
    got = await choose(m, Web(w=hit))
    assert got and all(not f.subject for f in got)
    assert await choose(m, Web(w=hit), strict=True) == []  # who asked for a subject gets that subject or nothing
    m.overrides[S.FitReview] = lambda u: S.FitReview(stories=[])  # no answer is not a yes
    assert await choose(m, Web(w=hit), strict=True) == []


async def test_failed_searches_are_not_no_news():
    with pytest.raises(SearchDown):
        await choose(llm(), Web(fails=True), last=False)
    assert [f.subject for f in await choose(llm(), Web(fails=True))] == [""]  # the last attempt: general news, better than nothing
    with pytest.raises(SearchDown):
        await choose(llm(), Web(fails=True), strict=True)
    assert await choose(llm(), Web(fails=True, w=[Hit("https://a.com/1", "x", "", "1 day ago")]), last=False)  # one that worked is enough


async def test_the_edition_waits_and_tries_again(n):
    from nino.flows.core import retry_in
    r, _ = n.db.reader(PHONE)
    n.request_edition(r["id"])
    t = n.db.take()

    async def down(*a, last, **k):
        assert last is (t["attempts"] >= 3)
        trace.add("searches", 2)
        raise SearchDown("x")
    n.reporter.of_the_day = down
    for attempts in (1, 3):
        t["attempts"] = attempts
        with pytest.raises(SearchDown):
            await n.execute(t)
    assert retry_in(t) == 600 and retry_in({"kind": "more_news", "data": {}}) == 60
    report = trace.report(n.db)
    assert "searches: 2" in report and "SearchDown" in report and "…0000" in report
    n.db.fail({**t, "attempts": 1}, "x", wait=600)
    assert n.db.take() is None


async def test_firecrawl_retries_keeps_and_shares(cfg):
    cfg.firecrawl_api_key, answers, seen = "k", [503, 429, httpx.ReadTimeout("x"), 200], []

    def answer(r):
        seen.append(json.loads(r.content))
        a = answers.pop(0) if answers else 200
        if isinstance(a, Exception):
            raise a
        return httpx.Response(a, json={"data": {"news": [{"url": "https://a.com/1", "title": "a", "date": "1 day ago"}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as h:
        w, t = News(cfg, h), trace.start()
        answers.pop(2)
        import asyncio
        a, b = await asyncio.gather(w.search("Fintechs  Brasil", period="w"), w.search("fintechs brasil", period="w"))
        assert a == b and len(a) == 1 and len(seen) == 3 and t["credits"] == 2 and t["retries"] == 2 and t["searches reused"] == 1
        answers[:] = [httpx.ReadTimeout("x"), 200]
        assert await w.search("outra")
        answers[:] = [400]
        assert await w.search("ruim") == [] and "HTTP 400" in t["errors"][0] and t["searches failed"] == 1


def item(**k):
    return {"label": "Coaf", "why": "", "general": False, "published": "2026-12-31", **k}


def test_each_story_says_why_it_came():
    with language.using("pt"):
        assert edition.reasons([item(why="fintechs"), item(label="Lula", general=True), item(label="Crédito", why="fintechs", published="2026-12-19")], False, TODAY) == (
            "\n\nCoaf: você acompanha fintechs\nLula: destaque do dia\nCrédito: você acompanha fintechs, 19/12")
        assert edition.reasons([item(why="fintechs")], True, TODAY) == "\n\nPorque você pediu fintechs." and edition.reasons([item(), {"label": "antiga"}], False, TODAY) == ""


async def outside(n, drain, approved=True):
    n.cfg.template_teaser, n.cfg.template_news_url = "nino_teaser", "nino_news_url"
    send = type(n.whatsapp).__getattr__

    class W(type(n.whatsapp)):
        async def approved(self, name):
            return approved
    n.whatsapp.__class__ = W
    r, _ = n.db.reader(PHONE)
    n.db.run("UPDATE readers SET onboarding_status='done', created='2999', last_incoming='2000'")
    interest.prefer(n.db, r["id"], "robôs", "more")
    n.request_edition(r["id"])
    await drain(n)
    return r


async def test_after_a_day_of_silence_one_message_asks_and_the_tap_brings_the_cards(n, drain):
    r = await outside(n, drain)
    (kind, args, _), = n.whatsapp.sent
    assert kind == "template_text" and args == ("nino_teaser", ["Lumen abre o código de robô de cozinha", "Polvos dão socos em peixes durante a caça"], "news:show")
    assert not n.request_edition(r["id"])
    n.whatsapp.sent.clear()
    says(n, "Quero ver", "button", button="news:show")
    await drain(n)
    assert n.whatsapp.kinds() == ["carousel", "buttons"] and "você acompanha robôs" in n.whatsapp.sent[0][1][0]
    says(n, "Quero ver", "button", button="news:show")
    n.db.run("UPDATE stories SET sent='2000'")
    await drain(n)
    assert "já recebeu" in n.whatsapp.sent[-1][1][0]


async def test_until_meta_approves_it_the_old_template_goes(n, drain):
    await outside(n, drain, approved=False)
    (kind, args, _), = n.whatsapp.sent  # one message, not one for each story
    assert kind == "template_link" and args[:2] and "E mais: Polvos dão socos em peixes durante a caça. Responda “quero ver”" in args[1][1] and "\n" not in args[1][1]
    assert args[2] == n.db.one("SELECT token FROM stories ORDER BY position")["token"]
    n.whatsapp.sent.clear()
    n.llm.requests.clear()
    says(n, "Quero ver!")
    await drain(n)
    assert n.whatsapp.kinds() == ["carousel", "buttons"] and n.db.one("SELECT text FROM messages WHERE role='reader'")["text"] == "Quero ver!"


async def test_any_answer_releases_the_cards_and_is_answered_too(n, drain):
    await outside(n, drain, approved=False)
    n.whatsapp.sent.clear()
    m = ScriptedModel(seen=[], messages=iter([AIMessage("bom dia!")]))
    n.llm.chat = lambda role, max_tokens=0: m
    says(n, "bom dia")
    await drain(n)
    assert n.whatsapp.kinds()[0] == "carousel" and n.whatsapp.sent[-1][1][0] == "bom dia!"


async def test_a_late_tap_brings_only_the_latest_edition(n, drain):
    r = await outside(n, drain)
    old = n.db.one("SELECT * FROM editions")
    n.db.run("INSERT INTO editions(id,reader,day,status,created,data) VALUES('old',?,'2020-01-01','held',?,?)", r["id"], old["created"], old["data"])
    n.db.run("UPDATE held SET id=50")
    n.db.run("INSERT INTO held(id,reader,kind,data,at) VALUES(1,?,'news','{\"id\":\"old\"}',?)", r["id"], old["created"])
    n.whatsapp.sent.clear()
    says(n, "Quero ver", "button", button="news:show")
    await drain(n)
    assert n.whatsapp.kinds().count("carousel") == 1 and not n.db.all("SELECT 1 FROM held") and n.db.one("SELECT status s FROM editions WHERE id='old'")["s"] == "held"


async def test_the_teaser_waits_for_the_approval_of_its_own_language(cfg):
    cfg.kapso_waba_id, seen = "1", []

    def answer(r):
        seen.append(r)
        return httpx.Response(200, json={"data": [{"name": "nino_teaser", "language": "pt_BR", "status": "APPROVED"}, {"name": "nino_teaser", "language": "en_US", "status": "PENDING"}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as h:
        w = WhatsApp(cfg, h)
        with language.using("pt"):
            assert await w.approved("nino_teaser") and not await w.approved("nino_teaser_one")
        with language.using("en"):
            assert not await w.approved("nino_teaser")
    assert len(seen) == 1
    bodies = [t for t in template_bodies(None, "") if t["name"].startswith("nino_teaser")]
    assert len(bodies) == 4 and all(t["components"][0]["text"].count("{{") == len(t["components"][0]["example"]["body_text"][0]) for t in bodies)


async def test_the_welcome_takes_every_subject_and_writes_the_taste(n, drain):
    said = ["cultura pop", "design", "beleza", "livros", "tendências"]
    n.llm.overrides[S.HostTurn] = lambda u: S.HostTurn(reason="", interests=said, avoid=[], next="finish")
    n.llm.overrides[S.Taste] = lambda u: S.Taste(description="Acompanha tendências em cultura pop e design.", tags=[*said, "Livros", "fofoca"])
    r, _ = n.db.reader(PHONE)
    interest.prefer(n.db, r["id"], "fofoca", "avoid")
    n.db.run("INSERT INTO onboarding(reader,step,started) VALUES(?,'topics','2026')", r["id"])
    says(n, "cultura pop, design, beleza e livros. tendências")
    await drain(n)
    assert set(said) <= set(interest.asked(interest.of(n.db, r["id"])))
    assert taste.of(n.db, r["id"]) == {"description": "Acompanha tendências em cultura pop e design.", "tags": [*said[:3], "Livros", "tendências"]}
    assert "Acompanha tendências" in await n.memory.read(r["id"], "/taste.md")
    kinds = [k for _, k, _ in n.llm.requests]
    assert kinds.index("Taste") < kinds.index("SearchPlan") and "Acompanha tendências" in next(u for _, k, u in n.llm.requests if k == "SearchPlan")


async def test_the_agent_changes_the_taste_and_the_tags_reach_the_similarity_search(n, drain):
    r, _ = n.db.reader(PHONE)
    n.db.run("UPDATE readers SET onboarding_status='done'")
    interest.prefer(n.db, r["id"], "design", "more")
    await taste.ensure(n, r["id"])
    n.llm.overrides[S.Taste] = lambda u: S.Taste(description="Design, mas de móveis.", tags=["design de móveis"])
    m = ScriptedModel(seen=[], messages=iter([call("update_taste", change="gosta de design, mas de móveis"), AIMessage("anotado.")]))
    n.llm.chat = lambda role, max_tokens=0: m
    says(n, "gosto de design, mas de móveis")
    await drain(n)
    asked = [u for _, k, u in n.llm.requests if k == "Taste"][-1]
    assert "Acompanha robôs e espaço." in asked and "mas de móveis" in asked and "Design, mas de móveis." in str(m.seen[1][-1].content)
    assert community._likes(n.db, r["id"]) == {"design-de-moveis": "design de móveis", "design": "design"}
    interest.prefer(n.db, r["id"], "design de móveis", "less")
    assert community._likes(n.db, r["id"]) == {"design": "design"}


async def test_a_taste_that_fails_keeps_the_old_one(n):
    r, _ = n.db.reader(PHONE)
    interest.prefer(n.db, r["id"], "design", "more")
    old = await taste.ensure(n, r["id"])

    def broken(u):
        raise RuntimeError
    n.llm.overrides[S.Taste] = broken
    assert old and await taste.update(n, r["id"], "x") == old


async def test_who_never_said_what_they_like_is_asked_once(n):
    r, _ = n.db.reader(PHONE)
    await interest.refresh(n.db, n.memory, r["id"])
    assert "# Gosto desconhecido" in await n.memory.read(r["id"], "/interests.md")
    m = ScriptedModel(seen=[], messages=iter([AIMessage("o que você gosta de acompanhar: esportes, música ou tecnologia?")]))
    n.llm.chat = lambda role, max_tokens=0: m
    n.db.say(r["id"], "reader", "oi")
    await n.converse(r)
    await interest.refresh(n.db, n.memory, r["id"])
    assert "# Gosto desconhecido" not in await n.memory.read(r["id"], "/interests.md")

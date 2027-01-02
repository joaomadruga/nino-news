import json

from nino import schemas as S
from nino.whatsapp import Incoming

PHONE = "5583999990000"


def says(n, text="", kind="text", **k):
    says.i = getattr(says, "i", 0) + 1
    e = Incoming(phone=PHONE, id=f"m{says.i}", kind=kind, text=text, **k)
    return n.receive(e, f"k{says.i}")


def reader(n):
    return n.db.one("SELECT * FROM readers WHERE phone=?", PHONE)


async def onboard(n, drain):
    says(n, "oi")
    await drain(n)
    says(n, "Ciência", "button", button="hi:topic:science")
    await drain(n)
    game = n.db.one("SELECT id FROM games WHERE edition IS NOT NULL")
    if game:
        says(n, "Pular", "button", button=f"skip:{game['id']}")
        await drain(n)


async def test_welcome_interest_and_edition(n, drain):
    await onboard(n, drain)
    assert n.whatsapp.kinds() == ["sticker", "buttons", "topic_list", "text", "carousel", "carousel", "buttons"]
    assert "buscar notícias sobre ciência" in n.whatsapp.sent[3][1][0]
    assert "Ciência" in await n.memory.read(reader(n)["id"], "/profile.md")
    assert n.db.one("SELECT level FROM preferences WHERE name='Ciência'")["level"] == "more"
    assert [title for _, title in n.whatsapp.sent[2][1][2]] == ["Política", "Economia", "Ciência", "IA", "Tecnologia"]
    assert n.db.one("SELECT status FROM editions")["status"] == "sent"
    n.tick()
    await drain(n)
    assert len(n.whatsapp.sent) == 7


async def play(n, drain):
    await onboard(n, drain)
    n.db.run("DELETE FROM seen")
    for kind in ("fake", "gap"):
        says(n, "Bora jogar", "button", button=f"play:{kind}")
        await drain(n)
        n.db.run("DELETE FROM seen")


async def test_news_first_and_games_now_and_then(n, drain):
    await onboard(n, drain)
    r = reader(n)
    invited = []
    for day in ("d2", "d3", "d4"):
        n.whatsapp.sent.clear()
        n.db.run("DELETE FROM seen")
        n.db.enqueue("edition", r["id"], {"day": day})
        await drain(n)
        assert n.whatsapp.kinds() == ["carousel", "buttons"]  # one tap at the end, never two
        invited.append(n.whatsapp.sent[1][1][1][0][0].startswith("play:"))
    assert invited == [False, True, False] and not n.db.one("SELECT * FROM games WHERE edition IS NULL")


async def test_answer_games_and_score(n, drain):
    await play(n, drain)
    for kind, win in (("fake", True), ("gap", False)):
        j = n.db.one("SELECT * FROM games WHERE kind=? AND edition IS NULL", kind)
        correct_index = json.loads(j["data"])["correct_index"]
        says(n, "x", "button", button=f"game:{j['id']}:{correct_index if win else (correct_index + 1) % 3}")
        says(n, "x", "button", button=f"game:{j['id']}:{correct_index}")  # a second tap does not count
    await drain(n)
    assert n.db.score(reader(n)["id"]) == (1, 2)
    shown = [s[1] for s in n.whatsapp.sent if s[0] == "link"]
    lie, gap = next(a for a in shown if "Você pegou a mentira" in a[0]), next(a for a in shown if "Era *o código*" in a[0])
    assert "aosfatos.org" in lie[1] and lie[3].endswith(".jpg")  # the button goes under the image
    drawn = json.loads(n.db.one("SELECT data FROM games WHERE kind='gap' AND edition IS NULL")["data"])["images"][1]
    sent = gap[3].rsplit("/", 1)[1]
    assert sent != drawn and (n.cfg.media / sent).exists()  # the same picture, now with the seal of the streak
    assert gap[0].endswith("🔥 Sua streak começou!") and "streak" not in lie[0]
    assert not any("http" in a[0] or "placar" in a[0] for a in shown)


async def test_answer_survives_failed_send(n, drain):
    await play(n, drain)
    j = n.db.one("SELECT * FROM games WHERE kind='gap'")
    says(n, "x", "button", button=f"game:{j['id']}:0")
    n.whatsapp.break_next = 1
    await drain(n)
    assert n.db.score(reader(n)["id"])[1] == 1
    assert n.whatsapp.kinds()[-1] == "link"


async def test_forwarded_message_is_checked(n, drain):
    says(n, "WhatsApp vai cobrar!!", forwarded=True)
    await drain(n)
    assert n.whatsapp.kinds()[:2] == ["text", "link"]
    assert n.whatsapp.sent[1][1][0].startswith("*Falso.*") and n.whatsapp.sent[1][1][1:3] == ("Ler em aosfatos.org", "https://aosfatos.org/3")
    assert n.db.one("SELECT status FROM fact_checks")["status"] == "closed"
    assert "Falso: O WhatsApp vai cobrar" in await n.memory.read(reader(n)["id"], "/index.md")


async def test_not_worth_checking_becomes_conversation(n, drain):
    asked = []

    async def converse(r):
        asked.append(r["id"])
    n.converse = converse
    r, _ = n.db.reader(PHONE)
    n.db.run("UPDATE readers SET onboarding_status='done'")
    says(n, "bom dia família", forwarded=True)
    says(n, "bom dia " + "com muita paz e alegria " * 20)
    await drain(n)
    assert len(asked) == 2 and n.whatsapp.sent == [] and not n.db.one("SELECT * FROM fact_checks")
    n.db.enqueue("check_claim", r["id"], {"text": "bom dia", "asked": True})  # requested by nino: no going around in circles
    await drain(n)
    assert len(asked) == 2 and n.whatsapp.kinds() == ["text"]


async def test_unconfirmed_stays_open_then_returns(n, drain):
    n.web.no_evidence = True
    says(n, "WhatsApp vai cobrar!!", forwarded=True)
    await drain(n)
    assert n.whatsapp.kinds() == ["text", "image", "sticker", "buttons", "topic_list", "buttons"]
    assert "Sem confirmação" in n.whatsapp.sent[1][1][1]
    n.db.run("UPDATE fact_checks SET next_check='2000'")
    n.db.run("UPDATE readers SET created='2999'")  # no edition in the middle of the test
    assert n.tick()["fact_checks"] == 1 and n.tick()["fact_checks"] == 0
    await drain(n)
    assert len(n.whatsapp.sent) == 6  # nothing changed: silence
    n.web.no_evidence = False
    n.db.run("UPDATE fact_checks SET next_check='2000'")
    n.tick()
    await drain(n)
    assert n.whatsapp.kinds()[6:] == ["link"] and "Lembra que você me perguntou" in n.whatsapp.sent[6][1][0]
    assert n.db.one("SELECT status FROM fact_checks")["status"] == "closed"


async def test_outside_window_holds_and_delivers_later(n, drain):
    await onboard(n, drain)
    n.whatsapp.sent.clear()
    n.db.run("DELETE FROM editions"), n.db.run("DELETE FROM games"), n.db.run("DELETE FROM seen"), n.db.run("DELETE FROM tasks")
    n.db.run("UPDATE readers SET last_incoming='2000'")
    n.request_edition(reader(n)["id"])
    await drain(n)
    assert n.whatsapp.sent == []
    says(n, "x", "button", button="open:x")
    await drain(n)
    assert n.whatsapp.kinds() == ["carousel", "buttons"]


async def test_template_links_outside_window(n, drain):
    n.cfg.template_news_url = "nino_news_url"
    await onboard(n, drain)
    n.whatsapp.sent.clear()
    n.db.run("UPDATE editions SET status='making'")
    n.db.run("UPDATE stories SET sent=NULL")
    n.db.run("DELETE FROM tasks")
    n.db.run("UPDATE readers SET last_incoming='2000'")
    n.request_edition(reader(n)["id"])
    await drain(n)
    (kind, args, _), = n.whatsapp.sent
    row = n.db.one("SELECT token,data,sent FROM stories ORDER BY position")
    assert kind == "template_link" and args[0] == "nino_news_url" and args[1][0] == json.loads(row["data"])["headline"] and args[2] == row["token"]
    assert not row["sent"] and not n.db.window_open(reader(n)["id"])
    says(n, "Ler agora", "button", button="open:news")
    await drain(n)
    assert n.whatsapp.kinds()[:3] == ["template_link", "carousel", "buttons"]
    assert n.whatsapp.kinds().count("carousel") == 1 and all(x["sent"] for x in n.db.all("SELECT sent FROM stories"))


async def test_long_text_and_links_are_checked_without_asking(n, drain):
    await onboard(n, drain)
    for text in ("URGENTE " + "repassem para todos os grupos " * 12, "https://a.com/1"):
        n.whatsapp.sent.clear()
        says(n, text)
        await drain(n)
        assert n.whatsapp.kinds() == ["text", "link"]
    assert any("robô de cozinha" in str(q[2]) for q in n.llm.requests if q[1] == "Triage")  # the page was read


async def test_game_is_not_sent_when_checker_rejects(n, drain):
    n.llm.overrides[S.Check] = lambda h: S.Check(reason="the source does not say that", result="silent")
    await onboard(n, drain)
    assert n.whatsapp.kinds().count("carousel") == 0
    assert n.db.one("SELECT COUNT(*) c FROM games")["c"] == 0
    assert "não saiu" in n.whatsapp.sent[-1][1][0]


async def test_invented_quote_is_dropped(n):
    sources = await n.reporter.about("robôs")
    assert sources and all(len(f.excerpts) == 1 and "Inventado" not in f.as_text() for f in sources)


async def test_stop_is_an_ordinary_message(n, drain):
    await onboard(n, drain)
    talked = []

    async def converse(r):
        talked.append(r["id"])
    n.converse = converse
    for word in ("stop", "Parar"):
        says(n, word)
        await drain(n)
    assert len(talked) == 2 and reader(n)["active"] == 1


async def test_writing_undoes_it_was_not_me(n, drain):
    await onboard(n, drain)
    n.db.run("DELETE FROM tasks"), n.db.run("UPDATE readers SET created='2000', active=0")
    assert n.tick()["editions"] == 0
    talked = []

    async def converse(r):
        talked.append(r["id"])
    n.converse = converse
    says(n, "oi")
    await drain(n)
    assert talked and reader(n)["active"] == 1


async def test_only_allowed_and_no_duplicates(n):
    assert says(n, "hi")
    e = Incoming(phone=PHONE, id="igual", kind="text", text="hi")
    assert n.receive(e, "z1") and not n.receive(e, "z2") and not n.receive(Incoming(phone=PHONE, id="other", kind="text"), "z1")
    n.cfg.__dict__["allowed_phones"] = {"5511"}
    assert not says(n, "hi")


async def test_old_events_never_become_news(n):
    from datetime import date
    read = n.llm.structured

    async def dated(role, system, user, kind, max_tokens=0):
        r = await read(role, system, user, kind, max_tokens)
        if kind is S.Reading:
            r.happened = "2026-11-21" if "Lumen" in r.title else "2026-12-27"
        return r
    n.llm.structured = dated
    found = await n.reporter.of_the_day("", set(), today=date(2026, 12, 29))
    assert {f.url for f in found} == {"https://b.com/2"}


async def test_known_outlets_come_first(n):
    from conftest import PAGE, PAGE2

    from nino.news import Hit, known
    assert known("https://www.gov.br/x") and known("https://science.nasa.gov/x") and known("https://www1.folha.uol.com.br/x") and known("https://web.mit.edu/x")
    assert not known("https://karlobag.eu/x") and not known("https://fakeg1.globo.com.evil.net/x") and not known("https://notbbc.com/x")
    pages = {"https://obscure.net/1": PAGE, "https://bbc.com/1": PAGE, "https://reuters.com/2": PAGE2}
    n.web.pages = pages

    async def search(q, **k):
        return [Hit(u, u, "") for u in pages]
    n.web.search = search
    assert {f.outlet for f in await n.reporter.of_the_day("", set())} == {"bbc.com", "reuters.com"}
    del pages["https://reuters.com/2"], pages["https://bbc.com/1"]
    assert {f.outlet for f in await n.reporter.of_the_day("", set())} == {"obscure.net"}

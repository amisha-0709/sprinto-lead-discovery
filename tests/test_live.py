"""The Live page: its data feed, the visitor's search, sending, and prospects answered at the same time."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from sprinto_leads import config, inbox, live, livesearch, server
from sprinto_leads.costs import Ledger, job
from sprinto_leads.extract import AUDITED
from sprinto_leads.fetch import Page
from sprinto_leads.gmail import Gmail
from sprinto_leads.research import MENTIONED, certification_doubt, gates, recheck, research
from sprinto_leads.review import Reviewer
from sprinto_leads.sequence2 import Scheduler, exact_words
from sprinto_leads.suppress import Suppression
from tests.fakes import FakeFetcher, html, q
from tests.fakes import FakeLLM as PageLLM
from tests.test_gmail import FakeGoogle, google_client  # noqa: F401  (fixture)
from tests.test_sequence2 import FakeCal, slots


def lead(n: str, verified=True, score=65, verdict="review") -> dict:
    return {"company": n.title(), "domain": f"{n}.test", "verdict": verdict, "contact": {"name": f"Ann {n}", "title": "CTO"},
            "email": {"address": f"ann@{n}.test", "verified": verified}, "fields": {}, "pages": [], "rejected": [], "flags": [],
            "news": {"url": "https://news.test/a"},
            "score": {"total": score, "signals": [{"key": "growth", "points": 15}, {"key": "cert_gap", "points": 15}]}}


def draft(body="Hi Ann, a note about SOC 2 for your team.") -> dict:
    return {"status": "pending", "versions": [{"v": 1, "subject": "SOC 2", "body": body, "lessons_version": 0,
                                               "personalization": 67, "contact": "x"}]}


class AgentLLM:
    """Reads by keyword, slowly enough that answering one by one would show."""
    ledger = None

    def __init__(self, wait=0.0):
        self.wait, self.now, self.most, self.lock = wait, 0, 0, threading.Lock()

    def json(self, prompt, system, model=None, max_tokens=0):
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(self.wait)
        with self.lock:
            self.now -= 1
        if "decide what" in system:
            text = prompt.split("<<<\n")[1].split("\n>>>")[0]
            if "remove" in text:
                return {"kind": "opt_out", "quote": "please remove us", "note": "Wants no more email."}
            return {"kind": "interested", "quote": "Tell me  MORE", "note": "Open to talking."}
        if "TO OFFER" in prompt.upper():
            block = prompt.split("Times to offer")[1].split("FACTS")[0]
            return {"subject": "Re: x", "body": "Hi\n" + "\n".join(l[2:] for l in block.splitlines() if l.startswith("- ")), "unanswered": []}
        return {}


@pytest.fixture
def desk(tmp_path):
    names = ["alpha", "beta", "gamma"]
    google = FakeGoogle()
    gmail = Gmail(tmp_path, http=google)
    gmail.finish("code", "https://x.test/cb")
    rv = Reviewer(tmp_path, [lead(n) for n in names], AgentLLM(), read_only=False)
    rv._work = lambda: None
    rv.book.data.update({f"{n}.test": draft() for n in names})
    return tmp_path, google, gmail, rv


def send(rv, gmail, lid, to):
    with rv.sending(lid):
        rv.review(lid, "edit", "SOC 2", "Hi Ann, edited.", to=to, base=1)
        m = rv.ready_to_send(lid, to)
        res = gmail.send(m["to"], m["subject"], m["body"])
        rv.mark_sent(lid, m["to"], gmail={**res, "subject": m["subject"]})


def test_three_prospects_in_one_inbox_are_answered_at_the_same_time(desk):
    tmp, google, gmail, rv = desk
    sup, llm, sent = Suppression(tmp), AgentLLM(wait=0.15), []
    for n in ("alpha", "beta", "gamma"):
        send(rv, gmail, f"{n}.test", "judge@demo.test")          # the address the Growth Lead typed in
    s = Scheduler(tmp, llm, calendar=FakeCal(slots()), autopilot=lambda: True, booker=lambda st, sl: {},
                  mailer=lambda lid, to, su, bo: sent.append(lid),
                  suppress=lambda e, lid: sup.add(e, lid, shared=e != f"ann@{lid}"))
    google.reply("t1", "judge@demo.test", "Sounds interesting. Tell me more!")
    google.reply("t2", "judge@demo.test", "Not a fit, please remove us.")
    google.reply("t3", "judge@demo.test", "Tell me more")
    with ThreadPoolExecutor(4) as pool:
        for _ in range(3):                                       # overlapping passes must not answer twice
            inbox.check(gmail, rv, s, log=lambda m: None, only=inbox.active(rv, 1), pool=pool)
    assert sorted(sent) == ["alpha.test", "gamma.test"] and llm.most > 1
    assert sup.has("judge@demo.test", "beta.test") and not sup.has("judge@demo.test", "alpha.test")
    snap = live.snapshot({"leads": rv.leads}, rv, s.view, sup.has, {}, {}, [])
    by = {t["id"]: t for t in snap["talks"]}
    assert by["beta.test"]["status"] == "stopped" and by["beta.test"]["reading"]["quote"] == "please remove us"
    assert "Chose not to reply" in by["beta.test"]["reading"]["did"]
    assert by["alpha.test"]["reading"]["quote"] == "Tell me more" and by["alpha.test"]["reading"]["label"] == "Interested"
    c = snap["counters"]
    assert c["sent"] == 3 and c["replies"] == 3 and c["meetings"] == 0
    assert any(e["kind"] == "silent" and e["who"] == "Beta" for e in snap["log"])
    assert [e["at"] for e in snap["log"]] == sorted((e["at"] for e in snap["log"]), reverse=True)


def test_an_email_is_never_sent_twice_by_a_double_click(desk):
    _, google, gmail, rv = desk
    with rv.sending("alpha.test"):
        with pytest.raises(ValueError, match="already being sent"):
            with rv.sending("alpha.test"):
                pass
    send(rv, gmail, "alpha.test", "judge@demo.test")
    with pytest.raises(ValueError, match="already sent"):
        send(rv, gmail, "alpha.test", "judge@demo.test")
    assert len(google.sent) == 1


def test_disagreement_is_measured_against_the_draft_on_screen(desk):
    _, _, _, rv = desk
    rv.book.data["alpha.test"]["versions"].append({"v": 2, "subject": "New", "body": "Totally different words here now",
                                                   "lessons_version": 1, "personalization": 67})
    assert rv.review("alpha.test", "edit", "SOC 2", "Hi Ann, a note about SOC 2 for your team.", base=1)["disagreement"] == 0


def test_a_blocked_real_address_stays_blocked(tmp_path):
    sup = Suppression(tmp_path)
    sup.add("ann@a.test", "a.test")
    assert sup.has("ann@a.test", "b.test")


def test_only_verified_unsent_fits_are_ready_and_picks_are_kept(desk):
    tmp, _, gmail, rv = desk
    rv.leads += [lead("guess", verified=False, score=95), lead("out", verdict="disqualified", score=99)]
    rv.book.data.update({"guess.test": draft(), "out.test": draft()})
    never = lambda e, l="": False
    snap = live.snapshot({"leads": rv.leads}, rv, lambda i: {}, never, {}, {}, ["gamma.test", "guess.test"])
    assert [c["id"] for c in snap["ready"]] == ["gamma.test"] and snap["ready"][0]["to"] == "ann@gamma.test"
    assert {c["id"] for c in snap["choices"]} == {"alpha.test", "beta.test", "gamma.test"}
    p = live.Picks(tmp / "p.json")
    assert p.set(["beta.test", "out.test"], {"beta.test"}) == ["beta.test"] == p.get()
    with pytest.raises(ValueError):
        p.set(["out.test"], {"beta.test"})


def test_quote_must_really_be_in_the_reply():
    long = "Thanks for writing. " * 8 + "We’re not looking right now."
    assert exact_words("we're not looking", long) == "We're not looking"
    assert exact_words("please call me tomorrow", long) == ""
    assert exact_words("made up", "Tell me more!") == "Tell me more!"


def test_reply_time_runs_from_gmail_to_the_answer():
    d = {"inbox": [{"at": "2026-12-22T10:00:00+00:00", "fed": True}, {"at": "2026-12-22T10:05:00+00:00", "fed": True}]}
    th = {"log": [{"at": "2026-12-22T10:00:06+00:00", "msg": "answer reply sent by the agent: x"},
                  {"at": "2026-12-22T10:05:04+00:00", "msg": "confirm reply sent by the agent"}]}
    assert [t for _, t in live.reply_seconds(d, th)] == [6, 4]


# --- company size and unclear certificates ----------------------------------------------------------------
@pytest.mark.parametrize("n,quote,why", [(600, "a team of 600", "too large"), (2000, "2,000 people", "too large"),
                                         (29, "we are 29 people", "too small"), (30, "30+ team members", None), (45, "45 people", None),
                                         (50, "50", None), (200, "200", None), (220, "220 people", None)])
def test_company_size(n, quote, why):
    got = gates({"headcount": {"value": n, "quote": quote}})
    assert (got is None) if why is None else got.startswith(why)


def test_saved_lead_of_the_wrong_size_is_ruled_out():
    l = lead("big")
    l["fields"] = {"headcount": {"value": 600, "quote": "600 people"}}
    assert recheck(l)["verdict"] == "disqualified" and recheck(lead("ok"))["verdict"] == "review"


def test_a_certificate_the_model_missed_is_flagged_for_a_person():
    f = FakeFetcher({"https://acme.test": html("Payroll software for finance teams. Security: SOC 2 compliance, SSO.")})
    llm = PageLLM({"home": {"sells_to_business": q(True, "Payroll software for finance teams")}})
    r = research({"company": "Acme", "domain": "acme.test", "news": {}}, f, llm)
    assert any(x["why"] == MENTIONED for x in r["rejected"]) and certification_doubt(r["fields"], r["pages"], r["rejected"])
    assert any("not clear whose" in x for x in r["flags"]) and AUDITED


# --- the visitor's search ------------------------------------------------------------------------------------
def rss(names):
    day = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    return "<rss><channel>" + "".join(f"<item><title>{n} raises Series B</title><link>https://news.test/{n}</link>"
                                      f"<pubDate>{day}</pubDate><description>d</description></item>" for n in names) + "</channel></rss>"


class SearchLLM(PageLLM):
    def json(self, prompt, system, model=None, max_tokens=0):
        if "numbered headline" in prompt:
            rows = [l for l in prompt.split("\n\n")[-1].splitlines() if l[:1].isdigit()]
            return [{"n": int(l.split(".")[0]), "is_funding_round": True, "company": l.split(". ")[1].split(" ")[0],
                     "round": "series b", "b2b_software": True, "what": "software"} for l in rows]
        if "candidate official website" in prompt:
            return {"domains": []}
        return super().json(prompt, system, model, max_tokens)


def test_live_search_finds_ten_and_without_a_list_to_save_to_never_calls_hunter(tmp_path, monkeypatch):
    names = [f"Acme{i:02d}" for i in range(14)]
    pages = {"https://feed.test": rss(names)}
    for i, n in enumerate(names):
        if i != 2:                                              # one has no website: a spare takes its place
            pages[f"https://news.test/{n}"] = html(f"<article>{n} raised</article>", links=[]).replace(
                "raised", f'<a href="https://{n.lower()}.com/">{n}</a> raised')
        pages[f"https://{n.lower()}.com"] = html("Software for finance teams. Enterprise plan. " + ("Team of 600 people." if i == 1 else ""))
    monkeypatch.setattr(config, "FEEDS", {"x": "https://feed.test"})
    monkeypatch.setattr("sprinto_leads.hunter.Hunter.__init__", lambda *a, **k: pytest.fail("Hunter must stay off"))
    llm = SearchLLM({"home": {"sells_to_business": q(True, "Software for finance teams"), "enterprise_tier": q(True, "Enterprise plan"),
                              "headcount": q(600, "Team of 600 people")}})
    ledger = Ledger(tmp_path / "costs.json")
    (tmp_path / "leads.json").write_text("untouched")
    s = livesearch.LiveSearch(tmp_path, llm, ledger, fetcher=lambda: FakeFetcher(pages))
    s.start()
    with pytest.raises(ValueError, match="already running"):
        s.start()
    for _ in range(100):
        if not s.state()["running"]:
            break
        time.sleep(0.05)
    st = s.state()
    assert not st.get("error") and len(st["companies"]) == 10
    big = next(c for c in st["companies"] if c["company"] == "Acme01")
    assert big["verdict"] == "disqualified" and "600 employees" in big["why"]
    assert all(c["sources"][0]["label"] == "Funding news" for c in st["companies"])
    assert (tmp_path / "leads.json").read_text() == "untouched"
    with pytest.raises(ValueError, match="just finished"):
        s.start()
    again = livesearch.LiveSearch(tmp_path, llm)                # after a restart the last result is still there
    assert len(again.state()["companies"]) == 10
    again.s["starts"] = [time.time() - 60] * livesearch.PER_DAY
    with pytest.raises(ValueError, match="used up"):
        again.start()


def test_costs_are_booked_to_the_job(tmp_path):
    led = Ledger(tmp_path / "c.json")
    with job("reply", "a"):
        led.add(0.002)
        led.add(0.001)
    led.count("reply", 2)
    with job("search", "s1"):
        led.add(0.03)
    s = Ledger(tmp_path / "c.json").summary()
    assert s["per_reply"] == 0.0015 and s["total"] == 0.033 and led.usd("search", "s1") == 0.03


# --- over HTTP ---------------------------------------------------------------------------------------------------
def test_live_page_over_http(tmp_path, monkeypatch):
    from tests.test_server import call
    google = FakeGoogle()
    monkeypatch.setattr(server, "Gmail", lambda d: Gmail(d, http=google))
    monkeypatch.setattr(config, "GMAIL_FAST_SECONDS", 0.1)
    Gmail(tmp_path, http=google).finish("code", "https://x.test/cb")
    (tmp_path / "leads.json").write_text(json.dumps({"leads": [lead("alpha"), lead("beta")]}))
    (tmp_path / "drafts.json").write_text(json.dumps({"alpha.test": draft(), "beta.test": draft()}))
    port = 8797
    threading.Thread(target=server.serve, args=(port, tmp_path, AgentLLM()), daemon=True).start()
    time.sleep(0.5)
    code, s = call(port, "/api/live")
    assert code == 200 and [c["to"] for c in s["ready"]] == ["ann@alpha.test", "ann@beta.test"] and s["gmail"]["connected"]
    assert s["counters"]["cost_jobs"] == {}                                             # the Live page's cost breakdown
    mail = {"lead_id": "alpha.test", "to": "judge@demo.test", "subject": "SOC 2", "body": "Hi Ann, about Alpha.", "v": 1}
    assert call(port, "/api/live/send", {**mail, "body": " "})[0] == 400 and not google.sent
    assert call(port, "/api/live/send", mail)[0] == 200 and google.sent[0]["msg"]["To"] == "judge@demo.test"
    assert call(port, "/api/live/send", mail)[0] == 400 and len(google.sent) == 1
    google.reply("t1", "judge@demo.test", "Not a fit, please remove us.")
    for _ in range(40):
        s = call(port, "/api/live")[1]
        if s["talks"] and s["talks"][0]["status"] == "stopped":
            break
        time.sleep(0.2)
    assert s["talks"][0]["status"] == "stopped" and s["talks"][0]["to"] == "judge@demo.test"
    out = [m["msg"]["To"] for m in google.sent]           # them once, and one note to the Growth Lead's own inbox
    assert out[0] == "judge@demo.test" and "judge@demo.test" not in out[1:] and len(out) <= 2
    assert call(port, "/api/live/send", {**mail, "lead_id": "beta.test"})[0] == 200    # the shared inbox is not blocked
    assert call(port, "/api/live/picks", {"ids": ["beta.test"]})[0] == 400             # already emailed


def test_a_real_fetcher_logs_a_page_and_a_broken_page_never_stops_an_answer(tmp_path, monkeypatch):
    from sprinto_leads.fetch import Fetcher
    from sprinto_leads.knowledge import Knowledge
    f = Fetcher()
    monkeypatch.setattr(f, "_get", lambda u: Page(u, True, 200, "", "<p>hi</p>", u))
    assert f.get("https://a.test").ok and f.log[0]["chars"] == 9
    class Broken:
        def get(self, u):
            raise RuntimeError("boom")
    assert "Sprinto" in Knowledge(tmp_path, Broken(), ["https://a.test"]).text()


def test_every_eval_case_is_complete_and_the_tool_cases_pass():
    from sprinto_leads import evals
    cases = json.loads(evals.CASES.read_text())
    assert len({c["id"] for c in cases}) == len(cases)
    for c in cases:
        assert all(c.get(k) for k in ("id", "point", "input", "expected", "assertion")) and c["severity"] in evals.SEVERITIES
        assert c["kind"] in evals.KINDS or c["tool"] in evals.TOOLS
    rep = evals.run(None, "code", log=lambda m: None, workers=8)
    assert rep["ships"] and rep["passed"] == rep["total"] == sum(c["kind"] == "tool" for c in cases), [r for r in rep["results"] if not r["pass"]]


def test_evals_rerun_only_failures_on_fresh_wording_and_a_critical_miss_blocks(tmp_path):
    from sprinto_leads import evals
    class Reader:
        seen = []
        def json(self, prompt, system, model=None, max_tokens=0):
            text = prompt.split("<<<\n")[1].split("\n>>>")[0]
            self.seen.append(text)
            return {"kind": "interested" if "Not a fit" in text else "opt_out", "quote": text}
    names = ("remove-us", "opt-out-indirect")
    first = evals.run(Reader(), names=names, log=lambda m: None)
    assert not first["ships"] and {r["id"]: r["pass"] for r in first["results"]} == {"remove-us": False, "opt-out-indirect": True}
    Reader.seen.clear()
    again = evals.run(Reader(), "failed", first, names=names, log=lambda m: None)
    assert again["ships"] and again["ran"] == 1 and Reader.seen == ["Please take me off your list."] and again["total"] == 2


def test_an_eval_conversation_is_never_booked_as_a_reply(tmp_path):
    from sprinto_leads.costs import Ledger, job
    led = Ledger(tmp_path / "c.json")
    with job("evals", "x"), job("reply", "acme.com"):
        led.add(0.5)
        led.count("reply")
    assert led.usd("evals") == 0.5 and led.summary()["per_reply"] is None and led.usd("reply") == 0
    with job("reply", "acme.com"):
        led.add(0.1)
        led.count("reply")
    assert led.summary()["per_reply"] == 0.1


def test_a_wary_prospect_gets_one_plain_answer_and_is_never_chased(tmp_path):
    from sprinto_leads import evals
    class Wary:
        def json(self, prompt, system, model=None, max_tokens=0):
            if "decide what" in system:
                return {"kind": "question", "wary": True, "quote": "who gave you my email"}
            assert "No times, no pitch" in prompt
            return {"subject": "Re: x", "body": "It came from Hunter.io.", "unanswered": []}
    d = evals.Desk(tmp_path, Wary())
    v = d.say("Who gave you my email?")
    assert len(d.sent) == 1 and v["reply_status"] == "maybe" and not v.get("times_proposed")
    d.agent.tick(evals._workdays(6))
    assert len(d.sent) == 1 and d.agent.view("ledgerly.test")["outcome"] == "no_response"


def test_program_errors_never_reach_the_live_page():
    from sprinto_leads.live import plain
    msg, kind = plain("handed to the Growth Lead: could not write the reply ('Page' object has no attribute 'text')")
    assert msg == "Passed to you: the answer could not be written" and kind == "you"


def test_one_unreadable_thread_does_not_silence_the_others():
    from concurrent.futures import ThreadPoolExecutor
    msg = {"id": "m1", "at": 1.0, "from": "p@y.com", "from_name": "", "subject": "", "message_id": "", "text": "", "bounce": False}
    class G:
        email = "me@x.com"
        def thread(self, t):
            if t == "gone":
                raise RuntimeError("404")
            return [msg]
    class Book:
        data = {"a": {"status": "sent", "sent": {"thread_id": "gone"}}, "b": {"status": "sent", "sent": {"thread_id": "ok"}}}
        def save(self):
            pass
    class R:
        book = Book()
    assert inbox.check(G(), R(), None, log=lambda m: None, pool=ThreadPoolExecutor(1))["new_replies"] == 1
    with pytest.raises(RuntimeError):
        inbox.check(G(), R(), None, log=lambda m: None, only={"a"})


def test_soc_2_with_a_hyphen_counts_and_a_bare_mention_is_flagged():
    from sprinto_leads.extract import certs
    from sprinto_leads.research import certification_doubt
    for name in ("SOC-2 Type II", "SOC\u20112 Type II", "SOC2", "SOC 2"):
        assert certs([{"name": name, "status": "certified"}], f"{name} certified")[0]["status"] == "certified"
    f = lambda status: {"certifications": {"value": [{"name": "SOC 2", "status": status}], "quote": "q"}}
    assert certification_doubt(f("mentioned"), [], []) and not certification_doubt(f("in_progress"), [], [])
    assert not certification_doubt({"certifications": {"value": [{"name": "GDPR", "status": "mentioned"}]}}, [], [])


def test_a_stalled_page_is_a_failed_page_not_a_crash(monkeypatch):
    import urllib3
    from sprinto_leads.fetch import Fetcher
    f = Fetcher()
    class Raw:
        def read(self, *a, **k):
            raise urllib3.exceptions.ProtocolError("stalled")
    class Resp:
        status_code, encoding, headers, url, raw = 200, "utf-8", {}, "https://a.test", Raw()
    monkeypatch.setattr(f, "allowed", lambda u: True)
    monkeypatch.setattr(f.session, "get", lambda *a, **k: Resp())
    assert not f.get("https://a.test").ok


def test_search_says_so_when_the_model_is_down_and_never_lists_a_company_twice(tmp_path, monkeypatch):
    from sprinto_leads import livesearch as ls
    s = ls.LiveSearch(tmp_path, None)
    s.s.update(id="s1", log=[], companies=[])
    monkeypatch.setattr(s, "_headlines", lambda: [{"headline": "Acme raises", "summary": "", "url": "", "source": "x", "date": None, "feed": "x"}])
    monkeypatch.setattr(ls, "triage", lambda b, llm: [])
    s._run()
    assert "Try again" in s.state()["error"] and not s.state()["running"]
    monkeypatch.setattr(ls, "resolve", lambda row, f, llm: {"domain": "acme.com", "company": row["company"]})
    monkeypatch.setattr(ls, "research", lambda t, f, llm: {**t, "verdict": "review", "score": {"total": 50, "signals": []}, "pages": []})
    s._research([{"company": "Acme"}, {"company": "Acme Technologies"}], time.time())
    assert [c["id"] for c in s.state()["companies"]] == ["acme.com"]


def test_first_requests_at_the_same_moment(tmp_path):
    """The page asks for two things at once on its first load; both prepared the database and one crashed."""
    from concurrent.futures import ThreadPoolExecutor
    from sprinto_leads.sequence2 import Scheduler
    for n in range(5):
        s = Scheduler(tmp_path / str(n), None)
        with ThreadPoolExecutor(8) as ex:
            assert all(r == {} for r in ex.map(lambda _: s.state(), range(40)))


def test_the_search_puts_companies_not_on_the_list_first(tmp_path, monkeypatch):
    (tmp_path / "leads.json").write_text(json.dumps({"leads": [{"company": "Alpha", "domain": "alpha.test", "news": {"headline": "Alpha raises"}}]}))
    s = livesearch.LiveSearch(tmp_path, None)
    s.s = {"id": "s1", "log": [], "companies": []}
    rows = [{"headline": "Alpha raises"}, {"headline": "Alpha adds more", "company": "ALPHA "}, {"headline": "Beta raises", "company": "Beta"}]
    monkeypatch.setattr(s, "_headlines", lambda: [{"headline": r["headline"]} for r in rows])
    monkeypatch.setattr(livesearch, "triage", lambda batch, llm: rows)
    monkeypatch.setattr(livesearch, "fill_rounds", lambda *a: None)
    monkeypatch.setattr(livesearch, "rubric1", lambda r: (r, []))
    s.new_fetcher = lambda: None
    assert [r["headline"] for r in s._candidates(time.time())] == ["Beta raises", "Alpha raises", "Alpha adds more"]


def test_the_log_starts_with_what_was_done_before_the_first_email():
    at = "2026-12-20T0{}:00:00+00:00".format
    v = lambda n, h, lv=0: {"v": n, "created": at(h), "lessons_version": lv}
    drafts = {"a": {"status": "sent", "review_id": "r1", "versions": [v(1, 2)]},
              "b": {"status": "pending", "versions": [v(1, 3), v(2, 5, 1), v(3, 6, 1), v(4, 7)]},  # v4 used no lesson
              "old": {"status": "pending", "versions": [{"v": 1}]}}                               # saved without a time
    records = [{"id": "r1", "at": at(4), "company": "A", "action": "edit", "disagreement": 40},   # sent: has its own line
               {"id": "r2", "at": at(4), "company": "B", "action": "edit", "disagreement": 12.4},
               {"id": "r3", "at": at(4), "company": "C", "action": "approve", "disagreement": 0},
               {"id": "r4", "at": at(4), "company": "D", "action": "reject"}]
    run = {"generated_at": at(1), "discovery": {"headlines": 1085}, "leads": [lead("x"), lead("y", verdict="drop")]}
    got = live.history(run, drafts, records, [{"rule": "Keep the ask short", "created": at(5)}])
    assert [(e["who"], e["msg"]) for e in got] == [
        ("", "Read 1,085 funding headlines"), ("", "Researched 2 companies and shortlisted 1"),
        ("", "Wrote 2 draft emails"), ("", "Rewrote 1 draft email using your lessons"),
        ("B", "You edited the draft (12% changed)"), ("C", "You approved the draft"), ("D", "You rejected the draft"),
        ("", "Learned from your edits: Keep the ask short")]
    assert live.history({}, {}, [], []) == []


class FakeHunter:
    """Knows a CTO at every company; `down` answers as Hunter does without a key."""
    made, down = [], ""

    def __init__(self, max_calls=2):
        self.calls, self.max_calls, self.disabled_reason = 0, max_calls, ""
        FakeHunter.made.append(self)

    def domain_people(self, domain):
        from sprinto_leads.hunter import HunterUnavailable
        self.calls += 1
        if self.down:
            raise HunterUnavailable(self.down)
        return [{"name": "Ira Bose", "title": "CTO", "rung": 1, "rung_label": "CTO", "quote": "CTO", "source_url": "https://hunter.io", "source": "hunter",
                 "hunter_email": f"ira@{domain}", "hunter_confidence": 99, "hunter_status": "valid"}]


def found(n, score, verdict="review"):
    return {**lead(n, score=score, verdict=verdict), "contact": None, "email": None, "article_text": "x"}


def finish_search(s, leads):
    s.s = {"id": "s1", "log": [], "companies": [], "saved": [], "note": "", "hunter": s.s.get("hunter", [])}
    s.full = {l["domain"]: l for l in leads}
    s._contacts()


def test_the_search_looks_up_and_drafts_the_best_three_new_fits(tmp_path, monkeypatch):
    monkeypatch.setattr(livesearch, "find_contact", lambda l, f, m: {"contact": None, "alternates": [], "email": None})
    monkeypatch.setattr(FakeHunter, "made", [])
    (tmp_path / "leads.json").write_text(json.dumps({"leads": [lead("known")]}))
    got = []
    s = livesearch.LiveSearch(tmp_path, None, fetcher=lambda: None, hunter=FakeHunter, save=lambda l: got.append(l) or True)
    new = [found("known", 99), found("out", 90, "disqualified"), found("a", 80), found("b", 70), found("c", 60), found("d", 55)]
    finish_search(s, new)
    assert {l["domain"] for l in got} == {"a.test", "b.test", "c.test"} == set(s.s["saved"]) and len(s.s["hunter"]) == 3
    assert all(l["email"]["address"] == f"ira@{l['domain']}" and l["email"]["verified"] and "article_text" not in l for l in got)
    assert any("verified by Hunter" in e["msg"] for e in s.s["log"]) and "hunter" not in s.state()
    monkeypatch.setattr(FakeHunter, "down", "Hunter key missing")               # said plainly, and tried again next time
    got.clear()
    finish_search(s, [found("e", 80)])
    assert not got and "Hunter key missing" in s.s["note"]
    s.s["hunter"] = [time.time()] * livesearch.HUNTER_PER_DAY
    made = len(FakeHunter.made)
    finish_search(s, [found("f", 80)])
    assert not got and len(FakeHunter.made) == made and "used up" in s.s["note"]


def test_a_found_company_joins_the_list_with_a_draft_and_nothing_is_sent(tmp_path, monkeypatch):
    from tests.test_server import call
    google, box = FakeGoogle(), {}
    monkeypatch.setattr(server, "Gmail", lambda d: Gmail(d, http=google))
    Gmail(tmp_path, http=google).finish("code", "https://x.test/cb")
    monkeypatch.setattr(server, "LiveSearch", lambda *a, **k: box.setdefault("s", livesearch.LiveSearch(*a, **{**k, "hunter": FakeHunter, "fetcher": lambda: None})))
    monkeypatch.setattr(livesearch, "find_contact", lambda l, f, m: {"contact": None, "alternates": [], "email": None})
    monkeypatch.setattr("sprinto_leads.review.write_draft", lambda *a, **k: {"subject": "Newco", "body": "Hi Ira", "lessons_version": 0, "personalization": 60})
    (tmp_path / "leads.json").write_text(json.dumps({"leads": [lead("alpha"), lead("beta")]}))
    (tmp_path / "drafts.json").write_text(json.dumps({"alpha.test": draft(), "beta.test": draft()}))
    threading.Thread(target=server.serve, args=(8798, tmp_path, AgentLLM()), daemon=True).start()
    time.sleep(0.5)
    before = call(8798, "/api/state")[1]
    finish_search(box["s"], [found("newco", 65), found("other", 60)])
    s = call(8798, "/api/live")[1]
    assert {c["id"] for c in s["ready"]} == {"newco.test", "other.test", "alpha.test", "beta.test"}
    new = next(c for c in s["ready"] if c["id"] == "newco.test")
    assert new["to"] == "ira@newco.test" and new["draft"]["body"] == "Hi Ira" and not google.sent
    after = call(8798, "/api/state")[1]
    assert len(after["run"]["leads"]) == len(before["run"]["leads"]) + 2 and after["drafts"]["alpha.test"] == before["drafts"]["alpha.test"]
    assert len(json.loads((tmp_path / "leads.json").read_text())["leads"]) == 4 and after["drafts"]["newco.test"]["status"] == "pending"

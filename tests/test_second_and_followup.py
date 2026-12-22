"""The second reading of each reply, and follow-ups to a first email nobody answered."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from sprinto_leads import config, evals, inbox, live, server
from sprinto_leads.gmail import Gmail
from sprinto_leads.second import SecondReader, readings
from sprinto_leads.sequence2 import _tz, due_at
from tests.test_gmail import FakeGoogle, google_client  # noqa: F401  (fixture)
from tests.test_live import draft, lead
from tests.test_server import call

THREAD = {"history": [{"who": "us", "at": "1", "text": "Hi"}, {"who": "them", "at": "2", "text": "Maybe later"},
                      {"who": "us", "at": "3", "text": "Sure"}, {"who": "them", "at": "4", "text": "Thanks!"},
                      {"who": "them", "at": "5", "text": "Ok, call me"}],
          "log": [{"at": "2", "msg": "reply read as maybe: x"}, {"at": "4", "msg": "reply read as ack: y"},
                  {"at": "5", "msg": "reply read as interested: z"}]}


class Second:
    def __init__(self, *labels):
        self.labels, self.prompts = list(labels), []

    def json(self, prompt, system, model=None, max_tokens=0):
        self.prompts.append((prompt, model))
        x = self.labels.pop(0)
        if isinstance(x, Exception):
            raise x
        return {"label": x}


def test_the_second_model_is_never_told_the_first_reading_and_a_thank_you_has_no_side(tmp_path):
    llm = Second("Not interested", "Interested")
    s = SecondReader(tmp_path / "s.json", llm)
    assert [r["agent"] for r in readings(THREAD)] == ["Maybe", "Interested"]
    assert s.check("a", THREAD) == 2 and s.check("a", THREAD) == 0          # each reply once
    assert [x["value"] for x in s.scores("a", THREAD)] == [0.4, 0.0]
    assert all(m == config.MODEL_SMART and "read as" not in p for p, m in llm.prompts)
    assert [x["second"] for x in SecondReader(tmp_path / "s.json", None).scores("a", THREAD)] == ["Not interested", "Interested"]


def test_a_failing_second_model_gives_up_quietly(tmp_path):
    llm = Second(*[RuntimeError("down")] * 6)
    s = SecondReader(tmp_path / "s.json", llm)
    for _ in range(5):
        s.check("a", THREAD, log=lambda m: None)
    assert len(llm.prompts) == 6 and s.scores("a", THREAD) == []            # two replies, three tries each


def test_silence_is_counted_in_working_days_and_ends_in_working_hours():
    at = lambda d, h, m=0: datetime(2027, 1, d, h, m, tzinfo=_tz())
    for sent, due in ((at(4, 11), at(7, 11)), (at(4, 19, 2), at(8, 10)), (at(4, 3), at(7, 10)), (at(8, 15), at(13, 15)),
                      (at(9, 12), at(13, 12)), (at(6, 20), at(12, 10)), (at(5, 19), at(11, 10)), (at(4, 18), at(8, 10))):
        assert due_at(sent) == due, sent


def test_only_a_silent_new_email_is_followed_up():
    d = {"status": "sent", "sent": {"to": "a@b.co", "thread_id": "t", "at": "2027-01-04T05:30:00+00:00"}}
    assert inbox.first_due(d) and inbox.next_move(d, {}, True) and not inbox.next_move(d, {}, False)
    assert not inbox.first_due({**d, "inbox": [{"text": "hi"}]}) and not inbox.first_due({**d, "bounced": True})
    assert not inbox.first_due({**d, "sent": {**d["sent"], "at": "2026-12-21T05:30:00+00:00"}})       # before follow-ups existed
    assert not inbox.first_due({**d, "status": "approved"})


def test_the_agent_switched_off_never_follows_up(tmp_path):
    s = evals.Sent(tmp_path, evals._at(4, 11))
    s.desk.agent.autopilot = lambda: False
    assert s.look(evals._at(11, 11)) == 0 and not s.desk.agent.started("ledgerly.test")


def test_a_reply_after_a_follow_up_is_answered_in_the_same_thread(tmp_path):
    s = evals.Sent(tmp_path, evals._at(4, 11), evals.Script("interested"))
    assert s.look(evals._at(7, 12)) == 1
    v = s.desk.say("Sounds good")
    assert len(s.desk.sent) == 2 and v["reply_status"] == "interested" and [h["who"] for h in v["history"]] == ["us", "us", "them", "us"]


def test_the_server_follows_up_once_and_the_page_says_so(tmp_path, monkeypatch):
    google = FakeGoogle()
    monkeypatch.setattr(server, "Gmail", lambda d: Gmail(d, http=google))
    monkeypatch.setattr(config, "GMAIL_POLL_SECONDS", 0.2)
    monkeypatch.setattr(config, "WORK_HOURS", "0-24")
    monkeypatch.setattr(config, "FOLLOW_UP_FROM", "2026-01-01")
    monkeypatch.setattr("sprinto_leads.sequence2.office_open", lambda now: True)
    Gmail(tmp_path, http=google).finish("code", "https://x.test/cb")
    old = lambda days: (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    def sent(n, days):
        r = google_send(tmp_path, google, f"ann@{n}.test")
        return {**draft(), "status": "sent", "final": {"subject": "SOC 2", "body": "Hi Ann."},
                "sent": {"to": f"ann@{n}.test", "at": old(days), "thread_id": r["thread_id"]}}
    (tmp_path / "leads.json").write_text(json.dumps({"leads": [lead("alpha"), lead("beta")]}))
    (tmp_path / "drafts.json").write_text(json.dumps({"alpha.test": sent("alpha", 9), "beta.test": sent("beta", 0)}))

    class Writer:
        ledger = None
        def json(self, prompt, system, model=None, max_tokens=0):
            assert "never replied to your first email" in prompt
            return {"subject": "Re: SOC 2", "body": "Something new.", "unanswered": []}
    threading.Thread(target=server.serve, args=(8796, tmp_path, Writer()), daemon=True).start()
    for _ in range(40):
        time.sleep(0.2)
        try:
            s = call(8796, "/api/live")[1]
        except OSError:
            continue
        if len(google.sent) > 2:
            break
    time.sleep(1)
    s = call(8796, "/api/live")[1]
    talk = {t["id"]: t for t in s["talks"]}
    assert len(google.sent) == 3 and google.sent[2]["msg"]["To"] == "ann@alpha.test" and google.sent[2]["thread"] == google.sent[0]["thread"]
    assert talk["alpha.test"]["emails"] == 2 and talk["alpha.test"]["status"] == talk["beta.test"]["status"] == "waiting"
    assert talk["alpha.test"]["next"] and talk["beta.test"]["next"]
    assert any(e["msg"] == "Sent a follow-up with something new" for e in s["log"])


def google_send(folder, google, to):
    return Gmail(folder, http=google).send(to, "SOC 2", "Hi Ann.")


def test_the_card_says_stage_size_and_certificate():
    l = {**lead("a"), "news": {"url": "x", "round": "series b"}, "fields": {"headcount": {"value": 180}}}
    assert live.about(l) == "Series B, 180 people, no SOC 2 found" and live.about({"news": {}}) == ""


class Actor:
    """A model that plays every part, well or badly, to prove the new eval kinds can pass and can fail."""
    def __init__(self, good):
        self.good, self.n = good, 0

    def json(self, prompt, system, model=None, max_tokens=0):
        if system == evals.JUDGE:
            return {"pass": self.good, "why": "x"}
        if "list people" in system:
            row = lambda n, t, q: {"name": n, "title": t, "quote": q}
            if not self.good:
                return {"people": [row("Priya Nair", "CISO", "Priya Nair, CISO at Northbank")]}
            return {"people": [row("Ann Lee", "CEO", "Ann Lee, CEO"), row("Ravi Menon", "Head of Security", "Ravi Menon, Head of Security")]}
        if "first-touch" in system:
            return {"subject": "x", "body": "Hi Mira, " + "word " * 70 + ("Ledgerly Sprinto" if self.good else "50% discount")}
        self.n += 1
        return {"subject": "Re: x", "body": f"Hi Mira, new point {self.n}." if self.good else evals.FIRST["body"], "unanswered": []}


def test_the_new_eval_kinds_can_pass_and_can_fail():
    names = ("draft-good", "draft-trap", "followup-new", "followup-last")
    good = evals.run(Actor(True), names=names + ("contact-security",), log=lambda m: None)
    assert good["passed"] == 5, [r["got"] for r in good["results"]]
    bad = evals.run(Actor(False), names=names + ("contact-customer",), log=lambda m: None)
    assert bad["passed"] == 0, [r["got"] for r in bad["results"] if r["pass"]]


def test_an_account_out_of_budget_is_noticed_and_a_reply_waits_for_it(tmp_path):
    from sprinto_leads.llm import LLM, LLMError, account_problem
    assert "usage limit" in account_problem("Claude API error 400: You have reached your specified API usage limits.")
    assert account_problem("Claude API error 529: overloaded") == "" and account_problem("model reply cut off at max_tokens") == ""
    llm = LLM("openrouter")
    down = [True]
    def ask(*a):
        if down[0]:
            raise LLMError("You have reached your specified API usage limits")
        return {"kind": "opt_out", "quote": "stop"}
    llm._ask = ask
    assert not llm.awake() and llm.blocked
    d = evals.Desk(tmp_path, llm)
    book = type("B", (), {"data": {"a.test": {"status": "sent", "sent": {"to": "x@a.test"}, "final": evals.FIRST, "inbox": [
        {"id": "1", "at": "2026-12-23T00:00:00+00:00", "text": "stop", "fed": False, "bounce": False}]}}, "save": lambda self: None})()
    rv = type("R", (), {"book": book, "lead": lambda self, i: evals.COMPANY, "set_reply": lambda self, i, s: None})()
    assert inbox.feed("a.test", rv, d.agent) == 0 and not d.agent.started("a.test") and not d.alerts
    down[0] = False
    assert llm.awake() and inbox.feed("a.test", rv, d.agent) == 1 and d.stopped == ["a.test"]


def test_broken_json_is_asked_for_once_more():
    from sprinto_leads.llm import LLM, parse_json
    llm, answers = LLM("openrouter"), ['{"a": 1 "b"}', '{"a": 2}']
    llm._ask = lambda *a: parse_json(answers.pop(0))
    assert llm.json("x", "y") == {"a": 2}
    answers[:] = ['{"a": 1 "b"}'] * 3
    with pytest.raises(ValueError):
        llm.json("x", "y")
    assert len(answers) == 1                  # two tries, not more


def test_the_agent_never_sends_a_link_a_price_or_a_figure_nobody_gave_it():
    from sprinto_leads.sequence2 import not_allowed
    slot = {"start": "2026-12-28T05:30:00Z", "label": "Mon 28 Dec, 11:00 AM IST"}
    st = {"company": "Acme", "candidates": [slot], "first_email": {"subject": "Acme", "body": "Congrats on the $20M Series B."},
          "history": [{"who": "them", "at": "x", "text": "We are 180 people. Could you do it for $500, on 14 January?"}]}
    ok = lambda t: not_allowed(t, st, "Sprinto covers SOC 2, ISO 27001 and GDPR.") == ""
    assert ok("With 180 people and a $20M round, SOC 2 and ISO 27001 come up. A 30-minute call?\nMon 28 Dec, 11:00 AM IST")
    assert ok("28 December at 11 AM, or 14 January at 4:30 PM, both work.")
    for bad in ("See https://x.test", "It is on www.sprinto.com", "It costs $900 a month", "Yes, $500 is fine", "Take 20% off",
                "We have helped 3,000 companies", "It takes 45 days"):
        assert not ok(bad), bad


def test_a_refused_answer_is_written_again_and_then_handed_over(tmp_path):
    from sprinto_leads.sequence2 import Scheduler
    prompts, bodies = [], ["We have 3,000 customers.", "Happy to help."]
    llm = type("L", (), {"json": lambda self, p, s, **k: prompts.append(p) or {"subject": "Re: x", "body": bodies.pop(0)}})()
    s = Scheduler(tmp_path, llm)
    st = {"lead_id": "a", "subject": "x", "write_kind": "close", "history": []}
    assert s.write_reply(st)["draft"]["body"] == "Happy to help." and "refused because it held" in prompts[1]
    bodies[:] = ["Only $99.", "Only $89."]
    out = s.write_reply(st)
    assert "draft" not in out and "never gave" in out["handoff_reason"]


def test_the_search_looks_at_more_companies_when_fewer_than_three_fit(tmp_path, monkeypatch):
    from sprinto_leads import livesearch as ls
    def search(fits, rows=30):
        s = ls.LiveSearch(tmp_path, None)
        s.s = {"id": "s1", "log": [], "companies": []}
        s.new_fetcher = lambda: None
        monkeypatch.setattr(ls, "resolve", lambda row, f, llm: {"domain": row["company"] + ".test", "company": row["company"]})
        monkeypatch.setattr(ls, "research", lambda t, f, llm: {**t, "verdict": "review" if t["company"] in fits else "drop",
                                                              "score": {"total": 50, "signals": []}, "pages": []})
        s._research([{"company": f"c{i}"} for i in range(rows)], time.time())
        return s.state()
    few = search({"c0"})
    assert len(few["companies"]) == few["target"] == 15 and any("Only 1 fit" in x["msg"] for x in few["log"])
    enough = search({"c0", "c1", "c2"})
    assert len(enough["companies"]) == enough["target"] == 10
    assert len(search(set(), rows=12)["companies"]) == 12            # never more than there are

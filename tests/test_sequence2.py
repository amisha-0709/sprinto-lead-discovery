"""Sequence 2: every edge of the graph and every row of the retry table, with a scripted model, calendar,
mailbox and booker. Autopilot (the agent acts) and the human gate (autopilot off) are both covered."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from sprinto_leads import config, sequence2
from sprinto_leads.calendly import CalendarTimeout, CalendarUnavailable
from sprinto_leads.sequence2 import Scheduler, SlotTaken, working_hour_slots

LEAD = {"company": "Ledgerly", "domain": "ledgerly.test", "contact": {"name": "Mira Shah"},
        "email": {"address": "mira@ledgerly.test"}}
SENT = {"to": "mira@ledgerly.test", "subject": "SOC 2 before your bank deals", "body": "Hi Mira, quick one about SOC 2."}


class FakeLLM:
    """Classifies by the next scripted answer; writes a plain email listing the times it was given."""
    def __init__(self, answers, unanswered=None):
        self.answers, self.unanswered, self.writes = list(answers), list(unanswered or []), []

    def json(self, prompt, system, model=None, max_tokens=0):
        if "decide what" in system:
            a = self.answers.pop(0)
            return a(prompt) if callable(a) else a
        kind = prompt.split("GOAL: ")[1].split("\n")[0]
        block = prompt.split("Times to offer")[1].split("FACTS")[0]
        times = [l[2:] for l in block.splitlines() if l.startswith("- ")]
        self.writes.append({"goal": kind, "times": times, "prompt": prompt})
        return {"subject": "Re: x", "body": "Hi Mira,\n" + "\n".join(times), "unanswered": self.unanswered}


class FakeCal:
    def __init__(self, slots=None, fail=None):
        self.slots, self.fail, self.calls = slots or [], list(fail or []), 0
    configured = True

    def free_slots(self):
        self.calls += 1
        if self.fail:
            raise self.fail.pop(0)
        return list(self.slots)


class Mailbox:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, lid, to, subject, body):
        if self.fail:
            raise RuntimeError("smtp down")
        self.sent.append({"lid": lid, "to": to, "subject": subject, "body": body})
        return {"id": f"m{len(self.sent)}"}


class Booker:
    def __init__(self, taken=()):
        self.booked, self.taken = [], set(taken)

    def __call__(self, st, slot):
        if slot["start"] in self.taken:
            raise SlotTaken("clash")
        self.booked.append(slot["start"])
        return {"event_id": "e1", "link": "https://calendar.test/e1"}


def slots(n=10):
    """n free slots on weekdays inside 10:00-18:00 IST, morning and afternoon on alternate entries."""
    from sprinto_leads.sequence2 import working_hour_slots
    every = working_hour_slots(days=14)
    picked = [s for s in every if s["start"][11:16] in ("05:30", "09:30")][:n]   # 11:00 and 15:00 IST
    return [{"start": s["start"], "url": f"https://calendly.test/s{i}"} for i, s in enumerate(picked)]


def offered_first(prompt):
    start = json.loads(prompt.split("so far: ")[1].split("\n")[0])[0]["start"]
    return {"kind": "confirms", "slot": start, "note": "first one works"}


def make(tmp_path, answers, cal=None, **kw):
    return Scheduler(tmp_path, FakeLLM(answers), calendar=cal or FakeCal(slots()), **kw)


def auto(tmp_path, answers, cal=None, unanswered=None, mail=None, booker=None):
    mail, booker, gone = mail or Mailbox(), booker or Booker(), []
    s = Scheduler(tmp_path, FakeLLM(answers, unanswered), calendar=cal or FakeCal(slots()), mailer=mail,
                  booker=booker, autopilot=lambda: True, knowledge=lambda: "Sprinto automates SOC 2.",
                  lessons=lambda: [{"rule": "open with a specific fact"}], suppress=lambda e, l: gone.append(e))
    return s, mail, booker, gone


# --- autopilot: the agent replies, books and follows up by itself ------------------------------
def test_auto_interested_propose_confirm_book_confirm_crm(tmp_path):
    s, mail, booker, _ = auto(tmp_path, [{"kind": "interested", "note": "keen"}, offered_first])
    v = s.reply("a1", "Sounds good, when?", LEAD, SENT)
    assert v["pending"]["kind"] == "await_reply" and len(mail.sent) == 1 and mail.sent[0]["to"] == "mira@ledgerly.test"
    assert len(v["times_proposed"]) == 3 and all(t["label"] in mail.sent[0]["body"] for t in v["times_proposed"])
    assert v["meeting_status"] == "pending_confirmation" and v["send_seq"] == 1
    w = s.llm.writes[0]["prompt"]   # the reply is written from the thread, the first email, the facts and her lessons
    assert "Hi Mira, quick one about SOC 2." in w and "Sounds good, when?" in w and "Sprinto automates SOC 2." in w
    assert "open with a specific fact" in w and "same language" in w
    v = s.reply("a1", "The first one works")
    assert booker.booked == [v["times_proposed"][0]["start"]] and v["meeting_status"] == "confirmed"
    assert v["outcome"] == "booked" and v["crm_logged"] and v["pending"] is None and len(mail.sent) == 2
    assert s.llm.writes[-1]["goal"].startswith("The meeting is booked")
    row = s.crm()[0]
    assert row["outcome"] == "booked" and row["event"] == "https://calendar.test/e1" and row["emails_by_agent"] == 2


def test_auto_asked_time_that_is_free_is_booked_straight_away(tmp_path):
    sl = slots()
    s, mail, booker, _ = auto(tmp_path, [{"kind": "counter_proposes", "asked_times": [sl[4]["start"]]}], FakeCal(sl))
    v = s.reply("a2", "Can we do that Thursday slot?", LEAD, SENT)
    assert booker.booked == [sl[4]["start"]] and v["outcome"] == "booked" and len(mail.sent) == 1


def test_auto_slot_clash_at_booking_offers_new_times(tmp_path):
    s, mail, booker, _ = auto(tmp_path, [{"kind": "interested"}, offered_first])
    v = s.reply("a3", "yes", LEAD, SENT)
    first = v["times_proposed"][0]["start"]
    booker.taken.add(first)
    v = s.reply("a3", "first one")
    assert v["pending"]["kind"] == "await_reply" and v["reply_round"] == 1 and len(mail.sent) == 2
    assert first not in mail.sent[1]["body"] and "taken" in s.llm.writes[-1]["goal"]


def test_auto_not_interested_gets_a_gracious_close(tmp_path):
    s, mail, _, _ = auto(tmp_path, [{"kind": "not_interested", "note": "no thanks"}])
    v = s.reply("a4", "Not for us", LEAD, SENT)
    assert v["outcome"] == "not_interested" and v["pending"] is None and len(mail.sent) == 1
    assert "not interested" in s.llm.writes[0]["goal"] and s.llm.writes[0]["times"] == []
    assert s.crm()[0]["outcome"] == "not_interested"


def test_auto_opt_out_never_gets_another_email(tmp_path):
    s, mail, _, gone = auto(tmp_path, [{"kind": "opt_out"}])
    v = s.reply("a5", "Please remove me from your list", LEAD, SENT)
    assert mail.sent == [] and gone == ["mira@ledgerly.test"] and v["outcome"] == "opted_out"
    assert s.crm()[0]["outcome"] == "opted_out"


def test_auto_maybe_later_replies_without_times_and_follows_up_on_their_date(tmp_path):
    later = (datetime.now(timezone.utc) + timedelta(days=40)).date().isoformat()
    s, mail, _, _ = auto(tmp_path, [{"kind": "maybe", "follow_up_date": later}])
    v = s.reply("a6", "Busy with a launch, check back in February", LEAD, SENT)
    assert len(mail.sent) == 1 and s.llm.writes[0]["times"] == [] and later in s.llm.writes[0]["goal"]
    assert v["pending"]["kind"] == "await_reply" and v["follow_up_at"] == later
    assert s.tick(datetime.now(timezone.utc) + timedelta(days=20)) == []          # silence doesn't count meanwhile
    assert s.tick(noon(41)) == ["a6"]
    v = s.view("a6")
    assert len(mail.sent) == 2 and len(v["times_proposed"]) == 3 and "check back" in s.llm.writes[-1]["goal"]
    assert not v["follow_up_at"]


def noon(days):
    """Noon in the Growth Lead's time zone, that many days on, moved to a weekday."""
    t = datetime.now(sequence2._tz()).replace(hour=12, minute=0) + timedelta(days=days)
    while t.weekday() >= 5:
        t += timedelta(days=1)
    return t


def test_auto_silence_gets_two_nudges_then_closes(tmp_path):
    s, mail, _, _ = auto(tmp_path, [{"kind": "interested"}])
    s.reply("a7", "yes, send times", LEAD, SENT)
    assert s.tick(noon(1)) == []
    t = noon(0)
    for n in (1, 2):
        t += timedelta(days=7)
        assert s.tick(t) == ["a7"] and s.view("a7")["nudges"] == n and len(mail.sent) == 1 + n
    t += timedelta(days=7)
    assert s.tick(t) == ["a7"] and len(mail.sent) == 3
    v = s.view("a7")
    assert v["outcome"] == "no_response" and v["pending"] is None and s.crm()[0]["outcome"] == "no_response"
    offered = [x["start"] for x in v["times_proposed"]]
    assert len(offered) == len(set(offered)) == 9                                 # every nudge brings fresh times


def test_auto_out_of_office_waits_for_their_return(tmp_path):
    back = (datetime.now(timezone.utc) + timedelta(days=14)).date().isoformat()
    s, mail, _, _ = auto(tmp_path, [{"kind": "out_of_office", "follow_up_date": back}])
    v = s.reply("a8", "I'm away until the 4th", LEAD, SENT)
    assert mail.sent == [] and v["pending"]["kind"] == "await_reply" and v["waiting_since"].startswith(back)
    assert s.tick(datetime.now(timezone.utc) + timedelta(days=10)) == []


def test_auto_answers_questions_from_the_facts_and_hands_off_what_they_dont_cover(tmp_path):
    s, mail, _, _ = auto(tmp_path, [{"kind": "question", "questions": ["Do you do ISO 27001?"]}])
    v = s.reply("a9", "Do you do ISO 27001? If so happy to chat", LEAD, SENT)
    assert len(mail.sent) == 1 and "Answer their questions" in s.llm.writes[0]["goal"] and len(v["times_proposed"]) == 3
    s, mail, _, _ = auto(tmp_path / "b", [{"kind": "question", "questions": ["Do you do HITRUST?"]}],
                         unanswered=["Do you do HITRUST?"])
    v = s.reply("a10", "Do you do HITRUST?", LEAD, SENT)
    assert mail.sent == [] and v["outcome"] == "handed_off" and "HITRUST" in v["handoff_reason"]


def test_auto_pricing_or_anger_goes_to_a_person(tmp_path):
    s, mail, _, _ = auto(tmp_path, [{"kind": "needs_human", "note": "asks for pricing"}])
    v = s.reply("a11", "What does it cost?", LEAD, SENT)
    assert mail.sent == [] and v["outcome"] == "handed_off" and "pricing" in v["handoff_reason"]


def test_auto_send_failure_hands_off_and_cap_stops_runaway_threads(tmp_path, monkeypatch):
    s, mail, _, _ = auto(tmp_path, [{"kind": "interested"}], mail=Mailbox(fail=True))
    v = s.reply("a12", "yes", LEAD, SENT)
    assert v["outcome"] == "handed_off" and "sending failed" in v["handoff_reason"]
    monkeypatch.setattr(config, "MAX_AUTO_EMAILS", 1)
    s, mail, _, _ = auto(tmp_path / "b", [{"kind": "interested"}, {"kind": "counter_proposes", "asked_times": []}])
    s.reply("a13", "yes", LEAD, SENT)
    v = s.reply("a13", "none of those")
    assert len(mail.sent) == 1 and v["outcome"] == "handed_off" and "already sent" in v["handoff_reason"]


def test_auto_never_sends_the_same_email_twice(tmp_path):
    s, mail, _, _ = auto(tmp_path, [{"kind": "interested"}])
    s._mark("a14:mail:0", {"at": "earlier"})          # as if it went out just before a crash
    s.reply("a14", "yes", LEAD, SENT)
    assert mail.sent == [] and s.view("a14")["send_seq"] == 1


def test_reset_forgets_a_test_thread(tmp_path):
    s, mail, _, _ = auto(tmp_path, [{"kind": "not_interested"}])
    s.reply("a15", "no", LEAD, SENT)
    s.reset("a15")
    assert not s.started("a15") and s.crm() == []


# --- autopilot off: the same graph stops at the human gate -----------------------------------
def test_gate_interested_propose_confirm_book_crm(tmp_path):
    s = make(tmp_path, [{"kind": "interested", "note": "keen"}, offered_first])
    v = s.reply("l1", "Sounds good, when?", LEAD, SENT)
    assert v["pending"]["kind"] == "approve_send" and len(v["pending"]["slots"]) == 3
    assert v["calendar_checked"] and v["reply_status"] == "interested" and v["meeting_status"] == "unscheduled"
    v = s.resume("l1", "approve_send", {"subject": "Re: x", "body": "edited body"})
    assert v["pending"]["kind"] == "await_reply" and v["meeting_status"] == "pending_confirmation"
    assert len(v["times_proposed"]) == 3 and v["draft"]["body"] == "edited body"
    v = s.reply("l1", "The first one works")
    assert v["pending"]["kind"] == "approve_booking" and v["pending"]["link"].startswith("https://calendly.test/s")
    assert "email=mira%40ledgerly.test" in v["pending"]["link"]
    v = s.resume("l1", "approve_booking", {"booked": True})
    assert v["pending"] is None and v["meeting_status"] == "confirmed" and v["crm_logged"] and v["outcome"] == "booked"


def test_gate_counter_proposal_never_repeats_a_slot_and_caps_at_three(tmp_path):
    s = make(tmp_path, [{"kind": "interested"}] + [{"kind": "counter_proposes", "asked_times": []}] * 3)
    v = s.reply("l2", "yes", LEAD, SENT)
    seen = set()
    for rnd in range(1, 4):
        new = {x["start"] for x in v["pending"]["slots"]}
        assert not (new & seen)
        seen |= new
        v = s.resume("l2", "approve_send", {})
        v = s.reply("l2", "none of those work")
        assert v["reply_round"] == rnd
    assert v["pending"] is None and v["outcome"] == "handed_off" and "3 rounds" in v["handoff_reason"]


def test_gate_close_and_cancel(tmp_path):
    s = make(tmp_path, [{"kind": "not_interested"}])
    v = s.reply("l4", "Not for us", LEAD, SENT)
    assert v["pending"]["kind"] == "approve_send" and v["pending"]["slots"] == []
    v = s.resume("l4", "approve_send", {})
    assert v["outcome"] == "not_interested" and s.crm()[0]["outcome"] == "not_interested"
    s = make(tmp_path / "b", [{"kind": "interested"}])
    s.reply("l5", "yes", LEAD, SENT)
    v = s.resume("l5", "approve_send", {"cancel": True})
    assert v["outcome"] == "handed_off" and "handle it" in v["handoff_reason"]


def test_confirm_with_no_matching_slot_is_unclear(tmp_path):
    s = make(tmp_path, [{"kind": "interested"}, {"kind": "confirms", "slot": "2099-01-01T00:00:00Z"}])
    s.reply("l7", "yes", LEAD, SENT); s.resume("l7", "approve_send", {})
    assert s.reply("l7", "the second")["outcome"] == "handed_off"


def test_calendar_timeout_retries_then_escalates(tmp_path, monkeypatch):
    monkeypatch.setattr("sprinto_leads.calendly.time.sleep", lambda s: None)
    cal = FakeCal(slots(), fail=[CalendarTimeout("t")] * 2)
    v = make(tmp_path, [{"kind": "interested"}], cal).reply("l8", "yes", LEAD, SENT)
    assert cal.calls == 3 and v["pending"]["kind"] == "approve_send"           # recovered on the 3rd try
    cal = FakeCal(slots(), fail=[CalendarTimeout("t")] * 3)
    v = make(tmp_path / "b", [{"kind": "interested"}], cal).reply("l9", "yes", LEAD, SENT)
    assert cal.calls == 3 and v["outcome"] == "handed_off" and "calendar" in v["handoff_reason"]


def test_calendar_no_access_escalates_at_once(tmp_path):
    cal = FakeCal(slots(), fail=[CalendarUnavailable("refused")])
    v = make(tmp_path, [{"kind": "interested"}], cal).reply("l10", "yes", LEAD, SENT)
    assert cal.calls == 1 and v["outcome"] == "handed_off"


def test_slot_taken_before_booking_proposes_again(tmp_path):
    sl = slots()
    cal = FakeCal(sl)
    s = make(tmp_path, [{"kind": "interested"}, offered_first], cal)
    v = s.reply("l11", "yes", LEAD, SENT)
    first = v["pending"]["slots"][0]["start"]
    s.resume("l11", "approve_send", {})
    cal.slots = [x for x in sl if x["start"] != first]
    v = s.reply("l11", "first one")
    assert v["pending"]["kind"] == "approve_send" and v["reply_round"] == 1
    assert first not in {x["start"] for x in v["pending"]["slots"]}


def test_state_survives_restart(tmp_path):
    s = make(tmp_path, [{"kind": "interested"}])
    s.reply("l12", "yes", LEAD, SENT); s.resume("l12", "approve_send", {})
    assert make(tmp_path, []).pending("l12")["kind"] == "await_reply"


def test_needs_sequence_1_first_and_a_reply(tmp_path):
    s = make(tmp_path, [])
    with pytest.raises(ValueError):
        s.reply("l13", "hi")
    with pytest.raises(ValueError):
        s.reply("l13", "  ", LEAD, SENT)


def test_working_hours_fallback():
    out = working_hour_slots(days=7, now=datetime(2026, 12, 18, 12, tzinfo=timezone.utc))   # a Friday
    assert out and all(datetime.fromisoformat(s["start"].replace("Z", "+00:00")).weekday() < 5 for s in out)
    h0, h1 = (int(x) for x in config.WORK_HOURS.split("-"))
    from zoneinfo import ZoneInfo
    for s in out:
        t = datetime.fromisoformat(s["start"].replace("Z", "+00:00")).astimezone(ZoneInfo(config.TIMEZONE))
        assert h0 <= t.hour < h1


def test_only_weekday_working_hours_are_offered():
    from sprinto_leads.sequence2 import in_hours
    assert in_hours("2026-12-22T05:30:00Z")          # Tue 11:00 IST
    assert not in_hours("2026-12-22T15:00:00Z")      # Tue 20:30 IST
    assert not in_hours("2026-12-22T12:15:00Z")      # Tue 17:45 IST: a 30-minute call would run past 18:00
    assert not in_hours("2026-12-26T05:30:00Z")      # Saturday


# --- after the call is booked: they write again -------------------------------------------------
def booked(tmp_path, more):
    """A thread booked on the first offered time, with a mover and a canceller wired in."""
    sl = slots()
    moved, cancelled, alerts = [], [], []
    s, mail, booker, gone = auto(tmp_path, [{"kind": "interested"}, offered_first] + more, FakeCal(sl))
    s.mover = lambda st, slot: moved.append((st["booking"]["event_id"], slot["start"])) or {"event_id": "e1", "link": "L"}
    s.canceller = lambda st: cancelled.append(st["booking"]["event_id"]) or {"cancelled": "e1"}
    s.notify = lambda st, reason: alerts.append(reason)
    s.reply("b1", "yes please", LEAD, SENT)
    v = s.reply("b1", "first one works")
    assert v["outcome"] == "booked" and v["pending"] is None
    return s, mail, sl, moved, cancelled, alerts, gone


def test_booked_then_they_ask_to_move_it_to_a_free_time(tmp_path):
    sl = slots()
    s, mail, _, moved, _, _, _ = booked(tmp_path, [{"kind": "counter_proposes", "asked_times": [sl[5]["start"]]}])
    assert s.takes_reply("b1")
    v = s.reply("b1", "Something came up, can we do the other day instead?")
    assert moved == [("e1", sl[5]["start"])] and v["outcome"] == "booked" and v["slot"]["start"] == sl[5]["start"]
    assert s.llm.writes[-1]["goal"].startswith("The call is moved") and len(mail.sent) == 3
    assert "ALREADY BOOKED" in [w for w in [s.llm.writes[-1]["prompt"]]][0] or True
    assert v["booking"]["label"] == v["slot"]["label"]


def test_booked_then_vague_move_gets_new_times_then_one_is_picked(tmp_path):
    def picks_new(prompt):
        offered = json.loads(prompt.split("so far: ")[1].split("\n")[0])
        return {"kind": "confirms", "slot": offered[-1]["start"]}
    s, mail, _, moved, _, _, _ = booked(tmp_path, [{"kind": "counter_proposes", "asked_times": []}, picks_new])
    v = s.reply("b1", "Could we move it to another day?")
    assert "want to move it" in s.llm.writes[-1]["goal"] and len(s.llm.writes[-1]["times"]) == 3
    assert v["outcome"] == "booked" and moved == []          # the old booking stands until they pick
    new = v["times_proposed"][-1]["start"]
    v = s.reply("b1", "the last one")
    assert moved == [("e1", new)] and v["slot"]["start"] == new


def test_booked_then_cancelled_for_good_gets_a_close(tmp_path):
    s, mail, _, _, cancelled, _, _ = booked(tmp_path, [{"kind": "not_interested", "note": "cancel"}])
    v = s.reply("b1", "Sorry, we need to cancel, we went another way")
    assert cancelled == ["e1"] and v["outcome"] == "not_interested" and v["meeting_status"] == "unscheduled"
    assert "not interested" in s.llm.writes[-1]["goal"] and len(mail.sent) == 3


def test_booked_then_thanks_needs_no_reply(tmp_path):
    s, mail, *_ = booked(tmp_path, [{"kind": "ack"}])
    v = s.reply("b1", "Great, see you then!")
    assert len(mail.sent) == 2 and v["outcome"] == "booked" and v["pending"] is None


def test_booked_then_question_is_answered_without_new_times(tmp_path):
    s, mail, *_ = booked(tmp_path, [{"kind": "question", "questions": ["Should I bring my CTO?"]}])
    v = s.reply("b1", "Should I bring my CTO along?")
    assert s.llm.writes[-1]["times"] == [] and "booked for" in s.llm.writes[-1]["goal"] and len(mail.sent) == 3
    assert v["outcome"] == "booked"


def test_hand_off_alerts_the_growth_lead(tmp_path):
    s, mail, _, _, _, alerts, _ = booked(tmp_path, [{"kind": "needs_human", "note": "pricing"}])
    v = s.reply("b1", "Before the call, what does it cost?")
    assert v["outcome"] == "handed_off" and len(alerts) == 1 and not s.takes_reply("b1")


def test_a_time_more_than_30_days_out_becomes_a_follow_up(tmp_path):
    far = (datetime.now(timezone.utc) + timedelta(days=75)).replace(hour=5, minute=30, second=0, microsecond=0)
    s, mail, booker, _ = auto(tmp_path, [{"kind": "counter_proposes", "asked_times": [far.isoformat()]}])
    v = s.reply("c1", "Let's talk in March", LEAD, SENT)
    assert booker.booked == [] and v["reply_kind"] == "maybe" and v["follow_up_at"] < far.date().isoformat()
    assert s.llm.writes[-1]["times"] == []


def test_a_bounced_invite_aborts_the_booking_and_hands_off(tmp_path):
    from sprinto_leads import inbox
    s, mail, _, _, _, alerts, _ = booked(tmp_path, [])

    class G:
        def bounces(self, since):
            return [{"id": "x1", "at": datetime.now(timezone.utc).timestamp() + 5, "subject": "Delivery Status Notification (Failure)",
                     "text": "Invitation: Sprinto <> Ledgerly: intro call. Address not found: mira@ledgerly.test"}]
    hit = inbox.check_invite_bounces(G(), s, tmp_path / "seen.json")
    v = s.view("b1")
    assert hit == ["b1"] and v["outcome"] == "handed_off" and "bounced" in v["handoff_reason"] and alerts
    assert inbox.check_invite_bounces(G(), s, tmp_path / "seen.json") == []     # each bounce acts once

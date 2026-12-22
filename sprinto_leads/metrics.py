"""The funnel and the Sequence 2 success metrics, worked out from what the app already stores:
the run (leads.json), the draft book, and the Sequence 2 threads and CRM rows. Nothing new is recorded."""
from datetime import datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from . import config

POSITIVE = ("interested", "confirms", "counter_proposes", "question")   # reply kinds that mean "yes, let's talk"
BOOK_WITHIN_DAYS = 5


def _t(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except (TypeError, ValueError):
        return None


def working_days(a: datetime, b: datetime) -> int:
    """Weekdays from a's date to b's date, in the Growth Lead's time zone."""
    tz = ZoneInfo(config.TIMEZONE)
    d, end, n = a.astimezone(tz).date(), b.astimezone(tz).date(), 0
    while d < end:
        d += timedelta(days=1)
        n += d.weekday() < 5
    return n


def _first(log: list, test) -> datetime | None:
    for e in log or []:
        if test(e.get("msg") or ""):
            return _t(e.get("at"))
    return None


def _positive(msg: str) -> bool:
    return any(msg.startswith(f"reply read as {k}:") for k in POSITIVE)


def thread_times(th: dict) -> dict:
    log = th.get("log") or []
    return {"interested": _first(log, _positive),
            "proposed": _first(log, lambda m: m.startswith("proposal sent by the Growth Lead")
                                   or (" reply sent by " in m and m.split(" ")[0] in ("propose", "counter", "answer", "retry"))),
            "booked": _first(log, lambda m: m.startswith("meeting booked"))}


def _rate(num: int, den: int) -> float | None:
    return round(100 * num / den, 1) if den else None


def compute(run: dict, drafts: dict, s2: dict, crm: list, now: datetime) -> dict:
    leads = run.get("leads") or []
    disc = run.get("discovery") or {}
    # only drafts for this run's reachable leads: an earlier run's, or a rescored lead's, would break the funnel.
    # A company emailed before it was ruled out still counts, or its reply and meeting would come from nowhere.
    reach = [l for l in leads if l.get("verdict") in ("qualify", "review")
             or (drafts.get(l.get("domain")) or {}).get("status") == "sent"]
    live = {l.get("domain") for l in reach}
    d = [x for k, x in drafts.items() if k in live]
    status = lambda *s: sum(1 for x in d if x.get("status") in s)
    sent = [x for x in d if x.get("status") == "sent"]
    reply = lambda *s: sum(1 for x in sent if x.get("reply_status") in s)
    threads = list(s2.values())
    times = [thread_times(th) for th in threads]
    booked = [r for r in crm if r.get("outcome") == "booked"]

    replied = reply("interested", "maybe", "not_interested", "question", "opt_out")
    funnel = [
        ("headlines", "Funding headlines read", disc.get("headlines")),
        ("rubric1", "Passed Rubric 1 (Series A–C, B2B)", disc.get("passed_rubric1")),
        ("researched", "Researched", len(leads)),
        ("fit", "Qualified, review or already emailed", len(reach)),
        ("email", "POC with an email", sum(1 for l in reach if l.get("contact") and (l.get("email") or {}).get("address"))),
        ("drafted", "Drafted", sum(1 for x in d if x.get("versions"))),
        ("approved", "Approved by you", status("approved", "edited", "sent")),
        ("sent", "Sent", len(sent)),
        ("replied", "Replied", replied),
        ("interested", "Interested", max(sum(1 for t in times if t["interested"]), reply("interested"))),
        ("proposed", "Times proposed", sum(1 for t in times if t["proposed"])),
        ("booked", "Meeting booked", len(booked)),
    ]

    # --- the spec's success metrics ---
    lags = [(t["proposed"] - t["interested"]).total_seconds() / 3600
            for t in times if t["interested"] and t["proposed"] and t["proposed"] >= t["interested"]]
    outcomes = [r for r in crm if r.get("outcome")]
    handed = sum(1 for r in outcomes if r["outcome"] == "handed_off")
    # booked within 5 working days, out of the interested threads old enough to have had the chance
    eligible = in_time = 0
    for t in times:
        if not t["interested"]:
            continue
        ok = t["booked"] and working_days(t["interested"], t["booked"]) <= BOOK_WITHIN_DAYS
        if ok or working_days(t["interested"], now) > BOOK_WITHIN_DAYS:
            eligible += 1
            in_time += bool(ok)
    starts = [r.get("meeting") for r in booked if r.get("meeting")]
    repeats = sum(len(p) - len({s.get("start") for s in p})
                  for p in (th.get("times_proposed") or [] for th in threads))
    clashes = (len(starts) - len(set(starts))) + repeats

    def m(key, name, kind, value, unit, target, ok, n, note=""):
        return {"key": key, "name": name, "kind": kind, "value": value, "unit": unit, "target": target,
                "status": "no_data" if value is None else ("met" if ok else "missed"), "n": n, "note": note}

    lag = round(median(lags), 2) if lags else None
    hand_rate, book_rate = _rate(handed, len(outcomes)), _rate(in_time, eligible)
    targets = [
        m("lag", "Interested → proposal sent", "leading", lag, "hours (median)", "under 1 hour",
          lag is not None and lag < 1, len(lags)),
        m("agreement", "Agent reads replies the way you would", "leading", None, "%", "90% or more", False, 0,
          "Not tracked yet: there is no way to correct the agent's reading of a reply."),
        m("handoff", "Handed back to you", "leading", hand_rate, "% of closed threads", "under 30%",
          hand_rate is not None and hand_rate < 30, len(outcomes)),
        m("booked5", f"Interested → booked within {BOOK_WITHIN_DAYS} working days", "lagging", book_rate, "%",
          "60% or more", book_rate is not None and book_rate >= 60, eligible,
          "" if eligible or not any(t["interested"] for t in times) else
          f"Counted once a thread is {BOOK_WITHIN_DAYS} working days old or booked."),
        m("clashes", "Double bookings and repeated slots", "lagging", clashes if threads else None, "count", "0",
          clashes == 0, len(threads)),
    ]

    s1 = {"approved_as_is": status("approved") + sum(1 for x in sent if x.get("approved_as") == "approved"),
          "edited": status("edited") + sum(1 for x in sent if x.get("approved_as") == "edited"),
          "rejected": status("rejected"), "pending": status("pending"),
          "reply_rate": _rate(replied, len(sent)),
          "positive_rate": _rate(reply("interested", "maybe"), len(sent))}
    return {"funnel": [{"key": k, "label": lbl, "n": n} for k, lbl, n in funnel],
            "targets": targets, "sequence1": s1,
            "outcomes": {o: sum(1 for r in outcomes if r["outcome"] == o) for o in ("booked", "not_interested", "opted_out", "no_response", "handed_off")},
            "open_threads": sum(1 for th in threads if not th.get("outcome"))}

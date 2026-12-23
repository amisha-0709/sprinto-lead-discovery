"""Everything on the dashboard that updates by itself, in one small payload it can ask for every two seconds. Nothing here is stored:
it is read from the drafts, the reply agent's threads, the last live search and the cost ledger."""
import json
import re
from datetime import datetime
from pathlib import Path
from statistics import median

from .review import contacted
from . import config, inbox
from .feedback import LOCK, series
from .second import GROUP, REVIEW_AT, SCALE
from .research import certification_doubt

FITS = ("qualify", "review")
SHORT = {"enterprise_pressure": "sells to large companies", "compliance_intent": "hiring for security or compliance",
         "growth": "growing now", "regulated": "sells to regulated buyers", "cloud": "runs on cloud"}
SOURCE = {"careers": "Jobs page", "trust": "Security page", "pricing": "Pricing page", "customers": "Customers page"}


def reasons(lead: dict) -> str:
    x = lead.get("short_circuit") or ""
    if x.startswith("already certified"):
        return "already has " + " and ".join(x.split(": ", 1)[1].split(", ")[:2])
    if x.startswith("not B2B"):
        return "doesn't sell software to businesses"
    if x:
        return x
    earned = [SHORT[s["key"]] for s in (lead.get("score") or {}).get("signals", []) if s.get("points") and s["key"] in SHORT]
    if lead.get("verdict") == "drop":
        return "too few signs of need"
    return ", ".join(earned[:2]) or "worth a look by hand"


def about(lead: dict) -> str:
    """Stage, size and certificate status in a few words."""
    rnd = str((lead.get("news") or {}).get("round") or "")
    n = ((lead.get("fields") or {}).get("headcount") or {}).get("value")
    gap = any(s.get("key") == "cert_gap" and s.get("points") for s in (lead.get("score") or {}).get("signals", []))
    out = [rnd[:1].upper() + rnd[1:-1] + rnd[-1:].upper() if rnd.startswith("series ") else "",
           f"{n:,} people" if isinstance(n, int) and n > 0 else "", "no SOC 2 found" if gap and not unsure(lead) else ""]
    return ", ".join(x for x in out if x)


def sources(lead: dict) -> list[dict]:
    """Where the reasons can be checked: the funding story, then the pages that gave the evidence."""
    out = []
    if (lead.get("news") or {}).get("url"):
        out.append({"label": "Funding news", "url": lead["news"]["url"]})
    for p in lead.get("pages") or []:
        if p.get("ok") and p.get("type") in SOURCE and all(o["label"] != SOURCE[p["type"]] for o in out):
            url = p["url"] if "boards-api" not in p["url"] else f"https://{lead['domain']}/careers"
            out.append({"label": SOURCE[p["type"]], "url": url})
    out.append({"label": "Website", "url": f"https://{lead.get('domain')}"})
    return [o for o in out if str(o["url"]).startswith(("https://", "http://"))][:3]


# --- the agent's log in plain words. None = a step nobody needs to see. ---------------------------------------
SENT_AS = {"propose": "Answered and offered times", "counter": "Offered new times", "retry": "That time was gone, so offered new ones",
           "answer": "Answered their question and offered times", "answer_only": "Answered their question", "later": "Said it will check back later",
           "checkin": "Checked back in", "nudge": "Sent a short follow-up", "followup": "Sent a follow-up with something new", "last": "Sent a last note", "confirm": "Confirmed the call",
           "moved": "Confirmed the new time", "reschedule": "Offered other times", "answer_booked": "Answered their question",
           "close": "Thanked them and closed politely"}
KIND = {"interested": "Interested", "confirms": "Picked a time", "counter_proposes": "Wants another time",
        "question": "Has a question", "maybe": "Maybe later", "not_interested": "Not interested",
        "opt_out": "Asked to stop", "out_of_office": "Away", "needs_human": "Needs a person", "ack": "Just a thank you",
        "unclear": "Unclear"}
FINAL = ("sent", "silent", "you")


def _day(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).strftime("%-d %b")
    except ValueError:
        return iso


# reasons that carry a program's error text: the page says it plainly, the full dashboard keeps the detail
PLAINLY = {"could not write the reply": "the answer could not be written", "sending failed": "the email could not be sent",
           "booking failed": "the call could not be booked", "could not cancel": "the call could not be cancelled",
           "could not re-check": "the calendar did not answer", "calendar:": "the calendar did not answer",
           "CRM write failed": "the CRM did not answer", "could not read the reply": "The reply could not be read",
           "the calendar invite bounced": "the calendar invite bounced"}


def plainly(why: str) -> str:
    return next((v for k, v in PLAINLY.items() if why.startswith(k)), why)


def plain(msg: str) -> tuple[str, str] | None:
    """(what happened, its kind): kind is sent, silent, you (needs the person), book, read or step."""
    m = re.match(r"(\w+) reply sent by (the agent|the Growth Lead)", msg)
    if m:
        return SENT_AS.get(m[1], "Replied"), "sent"
    m = re.match(r"reply read as (\w+)", msg)
    if m:
        return f"Read their reply as “{KIND.get(m[1], m[1])}”", "read"
    if msg.startswith(("Sequence 2 started", "their reply arrived", "they wrote again")):
        return "Got their reply", "step"
    if msg.startswith(("wrote a", "slot still free", "CRM updated", "the time they asked for")):
        return None
    m = re.match(r"check_calendar .*: (\d+) free slots", msg)
    if m:
        return f"Checked the calendar: {m[1]} free times", "step"
    if msg.startswith("no reply in"):
        return f"No reply for {config.SILENCE_DAYS} working days", "step"
    if msg.startswith("still no reply"):
        return "Still no reply, so it stopped writing", "silent"
    if msg.startswith("asked not to be emailed"):
        return "Chose not to reply. They are on the do-not-contact list", "silent"
    m = re.match(r"they asked for later: follow up on (\S+)", msg)
    if m:
        return f"Set a follow-up for {_day(m[1])}", "step"
    m = re.match(r"meeting booked[^:]*: (.*)", msg)
    if m:
        return f"Booked {m[1]} and sent the invite", "book"
    m = re.match(r"meeting moved[^:]*: (.*)", msg)
    if m:
        return f"Moved the call to {m[1]}", "book"
    m = re.match(r"handed to the Growth Lead: (.*)", msg)
    if m:
        return "Passed to you: " + plainly(m[1].removeprefix("reply needs a person: ")), "you"
    if msg.startswith("calendar event cancelled"):
        return "Cancelled the call", "step"
    if "clashed" in msg or "slot was taken" in msg:
        return "That time was just taken, looking for others", "step"
    return msg[:1].upper() + msg[1:], "step"


def timeline(th: dict) -> list[dict]:
    """One thread's log, plain. A reply that got no answer on purpose says so."""
    out, log = [], th.get("log") or []
    for i, e in enumerate(log):
        p = plain(e.get("msg") or "")
        if (e.get("msg") or "").startswith(("handed to the Growth Lead: sending failed", "send failed")) \
                and any((x.get("msg") or "").startswith("Gmail is free again") for x in log[i + 1:]):
            continue                                     # the answer did go out, a little later
        if p and p[1] == "you" and th.get("retrying") and i >= len(log) - 2:
            p = "Gmail is busy, so the agent will send this in a minute", "step"
        if p:
            out.append({"at": e["at"], "msg": p[0], "kind": p[1]})
        if re.match(r"reply read as (ack|out_of_office)", e.get("msg") or ""):
            later = [x["msg"] for x in log[i + 1:]]
            nxt = next((k for k, m in enumerate(later) if m.startswith(("their reply", "they wrote again"))), len(later))
            if not any(" reply sent by " in m for m in later[:nxt]):
                out.append({"at": e["at"], "msg": "Chose not to reply: no answer needed", "kind": "silent"})
    return out


def reading(th: dict, busy: bool) -> dict | None:
    """How the agent read their latest reply, and what it did about it."""
    kind = th.get("reply_kind")
    lines = timeline(th)
    last = max((i for i, x in enumerate(lines) if x["kind"] == "read"), default=None)
    got = max((i for i, x in enumerate(lines) if x["msg"] == "Got their reply"), default=-1)
    if last is None or last < got:
        return None                                      # their newest reply has not been read yet
    done = [x["msg"] for x in lines[last + 1:] if x["kind"] in FINAL + ("book",)]
    note = plainly(th.get("reply_note") or "")
    if kind == "slot_taken":
        kind = "confirms"
    return {"kind": kind, "label": KIND.get(kind, kind), "group": GROUP.get(kind), "quote": th.get("reply_quote") or "", "why": note,
            "did": ". ".join(dict.fromkeys(done)) if done else ("" if busy else "Waiting"), "at": lines[last]["at"]}


def _secs(a: str, b: str) -> float:
    return (datetime.fromisoformat(b.replace("Z", "+00:00")) - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds()


def reply_seconds(d: dict, th: dict) -> list[tuple[str, float]]:
    """From the moment each reply reached Gmail to the agent's answer in the same thread."""
    got = sorted(m["at"] for m in d.get("inbox") or [] if m.get("fed") and not m.get("bounce"))
    sent = [e["at"] for e in th.get("log") or [] if "reply sent by the agent" in e["msg"]]
    out = []
    for i, at in enumerate(got):
        end = got[i + 1] if i + 1 < len(got) else "9"
        hit = next((s for s in sent if at <= s < end), None)
        if hit:
            out.append((hit, _secs(at, hit)))
    return out


def unsure(lead: dict) -> bool:
    return bool(certification_doubt(lead.get("fields") or {}, lead.get("pages") or [], lead.get("rejected") or []))


def ready(leads: list, drafts: dict, blocked) -> list[dict]:
    """Companies that can be emailed now: a fit, a draft, an email address Hunter verified, not contacted yet."""
    return [l for l in leads if l.get("verdict") in FITS and (l.get("email") or {}).get("verified") is True
            and (drafts.get(l["domain"]) or {}).get("status") in ("pending", "approved", "edited")
            and (drafts.get(l["domain"]) or {}).get("versions") and not blocked(l["email"]["address"], l["domain"])
            and not contacted(l["domain"], l["email"]["address"], leads, drafts)]


class Picks:
    """The companies the Growth Lead chose to show first on the dashboard."""
    def __init__(self, path: Path):
        self.path = Path(path)

    def get(self) -> list[str]:
        try:
            return [str(x) for x in json.loads(self.path.read_text())]
        except (OSError, ValueError):
            return []

    def set(self, ids: list, allowed: set):
        ids = [i for i in dict.fromkeys(ids) if i in allowed][:6]
        if not ids:
            raise ValueError("choose at least one company")
        self.path.write_text(json.dumps(ids))
        return ids


def history(run: dict, drafts: dict, records: list, lessons: list) -> list[dict]:
    """What happened before the first email, from what is already saved: the news read, the research, the drafts,
    the Growth Lead's edits and the lessons taken from them. Drafts are counted per day, or they would fill the log."""
    out, d, at, leads = [], run.get("discovery") or {}, run.get("generated_at"), run.get("leads") or []
    if d.get("headlines"):
        out.append({"at": at, "kind": "search", "msg": f"Read {d['headlines']:,} funding headlines"})
    if leads:
        fit = sum(1 for l in leads if l.get("verdict") in FITS)
        out.append({"at": at, "kind": "search", "msg": f"Researched {len(leads)} companies and shortlisted {fit}"})
    days: dict = {}
    for lid, x in drafts.items():
        for i, v in enumerate(x.get("versions") or []):
            if v.get("created") and (i == 0 or v.get("lessons_version")):
                days.setdefault((v["created"][:10], i > 0), {})[lid] = v["created"]        # one company counts once a day
    for (_, again), ats in days.items():
        n = f"{len(ats)} draft email{'' if len(ats) == 1 else 's'}"
        out.append({"at": max(ats.values(), key=_epoch), "kind": "step", "msg": f"Rewrote {n} using your lessons" if again else f"Wrote {n}"})
    sent = {x.get("review_id") for x in drafts.values() if x.get("status") == "sent"}      # these say so in their own line
    for r in records:
        if r["action"] == "reject":
            msg = "You rejected the draft"
        elif r["id"] in sent or (drafts.get(r.get("lead_id")) or {}).get("status") == "pending":     # started over: waits again
            continue
        else:
            pct = round(r.get("disagreement") or 0)
            msg = f"You edited the draft ({pct}% changed)" if pct else "You approved the draft"
        out.append({"at": r["at"], "who": r["company"], "kind": "step", "msg": msg})
    out += [{"at": l.get("created"), "kind": "learn", "msg": f"Learned from your edits: {l['rule']}"} for l in lessons if l.get("rule")]
    return [{"who": "", **e} for e in out if e["at"]]


def snapshot(run: dict, reviewer, view, blocked, search: dict, costs: dict, picks: list[str],
             second=lambda lid, th: [], auto: bool = False) -> dict:
    leads = {l["domain"]: l for l in run.get("leads") or [] if l.get("domain")}
    with LOCK:                                           # other threads write drafts while this reads them
        drafts = json.loads(json.dumps(reviewer.book.data))
        records = json.loads(json.dumps(reviewer.store.data["records"]))
        lessons = json.loads(json.dumps(reviewer.store.data.get("lessons") or []))
    score = {r["id"]: r for r in records}
    can = ready(list(leads.values()), drafts, blocked)
    chosen = [leads[i] for i in picks if any(l["domain"] == i for l in can)]
    if not chosen:                                       # nothing chosen, or all of them emailed: the three best without open questions
        chosen = sorted((l for l in can if not unsure(l)), key=lambda l: -((l.get("score") or {}).get("total") or 0))[:3]

    def card(lid: str, d: dict) -> dict:
        l = leads.get(lid) or {"domain": lid, "company": lid}
        c, e = l.get("contact") or {}, l.get("email") or {}
        v = (d.get("versions") or [{}])[-1]
        text = d.get("final") if d.get("status") in ("approved", "edited") and d.get("final") else v
        return {"id": lid, "company": l.get("company"), "verdict": l.get("verdict"), "score": (l.get("score") or {}).get("total"),
                "why": reasons(l), "about": about(l), "sources": sources(l), "contact": {"name": c.get("name"), "title": c.get("title")},
                "email": e.get("address"), "verified": e.get("verified") is True, "to": d.get("to") or e.get("address"),
                "draft": {"v": v.get("v"), "subject": text.get("subject") or "", "body": text.get("body") or "",
                          "learned": bool(v.get("lessons_version"))}}

    cards = [{**card(l["domain"], drafts[l["domain"]]), "status": "ready"} for l in chosen]
    log, meetings, times, replies, talks, reads = [], [], [], 0, [], []
    for lid, d in drafts.items():
        if d.get("status") != "sent":
            continue
        th, sent = view(lid) or {}, d.get("sent") or {}
        name = (leads.get(lid) or {}).get("company") or lid
        box = d.get("inbox") or []
        got = [m for m in box if not m.get("bounce")]
        replies += len(got)
        times += reply_seconds(d, th)
        busy = lid in inbox.ANSWERING
        said = th.get("history") or [{"who": "us", "at": sent.get("at"), "text": (d.get("final") or {}).get("body") or ""}]
        theirs = [h["text"] for h in said if h["who"] == "them"]
        said = said + [{"who": "them", "at": m["at"], "text": m["text"]} for m in got
                       if not m.get("fed") and m["text"][:8000] not in theirs]
        rd = reading(th, busy or bool(th.get("retrying")))
        twice = second(lid, th)
        reads += [{**x, "company": name} for x in twice]
        if rd and rd["group"] and twice and twice[-1]["at"] == max((h["at"] for h in said if h["who"] == "them"), default=""):
            rd["second"], rd["score"] = twice[-1]["second"], twice[-1]["value"]
        booked = th.get("meeting_status") == "confirmed" and th.get("booking")
        if d.get("bounced"):
            status = "bounced"
        elif busy or th.get("retrying") or any(not m.get("fed") and m["text"] for m in got) and not th.get("outcome"):
            status = "answering"
        else:
            status = {"handed_off": "you", "opted_out": "stopped", "not_interested": "closed", "no_response": "quiet"}.get(
                th.get("outcome")) or ("booked" if booked else "answered" if got else "waiting")
        rec = score.get(d.get("review_id")) or {}
        edit = round(rec.get("disagreement") or 0)
        log.append({"at": sent.get("at") or "", "who": name, "kind": "sent",
                    "msg": "Emailed after your approval" + (f", with your {edit}% edit" if edit else "")})
        log += [{**x, "who": name} for x in timeline(th)]
        if d.get("bounced"):
            log.append({"at": next((m["at"] for m in box if m.get("bounce")), sent.get("at")), "who": name, "kind": "you",
                        "msg": "The email bounced: that address does not exist"})
        if booked:
            b = th["booking"]
            meetings.append({"company": name, "contact": th.get("contact_name"), "start": b.get("start") or (th.get("slot") or {}).get("start"),
                             "label": b.get("label") or (th.get("slot") or {}).get("label"), "link": b.get("link"),
                             "invited": bool(b.get("event_id"))})
        talks.append({**card(lid, d), "status": status, "to": sent.get("to"), "said": said[-14:], "emails": len(said), "reading": rd,
                      "next": inbox.next_move(d, th, auto) if status in ("waiting", "answered") else None,
                      "last": max([h.get("at") or "" for h in said] + [sent.get("at") or ""]), "draft": None})
    talks.sort(key=lambda c: c["last"], reverse=True)
    log += history(run, drafts, records, lessons)
    log += [{"at": e["at"], "who": "", "msg": e["msg"], "kind": "search"} for e in search.get("log") or []]
    order = {id(e): i for i, e in enumerate(log)}
    log.sort(key=lambda e: (_epoch(e["at"]), order[id(e)]), reverse=True)
    pts = [{"company": p["company"], "value": round(p["disagreement"])} for p in series([r for r in records if (r.get("at") or "") >= reviewer.since]) if p["action"] != "reject"]
    times.sort()
    found = search.get("companies") or []
    return {"counters": {"shortlisted": len(found), "target": search.get("target", 10),
                         "fit": sum(1 for c in found if c["verdict"] in FITS), "sent": len(talks), "replies": replies,
                         "meetings": len(meetings), "reply_seconds": round(median(t for _, t in times[-10:])) if times else None,
                         "search_cost": search.get("cost_usd"), "reply_cost": costs.get("per_reply"), "total_cost": costs.get("total"),
                         "cost_jobs": {k: {"calls": j["calls"], "usd": j["usd"]} for k, j in (costs.get("jobs") or {}).items()}},
            "search": {k: search.get(k) for k in ("running", "step", "error", "seconds", "companies", "started_at", "saved", "note")},
            "ready": cards, "talks": talks, "log": log[:80], "meetings": sorted(meetings, key=lambda m: m["start"] or ""),
            "disagreement": pts[-12:], "labels": list(SCALE), "review_at": REVIEW_AT,
            "readings": sorted(reads, key=lambda r: _epoch(r["at"]))[-12:],
            "choices": [{"id": l["domain"], "company": l["company"], "score": (l.get("score") or {}).get("total"),
                         "unsure": unsure(l), "why": reasons(l), "on": l in chosen} for l in can]}


def _epoch(at: str) -> float:
    try:
        return datetime.fromisoformat((at or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0

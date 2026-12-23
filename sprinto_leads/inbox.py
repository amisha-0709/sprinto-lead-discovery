"""The reply watcher: reads the Gmail thread of every email sent from the dashboard and hands each new
reply from the prospect to the scheduling agent (Sequence 2), so nobody has to paste it in.

The agent still only drafts: anything it wants to send waits for the Growth Lead's click."""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import config
from .feedback import LOCK
from .review import REPLY_STATUS

ANSWERING: set = set()          # leads whose reply the agent is working on right now
_guard = threading.Lock()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def last_message_id(d: dict) -> str | None:
    """What a reply in this thread should point at: their latest message, else ours."""
    for m in reversed(d.get("inbox") or []):
        if m.get("message_id"):
            return m["message_id"]
    return (d.get("sent") or {}).get("message_id")


def active(reviewer, hours: float) -> set:
    """Threads with mail in the last few hours: the ones worth looking at every couple of seconds."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return {lid for lid, d in list(reviewer.book.data.items()) if d.get("status") == "sent" and max(
        [(d.get("sent") or {}).get("at") or ""] + [m.get("at") or "" for m in d.get("inbox") or []]) >= since}


def unread(reviewer) -> set:
    return {lid for lid, d in list(reviewer.book.data.items())
            if any(not m.get("fed") and not m.get("bounce") and m.get("text") for m in d.get("inbox") or [])}


def check(gmail, reviewer, scheduler, log=print, only=None, pool=None) -> dict:
    """One pass over the threads sent through Gmail (or just `only`). With a pool, answers are written in the
    background, several prospects at once, so a slow answer never delays seeing the next reply."""
    me = (gmail.email or "").lower()
    found = fed = 0
    threads = [(lid, (d.get("sent") or {}).get("thread_id")) for lid, d in list(reviewer.book.data.items())
               if d.get("status") == "sent" and (d.get("sent") or {}).get("thread_id")
               and (only is None or lid in only)]
    failed = []

    def read_one(t):
        try:
            return gmail.thread(t[1])
        except Exception as e:             # one deleted or broken thread must not silence the others
            failed.append(e)
            log(f"could not read the thread with {t[0]}: {type(e).__name__}: {str(e)[:150]}")

    if pool and len(threads) > 1:
        with ThreadPoolExecutor(8) as ex:
            read = list(ex.map(read_one, threads))
    else:
        read = [read_one(t) for t in threads]
    if threads and len(failed) == len(threads):
        raise failed[0]                    # nothing could be read: Gmail itself is the problem
    for (lid, tid), msgs in zip(threads, read):
        if msgs is None:
            continue
        with LOCK:
            d = reviewer.book.data[lid]
            if (d.get("sent") or {}).get("thread_id") != tid:
                continue                   # reset while Gmail was answering
            seen = set(d.get("gmail_seen") or [])
            before = len(seen)
            for m in msgs:
                if m["id"] in seen:
                    continue
                seen.add(m["id"])
                if m["from"] == me:
                    continue           # our own email, or a proposal sent from the dashboard
                d.setdefault("inbox", []).append({
                    "id": m["id"], "at": _iso(m["at"]), "from": m["from"], "from_name": m["from_name"],
                    "text": m["text"], "message_id": m["message_id"], "bounce": m["bounce"], "fed": False})
                found += 1
                if m["bounce"]:
                    d["bounced"] = True
            if len(seen) != before:
                d["gmail_seen"] = sorted(seen)
                reviewer.book.save()
            waiting = any(not m["fed"] and not m["bounce"] and m["text"] for m in d.get("inbox") or [])
        if not waiting:
            continue
        if pool:
            pool.submit(feed_logged, lid, reviewer, scheduler, log)
        else:
            fed += feed(lid, reviewer, scheduler, log)
    return {"threads": len(threads), "new_replies": found, "fed": fed,
            **({"unreadable": {lid for (lid, _), m in zip(threads, read) if m is None}} if failed else {})}


def first_due(d: dict):
    """When a first email that nobody has answered is followed up. None = never: it bounced, they wrote back, or it was
    sent before follow-ups were switched on (LEADS_FOLLOW_UP_FROM)."""
    from .sequence2 import _tz, due_at
    sent = d.get("sent") or {}
    if d.get("status") != "sent" or not sent.get("thread_id") or not sent.get("at") or d.get("inbox") or d.get("bounced"):
        return None
    at = datetime.fromisoformat(sent["at"].replace("Z", "+00:00"))
    return due_at(at) if at.astimezone(_tz()).date().isoformat() >= config.FOLLOW_UP_FROM else None


def settle(gmail, reviewer, log=print, only=None) -> list[str]:
    """First emails that were leaving when the server stopped: look in the Sent folder and write down what happened."""
    out = []
    for lid, d in list(reviewer.book.data.items()):
        g = d.get("going")
        if not g or (only and lid != only) or (not only and lid in reviewer._sending):
            continue
        if d.get("status") in ("approved", "edited"):
            subject = (d.get("final") or {}).get("subject") or ""
            found = gmail.find_sent(g["to"], subject, datetime.fromisoformat(g["at"]).timestamp())
            if found:
                reviewer.mark_sent(lid, g["to"], gmail={**found, "subject": subject})
                log(f"the first email to {lid} had gone out before a restart: marked as sent")
                out.append(lid)
                continue
        reviewer.not_gone(lid)
    return out


def follow_up(reviewer, scheduler, blocked, now=None, skip=(), log=print) -> list[str]:
    """First emails with no answer at all: the scheduler only knows a thread once there is a reply, so these start here."""
    from .sequence2 import office_open
    now, out = now or datetime.now(timezone.utc), []
    if not office_open(now):
        return out
    for lid, d in list(reviewer.book.data.items()):
        due = first_due(d)
        if not due or now < due or lid in skip or scheduler.started(lid):
            continue
        lead, sent, final = reviewer.lead(lid), d["sent"], d.get("final") or {}
        if not lead or blocked(sent.get("to"), lid):
            continue
        try:
            if scheduler.follow_up_first(lid, lead, {"to": sent.get("to"), "at": sent["at"], "subject": final.get("subject"),
                                                     "body": final.get("body")}):
                out.append(lid)
        except Exception as e:             # one broken thread must not stop the others
            log(f"following up {lid} failed: {type(e).__name__}: {str(e)[:200]}")
    return out


def next_move(d: dict, th: dict, auto: bool) -> str | None:
    """When the agent writes next if they stay silent (ISO), for the dashboard. None = it will not."""
    from .sequence2 import due_at
    p = th.get("pending") or {}
    if p.get("kind") == "await_reply":
        if p.get("follow_up_at"):
            return p["follow_up_at"]
        if p.get("nudges", 0) >= config.MAX_NUDGES or not p.get("since"):
            return None
        return due_at(datetime.fromisoformat(p["since"])).isoformat()
    due = first_due(d) if auto and not th.get("lead_id") else None
    return due.isoformat() if due else None


def feed_logged(lid: str, reviewer, scheduler, log=print):
    try:
        feed(lid, reviewer, scheduler, log)
    except Exception as e:                 # stays unread, so the next pass tries again
        log(f"answering {lid} failed: {type(e).__name__}: {str(e)[:200]}")


def feed(lid: str, reviewer, scheduler, log=print) -> int:
    """Hand unread replies to the agent, oldest first, while it is ready to listen. One worker per lead:
    two passes can overlap, and the same reply must never be answered twice."""
    with _guard:
        if lid in ANSWERING:
            return 0
        ANSWERING.add(lid)
    try:
        return _feed(lid, reviewer, scheduler, log)
    finally:
        with _guard:
            ANSWERING.discard(lid)


def _feed(lid: str, reviewer, scheduler, log) -> int:
    n = 0
    if scheduler.started(lid):
        scheduler.recover(lid)
    while True:
        with LOCK:
            d = reviewer.book.data[lid]
            item = next((m for m in d.get("inbox") or [] if not m["fed"] and not m["bounce"] and m["text"]), None)
            sent = {"to": (d.get("sent") or {}).get("to"), "subject": (d.get("final") or {}).get("subject"),
                    "body": (d.get("final") or {}).get("body"), "at": (d.get("sent") or {}).get("at")}
        if not item or getattr(scheduler.llm, "blocked", ""):
            return n                   # nothing new, or the AI account is out: the reply stays unread until it is back
        if item.get("taken") and scheduler.started(lid) and scheduler.heard(lid, item["text"]):
            with LOCK:                     # read just before a crash and answered since: not a new reply
                item["fed"] = True
                reviewer.book.save()
            continue
        if not scheduler.takes_reply(lid):
            return n                   # the agent is waiting on the Growth Lead, or a person owns the thread
        with LOCK:
            item["taken"] = True
            reviewer.book.save()
        try:
            v = scheduler.reply(lid, item["text"], reviewer.lead(lid), sent)
        except ValueError as e:
            log(f"reply for {lid} not handed over: {e}")
            return n
        with LOCK:
            item["fed"] = True
            reviewer.book.save()
        if v.get("reply_status") in REPLY_STATUS and v["reply_status"] != "no_reply":
            reviewer.set_reply(lid, v["reply_status"])
        n += 1


def booked_at(view: dict) -> float | None:
    for e in reversed(view.get("log") or []):
        if e.get("msg", "").startswith(("meeting booked on the calendar", "meeting moved on the calendar")):
            return datetime.fromisoformat(e["at"]).timestamp()
    return None


def check_invite_bounces(gmail, scheduler, seen_path, log=print) -> list[str]:
    """A bounced calendar invite arrives as a delivery failure in its own thread. Match it to a booked
    call (the guest's address, and the company's name when several calls share one address) and abort."""
    import json
    booked = {lid: v for lid, v in scheduler.state().items()
              if v.get("outcome") == "booked" and (v.get("booking") or {}).get("event_id") and not v.get("pending")}
    if not booked:
        return []
    try:
        seen = set(json.loads(seen_path.read_text()))
    except (OSError, ValueError):
        seen = set()
    since = min(t for t in (booked_at(v) for v in booked.values()) if t) if any(booked_at(v) for v in booked.values()) else None
    if since is None:
        return []
    hit = []
    for b in gmail.bounces(since - 60):
        if b["id"] in seen:
            continue
        seen.add(b["id"])
        text = (b["subject"] + "\n" + b["text"]).lower()
        for lid, v in booked.items():
            email = (v.get("contact_email") or "").lower()
            shared = sum(1 for x in booked.values() if (x.get("contact_email") or "").lower() == email) > 1
            company = (v.get("company") or "").lower()
            t0 = booked_at(v) or 0
            if email and email in text and b["at"] >= t0 - 60 and (not shared or (company and company in text)):
                scheduler.invite_bounced(lid, f"delivery to {email} failed")
                log(f"invite for {lid} bounced: booking aborted")
                hit.append(lid)
                break
    seen_path.write_text(json.dumps(sorted(seen)))
    return hit

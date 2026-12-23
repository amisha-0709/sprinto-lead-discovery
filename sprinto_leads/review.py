"""The human gate. Every draft waits here for the Growth Lead: approve as-is, edit and approve, or
reject. This server sends nothing: Send opens the reviewer's own mail app, and they mark it sent.
After each review the worker learns from it and redrafts every lead not reviewed yet, so the next
draft opened already carries the lesson."""
import json
import queue
import re
import threading
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .costs import job
from .drafts import write_draft
from .feedback import LOCK, Store, disagreement, sectors_of, segment_of, series
from .safety import check_email
from .suppress import Suppression
from .fresh import started_at

EMAIL_RE = re.compile(r"[^@\s<>,;\"]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}")

REVIEWABLE = ("qualify", "review")
REPLY_STATUS = ("no_reply", "interested", "maybe", "not_interested")   # Sequence 1's one state field


class DraftBook:
    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def save(self):
        with LOCK:   # see Store.save: concurrent saves would race on the temp file
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1))
            tmp.replace(self.path)

    def latest(self, lead_id: str) -> dict | None:
        d = self.data.get(lead_id)
        return d["versions"][-1] if d and d["versions"] else None

    def add_version(self, lead_id: str, v: dict):
        d = self.data.setdefault(lead_id, {"versions": [], "status": "pending"})
        v["v"] = len(d["versions"]) + 1
        d["versions"].append(v)
        self.save()


def draftable(lead: dict) -> bool:
    """A fit, with a person to write to. No address found = no draft: she looks it up first."""
    return (lead.get("verdict") in REVIEWABLE and bool(lead.get("contact"))
            and ("address" not in (lead.get("email") or {}) or bool(lead["email"]["address"])))


def address_of(lead: dict | None) -> str:
    return (((lead or {}).get("email") or {}).get("address") or "").strip().lower()


def contacted(lid: str, to: str, leads: list[dict], drafts: dict) -> str:
    """The company under which this same person was already emailed, or "". An inbox typed in place of the contacts'
    own addresses (a demo inbox) belongs to no company here, so it may be used for several."""
    to, by = (to or "").strip().lower(), {l.get("domain"): l for l in leads}
    for other, d in list(drafts.items()):
        gone = [d["sent"]] if other != lid and d.get("status") == "sent" and d.get("sent") else []
        for s in gone + list(d.get("before") or []):       # "before": sent, then cleared from the dashboard (fresh.py)
            if to and (s.get("to") or "").lower() == to and to in (address_of(by.get(lid)), address_of(by.get(other))):
                return f"{(by.get(other) or {}).get('company') or other} on {(s.get('at') or '')[:10]}"
    return ""


def draft_pending(leads: list[dict], book: DraftBook, store: Store, llm, log=print, only: str | None = None,
                  blocked=lambda email, lid: False) -> int:
    """(Re)draft every unreviewed lead whose draft predates the newest lessons."""
    made = 0
    for lead in leads:
        lid = lead.get("domain")
        if not lid or not draftable(lead) or (only and lid != only):
            continue
        d = book.data.get(lid)
        if d and d["status"] != "pending":
            continue
        if blocked(address_of(lead), lid) or contacted(lid, address_of(lead), leads, book.data):
            continue   # asked not to be emailed, or already written to under another company name: no draft at all
        last = book.latest(lid)
        to = (lead.get("contact") or {}).get("name")
        if last and last["lessons_version"] >= store.version and last.get("contact") == to and not only:
            continue   # up to date: same lessons, same addressee (a new POC needs a new draft)
        try:
            v = write_draft(lead, llm, store.lessons_for(lead), store.examples_for(lead), store.version)
        except Exception as e:  # model down: keep the old draft, say why
            book.data.setdefault(lid, {"versions": [], "status": "pending"})["error"] = str(e)[:200]
            book.save()
            log(f"draft failed for {lead['company']}: {e}")
            continue
        book.data.setdefault(lid, {"versions": [], "status": "pending"}).pop("error", None)
        v["contact"] = to
        book.add_version(lid, v)
        made += 1
        log(f"drafted {lead['company']} (lessons v{store.version}, personalization {v['personalization']})")
    return made


class Reviewer:
    """Owns the stores and a single background worker, so learning and redrafting never race."""

    def __init__(self, data_dir: Path, leads: list[dict], llm, read_only: bool = False):
        self.leads, self.llm, self.read_only = leads, llm, read_only
        self.book = DraftBook(data_dir / "drafts.json")
        self.store = Store(data_dir / "feedback.json")
        self.blocked = Suppression(data_dir).has
        self.since = started_at(data_dir)
        self._sending: set = set()
        self.first = lambda: []       # leads to redraft before the others (the ones on the dashboard)
        self.jobs: queue.Queue = queue.Queue()
        self.status = {"busy": False, "last_error": None, "last_event": None}
        if not read_only:
            threading.Thread(target=self._work, daemon=True).start()

    def lead(self, lid: str) -> dict | None:
        return next((l for l in self.leads if l.get("domain") == lid), None)

    def counted(self) -> list[dict]:
        """The reviews the score charts show: those since the outreach was started over. Older ones still teach the agent."""
        return [r for r in self.store.data["records"] if (r.get("at") or "") >= self.since]

    def review(self, lid: str, action: str, subject: str = "", body: str = "", reason: str = "",
               to: str = "", base: int | None = None) -> dict:
        """`base` is the draft version the reviewer had on screen: a newer one may have arrived while they edited."""
        if self.read_only:
            raise PermissionError("demo data is read-only")
        if action not in ("approve", "edit", "reject"):
            raise ValueError("action must be approve, edit or reject")
        to = to.strip()
        if to and not EMAIL_RE.fullmatch(to):
            raise ValueError(f"not an email address: {to}")
        if action == "edit":
            check_email(subject, body)
        lead, before = self.lead(lid), self.book.latest(lid)
        if not lead or not before:
            raise KeyError("no draft for this lead")
        before = next((v for v in self.book.data[lid]["versions"] if base and v["v"] == base), before)
        with LOCK:
            d = self.book.data[lid]
            if d["status"] == "sent":
                raise ValueError("already sent: it can't be edited any more")
            if d.get("review_id"):   # a second look replaces the first review, so it is counted once
                self.store.data["records"] = [r for r in self.store.data["records"] if r["id"] != d["review_id"]]
            after = {"subject": subject, "body": body} if action == "edit" else None
            if action == "edit" and (subject.strip(), body.strip()) == (before["subject"].strip(), before["body"].strip()):
                action, after = "approve", None   # saved without changes = approved as-is
            score = disagreement(action, before, after)
            from .drafts import facts_for, personalization
            rec = self.store.add_record({
                "lead_id": lid, "company": lead["company"], "action": action, "reason": reason,
                "rung": (lead.get("contact") or {}).get("rung"), "round": (lead.get("news") or {}).get("round"),
                "segment": segment_of(lead), "sectors": sorted(sectors_of(lead)),
                "draft_version": before["v"], "lessons_version": before["lessons_version"],
                "lessons_applied": before.get("lessons_applied", []),
                "before": {"subject": before["subject"], "body": before["body"]},
                "after": after or ({"subject": before["subject"], "body": before["body"]} if action == "approve" else None),
                "disagreement": score,
                "personalization_before": before["personalization"],
                "personalization_after": personalization(f"{subject} {body}", facts_for(lead))["score"] if after else
                (before["personalization"] if action == "approve" else None),
            })
            d.update(status={"approve": "approved", "edit": "edited", "reject": "rejected"}[action],
                     review_id=rec["id"],
                     final=dict(after or {"subject": before["subject"], "body": before["body"]}) if action != "reject" else None)
            found = ((lead.get("email") or {}).get("address") or "").lower()
            if to and to.lower() != found:
                d["to"] = to          # the reviewer's own address for this lead; the found one stays on the lead
            else:
                d.pop("to", None)
            self.book.save()
        self.jobs.put(("learn", rec["id"]))
        return rec

    def mark_sent(self, lid: str, to: str, gmail: dict | None = None) -> dict:
        """Record that it was sent: from the reviewer's own mail app, or by their click on Send from Gmail
        (`gmail` then holds the thread to watch for replies)."""
        if self.read_only:
            raise PermissionError("demo data is read-only")
        to = config.DEMO_RECIPIENT or (to or "").strip()   # Demo Day: one hard-coded inbox, whatever the page sends
        if not EMAIL_RE.fullmatch(to):
            raise ValueError("a valid To address is needed")
        with LOCK:
            d = self.book.data.get(lid)
            if not d or d["status"] not in ("approved", "edited"):
                raise ValueError("approve the draft before sending it")
            found = (((self.lead(lid) or {}).get("email") or {}).get("address") or "").lower()
            if to.lower() != found:
                d["to"] = to
            sent = {"at": datetime.now(timezone.utc).isoformat(), "to": to}
            if gmail:
                sent.update(via="gmail", thread_id=gmail["thread_id"], message_id=gmail.get("message_id"),
                            gmail_id=gmail["id"], subject=gmail.get("subject"))
            d.pop("going", None)
            d.update(status="sent", approved_as=d["status"], reply_status="no_reply", sent=sent)
            self.book.save()
            return d

    def may_email(self, lid: str, to: str = ""):
        """Raises if this company must not get a first email, whatever the draft says."""
        if self.read_only:
            raise PermissionError("demo data is read-only")
        if lid.lower().removeprefix("www.") in config.EXISTING_CUSTOMERS:
            raise PermissionError(f"{lid} is an existing Sprinto customer: no cold outreach")
        lead = self.lead(lid) or {}
        if lead.get("verdict") == "disqualified":
            raise PermissionError(f"{lead.get('company') or lid} is ruled out ({lead.get('short_circuit')}): no cold outreach")
        before = contacted(lid, to, self.leads, self.book.data)
        if before:
            raise PermissionError(f"this person was already emailed as part of {before}: no second first email")

    def ready_to_send(self, lid: str, to: str) -> dict:
        """The approved email, checked before anything goes out. Raises if it can't be sent."""
        to = config.DEMO_RECIPIENT or (to or "").strip()
        self.may_email(lid, to)
        if not EMAIL_RE.fullmatch(to):
            raise ValueError("a valid To address is needed")
        with LOCK:
            d = self.book.data.get(lid)
            if not d or d["status"] not in ("approved", "edited"):
                raise ValueError("approve the draft before sending it")
            if not (d.get("final") or {}).get("body"):
                raise ValueError("the approved email is empty")
            check_email(d["final"]["subject"], d["final"]["body"])
            return {"to": to, "subject": d["final"]["subject"], "body": d["final"]["body"]}

    @contextmanager
    def sending(self, lid: str):
        """Hold this lead while its email goes out: a double click, or two people, must not send it twice."""
        with LOCK:
            if lid in self._sending:
                raise ValueError("this email is already being sent")
            self._sending.add(lid)
        try:
            yield
        finally:
            with LOCK:
                self._sending.discard(lid)

    def going(self, lid: str, to: str):
        """Written down before the email leaves, so a crash in that second can be settled later (server.settle)."""
        with LOCK:
            self.book.data[lid]["going"] = {"at": datetime.now(timezone.utc).isoformat(), "to": to}
            self.book.save()

    def not_gone(self, lid: str):
        with LOCK:
            if self.book.data[lid].pop("going", None):
                self.book.save()

    def unsend(self, lid: str):
        """Put a sent test email back to approved, so it can go to the real contact later."""
        with LOCK:
            d = self.book.data.get(lid)
            if not d or d["status"] != "sent":
                raise ValueError("only a sent email can be reset")
            d["status"] = d.pop("approved_as", "approved")
            for k in ("sent", "reply_status", "inbox", "gmail_seen", "bounced", "to"):
                d.pop(k, None)
            self.book.save()

    def set_reply(self, lid: str, reply_status: str) -> dict:
        if self.read_only:
            raise PermissionError("demo data is read-only")
        if reply_status not in REPLY_STATUS:
            raise ValueError("reply_status must be " + ", ".join(REPLY_STATUS))
        with LOCK:
            d = self.book.data.get(lid)
            if not d or d["status"] != "sent":
                raise ValueError("only a sent email has a reply")
            d["reply_status"] = reply_status
            self.book.save()
            return d

    def redraft(self, lid: str):
        if self.read_only:
            raise PermissionError("demo data is read-only")
        lead = self.lead(lid) or {}
        if self.blocked(address_of(lead), lid):
            raise PermissionError(f"{lead.get('company') or lid} asked not to be emailed: no new draft")
        self.jobs.put(("redraft", lid))

    def _work(self):
        while True:
            kind, arg = self.jobs.get()
            self.status["busy"] = True
            token = job("draft")
            token.__enter__()
            try:
                if kind == "learn":
                    rec = next((r for r in self.store.data["records"] if r["id"] == arg), None)
                    if rec is None:   # replaced by a second review before the worker got to it
                        continue
                    try:
                        added = self.store.learn(rec, self.llm)
                        self.status["last_event"] = f"learned {len(added)} new lesson(s) from {rec['company']}"
                    except Exception as e:
                        self.status["last_error"] = f"could not learn from {rec['company']}: {e}"
                    first = set(self.first())
                    draft_pending(sorted(self.leads, key=lambda l: l.get("domain") not in first), self.book, self.store, self.llm,
                                  blocked=self.blocked)
                elif kind == "redraft":
                    draft_pending(self.leads, self.book, self.store, self.llm, only=arg, blocked=self.blocked)
            except Exception as e:
                self.status["last_error"] = str(e)
                traceback.print_exc()
            finally:
                token.__exit__(None, None, None)
                self.status["busy"] = not self.jobs.empty()

    def state(self) -> dict:
        return {"drafts": self.book.data, "feedback": {"version": self.store.version,
                                                       "records": self.store.data["records"],
                                                       "lessons": self.store.data["lessons"], "store": self.store.where},
                "series": series(self.counted()), "worker": self.status, "read_only": self.read_only}

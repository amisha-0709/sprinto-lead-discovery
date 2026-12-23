"""Dashboard server: static files plus a small JSON API for the review queue."""
import base64
import functools
import gzip
import hashlib
import hmac
import http.server
import json
import os
import posixpath
import secrets
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import config, evals, inbox, suite
from .costs import Ledger, job
from .live import Picks, ready, snapshot, unsure
from .livesearch import LiveSearch
from .hubspot import HubSpot, status_of
from .gmail import Gmail, GmailAuth, GmailError, SlotClash
from .knowledge import Knowledge
from .suppress import Suppression
from .llm import LLM
from .metrics import compute
from .pipeline import ORDER
from .research import recheck
from .contacts import without_guess
from .safety import check_email
from .fresh import start_over
from .review import REPLY_STATUS, Reviewer, draft_pending
from .second import SecondReader

ROOT = Path(__file__).resolve().parent.parent


def by_rank(l: dict) -> tuple:
    return ORDER.get(l["verdict"], 9), -((l.get("score") or {}).get("total") or 0)


def load(data_dir: Path):
    live = data_dir / "leads.json"
    if live.exists():
        run = json.loads(live.read_text())
        # a run saved before a rule changed is shown under today's rules; the file itself is never rewritten
        run["leads"] = sorted((without_guess(recheck(l)) for l in run["leads"]), key=by_rank)
        return run, data_dir, False
    demo = ROOT / "examples"
    return json.loads((demo / "demo_leads.json").read_text()), demo, True


def check_auth(header: str | None, user: str, password: str) -> bool:
    """HTTP Basic auth, compared in constant time."""
    if not header or not header.startswith("Basic "):
        return False
    try:
        got_user, _, got_pw = base64.b64decode(header[6:], validate=True).partition(b":")
    except ValueError:
        return False
    # compare bytes: compare_digest raises on non-ASCII str, which would turn a bad login into a 500
    return hmac.compare_digest(got_user, user.encode()) & hmac.compare_digest(got_pw, password.encode())


def serve(port: int, data_dir: Path, llm=None, host: str | None = None):
    host = host or os.environ.get("LEADS_HOST", "127.0.0.1")
    user = os.environ.get("LEADS_DASHBOARD_USER", "growth")
    password = os.environ.get("LEADS_DASHBOARD_PASSWORD", "")
    # who the drafts go out from: set on the host, never in this public repo
    sender = {"name": os.environ.get("LEADS_FROM_NAME", "").strip(),
              "email": os.environ.get("LEADS_FROM_EMAIL", "").strip()}
    if host not in ("127.0.0.1", "localhost", "::1") and not password and not config.PUBLIC:
        # the dashboard shows real people's names and emails: never expose it without a login
        raise SystemExit(f"refusing to listen on {host} without LEADS_DASHBOARD_PASSWORD set")
    start_over(data_dir, config.RESET_OUTREACH)      # before anything opens the files
    ledger = Ledger(data_dir / "costs.json")
    llm = llm or LLM(ledger=ledger)
    live, lock = data_dir / "leads.json", threading.Lock()
    cur = {}
    sched, sched_lock = {}, threading.RLock()

    autopilot_path = data_dir / "autopilot.json"
    suppressed = Suppression(data_dir)
    knowledge = Knowledge(data_dir)

    def opt_out(email: str, lid: str):
        """Block the company; and the address too, unless it is a stand-in inbox typed in place of the contact's."""
        found = (((current()[1].lead(lid) or {}).get("email") or {}).get("address") or "").lower()
        suppressed.add(email, lid, shared=(email or "").lower() != found and not (email or "").lower().endswith("@" + lid.lower()))

    def autopilot() -> bool:
        try:
            return bool(json.loads(autopilot_path.read_text())["on"])
        except (OSError, ValueError, KeyError):
            return config.AUTOPILOT

    def mailer(lid: str, to: str, subject: str, body: str) -> dict:
        """The agent's only way to send: a reply in the lead's own Gmail thread, to the address that thread is with."""
        if suppressed.has(to, lid):
            raise PermissionError(f"{lid} asked not to be emailed")
        _, rv = current()
        d = rv.book.data.get(lid) or {}
        tid = (d.get("sent") or {}).get("thread_id")
        if not tid or (d.get("sent") or {}).get("to", "").lower() != to.lower():
            raise PermissionError("the agent only replies inside a thread the Growth Lead started, to that address")
        return gmail.send(to, subject, body, thread_id=tid, in_reply_to=inbox.last_message_id(d))

    def booker(st: dict, slot: dict) -> dict:
        from .sequence2 import SlotTaken
        try:
            return gmail.book(slot["start"], config.MEETING_MINUTES, st["contact_email"],
                              f"Sprinto <> {st.get('company')}: intro call",
                              "30-minute intro call about SOC 2 / ISO 27001 / GDPR readiness with Sprinto's Growth Lead.",
                              buffer_minutes=config.BUFFER_MINUTES)
        except SlotClash as e:
            raise SlotTaken(str(e)) from None

    def mover(st: dict, slot: dict) -> dict:
        from .sequence2 import SlotTaken
        try:
            return gmail.move(st["booking"]["event_id"], slot["start"], config.MEETING_MINUTES,
                              buffer_minutes=config.BUFFER_MINUTES)
        except SlotClash as e:
            raise SlotTaken(str(e)) from None

    def canceller(st: dict) -> dict:
        return gmail.cancel(st["booking"]["event_id"])

    def went_out(lid: str, body: str, since: str) -> bool:
        d = current()[1].book.data.get(lid) or {}
        return gmail.went_out(d["sent"]["thread_id"], body, datetime.fromisoformat(since).timestamp())

    alerts_path = data_dir / "alerts.json"

    def alert(key: str, subject: str, body: str):
        """An email to the Growth Lead (Session 3: email only for internal alerts), sent once per key."""
        to = config.ALERT_EMAIL or gmail.email
        if not gmail.connected or not to:
            return
        try:
            sent = json.loads(alerts_path.read_text())
        except (OSError, ValueError):
            sent = {}
        if key in sent:
            return
        base = config.PUBLIC_URL or os.environ.get("RENDER_EXTERNAL_URL", "")
        gmail.send(to, subject, body + f"\n\nOpen the dashboard: {base}/dashboard/")
        sent[key] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        alerts_path.write_text(json.dumps(sent, indent=1))

    def notify(st: dict, reason: str):
        """Hand-off: a thread needs her. Or someone asked to be left alone, which she should know about too."""
        if st.get("outcome") == "opted_out":
            return alert(f"{st.get('lead_id')}:opted_out", f"Asked to stop: {st.get('company')}",
                         f"{st.get('contact_name') or 'A prospect'} at {st.get('company')} asked not to be emailed.\n\n"
                         f"Their reply:\n{(st.get('last_reply') or '')[:1500]}\n\nThey are blocked for good and got no answer. "
                         "Nothing to do, unless you want to apologise yourself.")
        alert(f"{st.get('lead_id')}:{len(st.get('history') or [])}", f"Needs you: {st.get('company')}",
              f"{st.get('contact_name') or 'A prospect'} at {st.get('company')} needs you.\n\nWhy: {reason}\n\n"
              f"Their latest reply:\n{(st.get('last_reply') or '')[:1500]}\n\nThe agent has not replied.")

    def scheduler():
        """Sequence 2, created on first use so a server without the LangGraph extras still serves the review queue."""
        with sched_lock:
            return _scheduler()

    def _scheduler():
        if "s" not in sched:
            from .sequence2 import Scheduler
            _, rv = current()
            sched["s"] = Scheduler(
                data_dir, llm, mailer=mailer if gmail.connected else None,
                booker=booker, autopilot=lambda: autopilot() and gmail.connected,
                knowledge=knowledge.text, lessons=lambda: current()[1].store.top_lessons(),
                suppress=opt_out, notify=notify, went_out=went_out)
        s = sched["s"]
        s.mailer = mailer if gmail.connected else None
        s.booker = booker if gmail.connected and gmail.can_book else None
        s.mover = mover if gmail.connected and gmail.can_book else None
        s.canceller = canceller if gmail.connected and gmail.can_book else None
        return s

    cal_check = {}

    def calendly_status() -> dict:
        """Does the token actually work? Asked of Calendly at most every 10 minutes, never per poll."""
        from .calendly import Calendly
        c = Calendly()
        if not c.configured:
            return {"ok": False, "detail": "no token set"}
        if time.monotonic() - cal_check.get("at", -1e9) > 600:
            try:
                et = c.event_type()
                cal_check["status"] = {"ok": True, "detail": et.get("name") or "event type found"}
            except Exception as e:
                cal_check["status"] = {"ok": False, "detail": str(e)[:160]}
            cal_check["at"] = time.monotonic()
        return cal_check["status"]

    def s2_config():
        from . import config
        from .calendly import Calendly
        return {"calendly": Calendly().configured, "calendly_status": calendly_status(), "timezone": config.TIMEZONE,
                "max_nudges": config.MAX_NUDGES, "buffer_minutes": config.BUFFER_MINUTES,
                "work_hours": config.WORK_HOURS, "meeting_minutes": config.MEETING_MINUTES,
                "silence_days": config.SILENCE_DAYS, "max_rounds": config.MAX_ROUNDS}

    def current():
        """(run, reviewer), reloaded when a new pipeline run rewrites leads.json, so a run started on
        the host (first boot, or `python -m sprinto_leads run` in a shell) shows up without a restart."""
        mtime = live.stat().st_mtime if live.exists() else None
        with lock:
            if not cur or cur["mtime"] != mtime:
                run, store_dir, demo = load(data_dir)
                cur.update(mtime=mtime, run=run, demo=demo,
                           reviewer=Reviewer(store_dir, run["leads"], llm, read_only=demo))
                cur["reviewer"].first = picks.get
            return cur["run"], cur["reviewer"]

    def add_lead(lead: dict) -> bool:
        """A company the search found: draft its first email, then put it on the list and at the top of the Live page.
        The running reviewer and its threads stay as they are. True when there is a draft to review."""
        _, rv = current()
        lid = lead["domain"]
        if rv.read_only or rv.lead(lid):
            return False
        lead = without_guess(recheck(lead))
        with job("draft"):
            draft_pending([lead], rv.book, rv.store, llm, only=lid, blocked=rv.blocked)
        with lock:
            if rv is not cur["reviewer"] or rv.lead(lid):        # a new run came in meanwhile
                return False
            saved = json.loads(live.read_text())
            saved["leads"].append(lead)
            tmp = live.with_suffix(".tmp")
            tmp.write_text(json.dumps(saved, indent=1, default=str))
            tmp.replace(live)
            cur["mtime"] = live.stat().st_mtime
            leads = cur["run"]["leads"]                          # the same list the reviewer holds: changed in place
            leads[:] = sorted(leads + [lead], key=by_rank)
            if ready([lead], rv.book.data, suppressed.has) and not unsure(lead):
                can = ready(leads, rv.book.data, suppressed.has)
                still = [l["domain"] for l in can]
                shown = [i for i in picks.get() if i in still] or [l["domain"] for l in can if not unsure(l)][:3]
                picks.set([lid] + shown, set(still))           # it joins what the page shows now
        return bool(rv.book.latest(lid))

    picks, search = Picks(data_dir / "live_picks.json"), LiveSearch(data_dir, llm, ledger, save=lambda lead: add_lead(lead))
    run, reviewer = current()
    demo = cur["demo"]
    gmail = Gmail(data_dir)
    oauth_states: dict[str, float] = {}
    check_lock, look_lock = threading.Lock(), threading.Lock()

    mailbox = {"at": None, "full": -1e9}      # how far the mailbox was read, and when every thread was last read

    def look(rv, every: float, hot=None):
        """Read the threads with new mail; all of them only every so often (as a safety net), or when Gmail cannot tell."""
        if time.time() < gmail.quiet_until:
            return {"threads": 0, "new_replies": 0, "fed": 0}
        full = time.monotonic() - mailbox["full"] > every
        new, at = gmail.changed(mailbox["at"])
        if full or (new is None and hot is None):
            only = None
        elif new is None:
            only = hot
        else:
            only = {lid for lid, d in list(rv.book.data.items()) if (d.get("sent") or {}).get("thread_id") in new} | inbox.unread(rv)
        res = inbox.check(gmail, rv, scheduler(), only=only, pool=answers) if only is None or only else \
            {"threads": 0, "new_replies": 0, "fed": 0}
        mailbox["at"] = at                       # only now: a failed read is asked for again
        if only is None:
            mailbox["full"] = time.monotonic()
        return res

    def check_inbox(every: float = 0) -> dict:
        """One pass of the reply watcher. Never two at once: the poller and a click can overlap."""
        _, rv = current()
        if rv.read_only or not gmail.connected or time.time() < gmail.quiet_until:
            return {"threads": 0, "new_replies": 0, "fed": 0}
        with check_lock:
            try:
                inbox.settle(gmail, rv)
                with look_lock:
                    res = look(rv, every)
                skip = inbox.unread(rv) | res.pop("unreadable", set())       # silence only counts where we could look
                res["timed"] = []
                if not getattr(llm, "blocked", ""):                   # nothing can be written now: silence can wait
                    for lid in scheduler().thread_ids():
                        if lid not in skip and lid not in inbox.ANSWERING:
                            scheduler().recover(lid)
                            if time.time() > gmail.quiet_until:
                                scheduler().send_again(lid)
                    res["timed"] = scheduler().tick(skip=skip) + inbox.follow_up(rv, scheduler(), suppressed.has, skip=skip)
                    double_check(rv)
                try:
                    res["invite_bounces"] = inbox.check_invite_bounces(gmail, scheduler(), data_dir / "bounces_seen.json")
                except GmailError:
                    res["invite_bounces"] = []
                gmail.last_error = None
                return res
            except GmailError as e:
                gmail.last_error = str(e)
                raise
            finally:
                gmail.last_check = datetime.now(timezone.utc).isoformat(timespec="seconds")
                hub_wake.set()

    second, checks = SecondReader(data_dir / "second_reads.json", llm), ThreadPoolExecutor(1, thread_name_prefix="second")
    checking: set = set()

    def double_check(rv, only=None):
        """A second model reads each answered reply, in the background: it must never hold up an answer."""
        s = scheduler()

        def one(lid):
            try:
                second.check(lid, s.view(lid))
            except Exception as e:
                print(f"second reading for {lid} failed: {type(e).__name__}: {str(e)[:120]}", flush=True)
            finally:
                checking.discard(lid)

        for lid, d in list(rv.book.data.items()):
            if d.get("status") == "sent" and any(m.get("fed") for m in d.get("inbox") or []) and lid not in checking \
                    and lid not in inbox.ANSWERING and (only is None or lid in only) and s.started(lid):
                checking.add(lid)
                checks.submit(one, lid)

    answers = ThreadPoolExecutor(config.REPLY_WORKERS, thread_name_prefix="reply")

    def watch_forever():
        """The fast lane: conversations active in the last hours are looked at every couple of seconds."""
        while True:
            time.sleep(config.GMAIL_FAST_SECONDS)
            try:
                _, rv = current()
                hot = inbox.active(rv, config.GMAIL_FAST_HOURS) if gmail.connected else set()
                if hot:
                    with look_lock:
                        res = look(rv, 1e9, hot)
                    double_check(rv, hot)
                    gmail.last_check, gmail.last_error = datetime.now(timezone.utc).isoformat(timespec="seconds"), None
                    if res["new_replies"]:
                        hub_wake.set()
            except Exception as e:
                gmail.last_error = config.redact(str(e))[:200]
                time.sleep(3)

    live_cache, live_lock = {}, threading.Lock()

    def live_state() -> dict:
        """The dashboard's live data, worked out at most once a second however many people have it open."""
        with live_lock:
            if time.monotonic() - live_cache.get("at", -9) > 1:
                run, rv = current()
                s = None if rv.read_only else scheduler()
                data = snapshot(run, rv, lambda lid: s.view(lid) if s else {}, suppressed.has, search.state(),
                                ledger.summary(), picks.get(), second=second.scores, auto=autopilot() and gmail.connected)
                data.update(read_only=rv.read_only, autopilot=autopilot(), demo_recipient=config.DEMO_RECIPIENT,
                            learning=rv.status["busy"], gmail={"connected": gmail.connected, "error": gmail.last_error},
                            sender=sender, ai=getattr(llm, "blocked", ""))
                data["rev"] = hashlib.md5(json.dumps(data, default=str).encode()).hexdigest()[:12]
                live_cache.update(at=time.monotonic(), data=data)
            return live_cache["data"]

    suite_path = data_dir / "evals_suite.json"
    evals_path, eval_run = data_dir / "evals.json", {"on": False, "starts": []}

    def run_evals(only: str, cases=()):
        """The eval cases against this server's own model. The page is public, so a few runs a day at most."""
        with live_lock:
            eval_run["starts"] = [t for t in eval_run["starts"] if time.time() - t < 86400]
            if eval_run["on"]:
                raise ValueError("the evals are already running")
            if len(eval_run["starts"]) >= 8:
                raise ValueError("the evals have run 8 times today")
            eval_run.update(on=True, starts=eval_run["starts"] + [time.time()])

        def go():
            try:
                eval_run["error"] = ""
                if hasattr(llm, "awake") and not llm.awake():
                    raise RuntimeError(llm.blocked)
                before = ledger.usd("evals")
                if only == "suite":
                    suite.run(llm, suite_path, names=[c for c in cases if c in suite.CASES])
                    eval_run["suite_usd"] = round(ledger.usd("evals") - before, 5)
                    if getattr(llm, "blocked", ""):
                        raise RuntimeError(llm.blocked)
                    return
                old = json.loads(evals_path.read_text()) if evals_path.exists() else None
                rep = evals.run(llm, only, old)
                if getattr(llm, "blocked", ""):          # the account ran out half way: keep the last real result
                    raise RuntimeError(llm.blocked)
                rep["cost_usd"] = round(ledger.usd("evals") - before, 5)
                evals_path.write_text(json.dumps(rep, indent=1))
            except Exception as e:
                eval_run["error"] = config.redact(str(e))[:200]
                print(f"evals stopped: {type(e).__name__}: {config.redact(str(e))[:200]}", flush=True)
            finally:
                eval_run["on"] = False
        threading.Thread(target=go, daemon=True).start()

    def poll_forever():
        while True:
            time.sleep(config.GMAIL_POLL_SECONDS)
            try:
                knowledge.text()                 # refresh Sprinto's facts here, never while a prospect is waiting
            except Exception as e:
                print(f"knowledge refresh failed: {type(e).__name__}: {str(e)[:150]}", flush=True)
            try:
                check_inbox(every=60)
            except Exception as e:   # logged on the dashboard; the next pass tries again
                gmail.last_error = gmail.last_error or str(e)

    hub, hub_wake, hub_lock = HubSpot(data_dir), threading.Event(), threading.Lock()

    def hub_sync(only: str | None = None) -> dict:
        """Mirror every sent lead into HubSpot (update_crm). Writes only what changed; safe to repeat."""
        _, rv = current()
        if rv.read_only or not hub.configured:
            return {}
        out = {}
        with hub_lock:
            s = scheduler()
            for lid, d in list(rv.book.data.items()):
                to = (d.get("sent") or {}).get("to")
                if d.get("status") != "sent" or not to or (only and lid != only):
                    continue
                view = s.view(lid) if s.started(lid) else None
                out[lid] = rec = hub.sync(lid, rv.lead(lid) or {}, d, view, test=config.is_test_address(to))
                if rec.get("error"):              # retry table: update_crm failed -> escalate, a person logs it
                    try:
                        alert(f"crm:{lid}:{rec['error'][:60]}", f"Not logged in HubSpot: {(rv.lead(lid) or {}).get('company') or lid}",
                              f"HubSpot refused the update for {lid}: {rec['error']}\n\nIt retries on every change; "
                              f"press Retry HubSpot in the lead's drawer, or log it in HubSpot by hand.")
                    except Exception:
                        pass
        return out

    def hub_forever():
        while True:
            hub_wake.wait(60)          # woken after each reply check and each dashboard action
            hub_wake.clear()
            try:
                hub_sync()
            except Exception as e:
                hub.last_error = config.redact(str(e))[:300]

    def ai_forever():
        """Know about an account problem before a prospect does: ask once at the start, then every minute while blocked."""
        while True:
            if hasattr(llm, "awake"):
                llm.awake()
            if getattr(llm, "blocked", ""):
                try:
                    alert(f"ai:{llm.blocked}:{datetime.now(timezone.utc).date()}", "The agent has stopped: " + llm.blocked,
                          f"No email is read or written until this is solved: {llm.blocked}.\n\nReplies wait and are answered "
                          f"afterwards. The daily limit is ${config.MAX_USD_PER_DAY:g} (LEADS_MAX_USD_PER_DAY on the host).")
                except Exception as e:
                    print(f"alert not sent: {type(e).__name__}", flush=True)
            time.sleep(60)
            while not getattr(llm, "blocked", ""):
                time.sleep(15)

    if not demo:
        threading.Thread(target=ai_forever, daemon=True).start()
        threading.Thread(target=poll_forever, daemon=True).start()
        threading.Thread(target=watch_forever, daemon=True).start()
        if hub.configured:
            threading.Thread(target=hub_forever, daemon=True).start()
            hub_wake.set()

    def redirect_uri(headers) -> str:
        base = config.PUBLIC_URL or f"{headers.get('X-Forwarded-Proto') or 'http'}://{headers.get('Host')}"
        return base + "/oauth/google/callback"

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _authorized(self) -> bool:
            if config.PUBLIC or not password or check_auth(self.headers.get("Authorization"), user, password):
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Sprinto leads", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def _json(self, code: int, obj):
            body = json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if len(body) > 2000 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body = gzip.compress(body, 5)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):   # the stock handler would serve files without the checks in do_GET
            if not self._authorized():
                return
            self.send_error(405)

        def do_GET(self):
            if self.path == "/healthz":   # the host's health check sends no login; it reveals nothing
                return self._json(200, {"ok": True})
            if not self._authorized():
                return
            if self.path.split("?")[0] == "/api/live":
                data = live_state()
                if self.path.endswith("rev=" + data["rev"]):   # nothing new: an open tab costs almost nothing
                    self.send_response(204)
                    return self.end_headers()
                return self._json(200, data)
            if self.path == "/api/evals/suite":           # the longer list: results only, not on the Evals page
                got = json.loads(suite_path.read_text()) if suite_path.exists() else {}
                return self._json(200, {"running": eval_run["on"], "error": eval_run.get("error") or "", "results": got,
                                        "left": [c for c in suite.CASES if c not in got], "cost_usd": eval_run.get("suite_usd")})
            if self.path == "/api/evals":
                rep = json.loads(evals_path.read_text()) if evals_path.exists() else {}
                done = {r["id"] for r in rep.get("results") or [] if r["pass"]}
                return self._json(200, {**rep, "running": eval_run["on"], "error": eval_run.get("error") or "",
                                        "todo": sum(c["id"] not in done for c in json.loads(evals.CASES.read_text()))})
            if self.path.startswith("/api/state"):
                run, reviewer = current()
                s2 = {} if reviewer.read_only else scheduler().state()
                if hub.configured:                # crm_logged means the CRM itself has it, not just our own file
                    for lid, t in s2.items():
                        r = hub.record(lid)
                        t["crm_logged_local"] = bool(t.get("crm_logged"))
                        t["crm_logged"] = (bool(r.get("synced_at")) and not r.get("error")
                                           and r.get("status") == (status_of(t) or "email_sent"))
                crm = [] if reviewer.read_only else scheduler().crm()
                rs = reviewer.state()
                return self._json(200, {"run": run, "sender": sender, **rs, "s2": s2, "s2_config": s2_config(),
                                        "gmail": gmail.status(), "autopilot": autopilot(), "test_emails": config.TEST_EMAILS, "demo_recipient": config.DEMO_RECIPIENT, "public": config.PUBLIC,
                                        "suppressed": len(suppressed.all()),
                                        "gmail_poll": config.GMAIL_POLL_SECONDS, "hubspot": hub.status(), "hubspot_leads": {k: {x: r.get(x) for x in ("status", "deal_url", "error", "synced_at")}
                                                                                   for k, r in hub.db["leads"].items()},
                                        "crm": crm, "metrics": compute(run, rs["drafts"], s2, crm, datetime.now(timezone.utc))})
            if self.path.startswith("/oauth/google/"):
                return self._oauth()
            if self.path.split("?")[0] in ("/", "", "/dashboard/live.html"):    # the old Live page's links still work
                return self._redirect("/dashboard/")
            clean = posixpath.normpath(urllib.parse.unquote(self.path.split("?", 1)[0].split("#", 1)[0]))
            if not (clean.startswith("/dashboard/") or clean.startswith("/docs/") or clean == "/dashboard"):
                return self.send_error(404)   # never serve data/ or the code over HTTP
            return super().do_GET()

        def _redirect(self, to: str):
            self.send_response(302)
            self.send_header("Location", to)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _oauth(self):
            """Connect Gmail: send the Growth Lead to Google's consent screen, then take the code back."""
            url = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(url.query))
            if not gmail.configured:
                return self._json(409, {"error": "add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in the host settings first"})
            if url.path == "/oauth/google/start":
                now = time.time()
                for k in [k for k, t in oauth_states.items() if now - t > 600]:
                    oauth_states.pop(k, None)
                st = secrets.token_urlsafe(24)
                oauth_states[st] = now
                return self._redirect(gmail.auth_url(st, redirect_uri(self.headers)))
            if url.path == "/oauth/google/callback":
                # the state must be one this server just handed out: stops a forged callback linking another mailbox
                if not q.get("state") or oauth_states.pop(q["state"], None) is None:
                    return self._redirect("/dashboard/?gmail=" + urllib.parse.quote("sign-in expired: try Connect Gmail again"))
                if q.get("error") or not q.get("code"):
                    return self._redirect("/dashboard/?gmail=" + urllib.parse.quote("not connected: " + (q.get("error") or "no code")))
                try:
                    gmail.finish(q["code"], redirect_uri(self.headers))
                except GmailError as e:
                    return self._redirect("/dashboard/?gmail=" + urllib.parse.quote(str(e)[:200]))
                return self._redirect("/dashboard/?gmail=connected")
            return self.send_error(404)

        def do_POST(self):
            try:
                return self._post()
            finally:
                hub_wake.set()         # anything a click changed goes to HubSpot within seconds

        def _send_first(self, reviewer, lid: str, to: str):
            m = reviewer.ready_to_send(lid, to)
            if suppressed.has(m["to"], lid):
                raise PermissionError(f"{lid} asked not to be emailed")
            if (reviewer.book.data.get(lid) or {}).get("going") and inbox.settle(gmail, reviewer, only=lid):
                return self._json(200, {"ok": True})          # it had already left before a restart
            reviewer.going(lid, m["to"])
            try:
                res = gmail.send(m["to"], m["subject"], m["body"])
            except GmailError as e:
                if "may have gone out" not in str(e):
                    reviewer.not_gone(lid)
                return self._json(502 if not isinstance(e, GmailAuth) else 401, {"error": str(e)})
            reviewer.mark_sent(lid, m["to"], gmail={**res, "subject": m["subject"]})
            return self._json(200, {"ok": True})

        def _live(self, body: dict, reviewer):
            if self.path == "/api/live/search":
                return self._json(202, {"search": search.start()})
            if self.path == "/api/live/picks":
                ok = {l["domain"] for l in ready(reviewer.leads, reviewer.book.data, suppressed.has)}
                return self._json(200, {"picks": picks.set(body.get("ids") or [], ok)})
            if self.path == "/api/live/send":
                # one click by a person: approve exactly the words on their screen, then send them
                lid, subject, text = body.get("lead_id", ""), str(body.get("subject") or "").strip(), str(body.get("body") or "").strip()
                if not subject or not text:
                    raise ValueError("the email needs a subject and a body")
                if not gmail.connected:
                    return self._json(401, {"error": "connect Gmail first"})
                with reviewer.sending(lid):
                    if suppressed.has(str(body.get("to") or ""), lid):
                        raise PermissionError("this company asked not to be emailed")
                    if (reviewer.book.data.get(lid) or {}).get("going") and inbox.settle(gmail, reviewer, only=lid):
                        return self._json(200, {"ok": True})
                    check_email(subject, text)
                    reviewer.may_email(lid, config.DEMO_RECIPIENT or str(body.get("to") or ""))          # refuse before anything is recorded or learned
                    reviewer.review(lid, "edit", subject, text, to=str(body.get("to") or ""), base=body.get("v"))
                    return self._send_first(reviewer, lid, str(body.get("to") or ""))
            return self._json(404, {"error": "unknown endpoint"})

        def _post(self):
            if not self._authorized():
                return
            # The browser re-sends Basic credentials on any request, including a form another site submits.
            # Requiring JSON forces a CORS preflight, which this server never approves.
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                return self._json(415, {"error": "send application/json"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 200_000:
                    return self._json(413, {"error": "too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                _, reviewer = current()
                if self.path == "/api/review":
                    rec = reviewer.review(body.get("lead_id", ""), body.get("action", ""), body.get("subject", ""),
                                          body.get("body", ""), body.get("reason", ""), body.get("to") or "")
                    return self._json(200, {"record": rec})
                if self.path.startswith("/api/live/"):
                    if reviewer.read_only:
                        raise PermissionError("demo data is read-only")
                    try:
                        return self._live(body, reviewer)
                    finally:
                        live_cache.pop("at", None)      # the click shows at once
                if self.path == "/api/evals/run":
                    run_evals(body.get("only") if body.get("only") in ("failed", "fresh", "suite") else "", body.get("cases") or ())
                    return self._json(202, {"running": True})
                if self.path == "/api/sent":
                    reviewer.mark_sent(body.get("lead_id", ""), body.get("to") or "")
                    return self._json(200, {"ok": True})
                if self.path == "/api/gmail/send":
                    # sends only the approved text: the browser picks the address, never the words
                    lid = body.get("lead_id", "")
                    with reviewer.sending(lid):
                        return self._send_first(reviewer, lid, body.get("to") or "")
                if self.path == "/api/gmail/check":
                    try:
                        return self._json(200, check_inbox())
                    except GmailError as e:
                        return self._json(502, {"error": str(e)})
                if self.path == "/api/autopilot":
                    live_cache.pop("at", None)
                    autopilot_path.write_text(json.dumps({"on": bool(body.get("on"))}))
                    return self._json(200, {"autopilot": autopilot()})
                if self.path == "/api/hubspot/sync":
                    if not hub.configured:
                        return self._json(409, {"error": "set HUBSPOT_TOKEN on the host first"})
                    if body.get("refresh_owner"):
                        (hub.db.get("setup") or {}).pop("owner", None)
                    res = hub_sync(body.get("lead_id") or None)
                    if body.get("verify"):
                        try:
                            asked = body.get("lead_id")       # a cleared test run is still in HubSpot, so it can still be read back
                            return self._json(200, {"verify": {k: hub.verify(k) for k in ([asked] if asked and hub.record(asked) else res)}})
                        except Exception as e:
                            return self._json(502, {"error": str(e)[:300]})
                    return self._json(200, {"hubspot": hub.status(), "setup": {k: v for k, v in (hub.db.get("setup") or {}).items() if k != "stages"},
                                            "leads": {k: {x: r.get(x) for x in ("status", "deal_url", "error")} for k, r in res.items()}})
                if self.path == "/api/s2/reset":
                    # clears a test run: the thread, its CRM row, and puts the email back to approved
                    lid = body.get("lead_id", "")
                    if reviewer.read_only:
                        raise PermissionError("demo data is read-only")
                    to = ((reviewer.book.data.get(lid) or {}).get("sent") or {}).get("to", "")
                    if not config.is_test_address(to):
                        return self._json(403, {"error": "only test conversations can be reset (LEADS_TEST_EMAILS)"})
                    scheduler().reset(lid)
                    reviewer.unsend(lid)
                    return self._json(200, {"ok": True})
                if self.path == "/api/gmail/disconnect":
                    gmail.disconnect()
                    return self._json(200, {"ok": True})
                if self.path == "/api/reply":
                    reviewer.set_reply(body.get("lead_id", ""), body.get("reply_status") or "")
                    return self._json(200, {"ok": True})
                if self.path.startswith("/api/s2/"):
                    if reviewer.read_only:
                        raise PermissionError("demo data is read-only")
                    lid, s = body.get("lead_id", ""), scheduler()
                    if self.path == "/api/s2/reply":
                        d = reviewer.book.data.get(lid) or {}
                        sent = None
                        if d.get("status") == "sent":
                            sent = {"to": (d.get("sent") or {}).get("to"), "subject": (d.get("final") or {}).get("subject"),
                                    "body": (d.get("final") or {}).get("body")}
                        v = s.reply(lid, body.get("text") or "", reviewer.lead(lid), sent)
                        if v.get("reply_status") in REPLY_STATUS and d.get("status") == "sent":
                            reviewer.set_reply(lid, v["reply_status"])   # keep Sequence 1's field in step
                    elif self.path == "/api/s2/approve_send":
                        ans = {k: body[k] for k in ("subject", "body", "cancel") if k in body}
                        if body.get("via_gmail") and not body.get("cancel"):
                            p, th = s.pending(lid), s.view(lid)
                            if not p or p.get("kind") != "approve_send":
                                raise ValueError("nothing waiting for approve send")
                            if not (ans.get("subject") or "").strip() or not (ans.get("body") or "").strip():
                                raise ValueError("the proposal needs a subject and a body")
                            d = reviewer.book.data.get(lid) or {}
                            tid = (d.get("sent") or {}).get("thread_id")
                            try:   # in the same thread as the first email, as a reply to their latest message
                                gmail.send(th["contact_email"], ans.get("subject") or "", ans.get("body") or "",
                                           thread_id=tid, in_reply_to=inbox.last_message_id(d))
                            except GmailError as e:
                                return self._json(502, {"error": str(e)})
                        v = s.resume(lid, "approve_send", ans)
                    elif self.path == "/api/s2/booking":
                        v = s.resume(lid, "approve_booking", {"taken": bool(body.get("taken"))})
                    else:
                        return self._json(404, {"error": "unknown endpoint"})
                    return self._json(200, {"thread": v})
                if self.path == "/api/redraft":
                    reviewer.redraft(body.get("lead_id", ""))
                    return self._json(202, {"queued": True})
                return self._json(404, {"error": "unknown endpoint"})
            except PermissionError as e:
                return self._json(409, {"error": str(e)})
            except (KeyError, ValueError) as e:
                return self._json(400, {"error": str(e).strip("'")})

    handler = functools.partial(Handler, directory=str(ROOT))
    print(f"Dashboard: http://{host}:{port}/dashboard/" + ("   (demo data, read-only)" if demo else "")
          + ("   (login required)" if password else ""), flush=True)
    http.server.ThreadingHTTPServer((host, port), handler).serve_forever()

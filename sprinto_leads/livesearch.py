"""The search a visitor can start from the dashboard: ten companies from today's funding news, researched and scored
in about a minute, several at once, by the same rules as the weekly run. Then the best few that fit and are not on the
list yet get a contact (their own site, then Hunter.io) and a first draft, and join the list. Nothing is ever sent, and
the leads, drafts and conversations already there are not touched."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from .costs import job
from .contacts import find_contact
from .discovery import _add_item, _feed_page, fill_rounds, resolve, rubric1, triage
from .fetch import Fetcher
from .hunter import Hunter, enrich
from .research import research

TARGET = 10
FIT_GOAL = 3                 # with fewer that fit, the search goes on: the bar is never lowered instead
EXTRA = 5                    # this many more companies, once
WORKERS = 6
MAX_SECONDS = 170            # stop starting new companies after this
COOLDOWN = 20                # seconds between two searches: the page is public
PER_DAY = int(os.environ.get("LEADS_LIVE_SEARCHES_PER_DAY", "12"))   # and each one costs a few cents

CONTACTS = int(os.environ.get("LEADS_LIVE_CONTACTS", "3"))           # companies per search that get a contact and a draft
HUNTER_PER_DAY = int(os.environ.get("LEADS_LIVE_HUNTER_PER_DAY", "12"))   # Hunter calls: the page is public, credits are few
FITS = ("qualify", "review")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LiveSearch:
    def __init__(self, data_dir: Path, llm, ledger=None, fetcher=Fetcher, save=None, hunter=Hunter):
        self.dir, self.llm, self.ledger, self.new_fetcher = Path(data_dir), llm, ledger, fetcher
        self.path, self.seen_path = self.dir / "live_search.json", self.dir / "live_headlines.json"
        self.save, self.new_hunter = save, hunter        # save(lead): draft it and put it on the list. None = no contacts
        self.full: dict = {}
        self._lock = threading.Lock()
        try:
            self.s = json.loads(self.path.read_text())
            self.s["running"] = False                    # a restart in the middle ends that search
        except (OSError, ValueError):
            self.s = {"running": False, "companies": [], "log": [], "starts": []}

    def state(self) -> dict:
        with self._lock:
            s = {**self.s, "target": self.s.get("goal", TARGET), "companies": list(self.s["companies"]), "log": list(self.s["log"])}
        s.pop("starts", None)
        s.pop("hunter", None)
        if self.ledger and s.get("id"):
            s["cost_usd"] = round(self.ledger.usd("search", s["id"]), 5)
        return s

    def start(self) -> dict:
        now = time.time()
        with self._lock:
            starts = [t for t in self.s.get("starts", []) if now - t < 86400]
            if self.s["running"]:
                raise ValueError("a search is already running")
            if starts and now - starts[-1] < COOLDOWN:
                raise ValueError("a search has just finished: try again in a few seconds")
            if len(starts) >= PER_DAY:
                raise ValueError(f"today's {PER_DAY} searches are used up")
            self.full = {}
            self.s = {"running": True, "id": f"s{int(now)}", "saved": [], "note": "",
                      "hunter": [t for t in self.s.get("hunter", []) if now - t < 86400], "started_at": _now(), "companies": [], "log": [],
                      "starts": starts + [now], "step": "Reading funding news"}
        self._say("Started a search for 10 companies")
        threading.Thread(target=self._run, daemon=True).start()
        return self.state()

    def _say(self, msg: str, **kw):
        with self._lock:
            self.s["log"].append({"at": _now(), "msg": msg, **kw})

    def _save(self):
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.s, default=str))
            tmp.replace(self.path)

    def _run(self):
        t0 = time.time()
        with job("search", self.s["id"]):
            try:
                self._research(self._candidates(t0), t0)
                self._contacts()
            except Exception as e:
                print("live search stopped: " + config.redact(f"{type(e).__name__}: {e}")[:300], flush=True)
                self.s["error"] = "The search stopped early. Try again in a minute."
                self._say("The search stopped early")
        n = len(self.s["companies"])
        fit = sum(1 for c in self.s["companies"] if c["verdict"] in ("qualify", "review"))
        self._say(f"Search finished: {n} companies, {fit} fit")
        with self._lock:
            self.s.update(running=False, step="", seconds=round(time.time() - t0))
        self._save()

    # --- news -> companies worth researching ---------------------------------------------------------
    def _headlines(self) -> list[dict]:
        """The newest page of every feed, plus the headlines the weekly run banked."""
        since = datetime.now(timezone.utc) - timedelta(days=config.NEWS_WINDOW_DAYS)
        try:
            items = [i for i in json.loads((self.dir / "headline_pool.json").read_text()) if (i.get("date") or "") >= since.isoformat()]
        except (OSError, ValueError):
            items = []
        pages = 1 if items else 4
        urls = [(f, u if n == 1 else f"{u}?paged={n}") for f, u in config.FEEDS.items() for n in range(1, pages + 1)
                if n == 1 or f != "inc42"]                # its robots.txt does not allow the paged address
        with ThreadPoolExecutor(8) as ex:
            got = list(ex.map(lambda fu: (fu[0], _feed_page(self.new_fetcher(), fu[1])), urls))
        seen, out = set(), []
        for feed, rows in got:
            for it in rows:
                _add_item(it, feed, since, out, seen)
        have = {i["headline"] for i in out}
        out += [i for i in items if i["headline"] not in have]
        return sorted(out, key=lambda i: i.get("date") or "", reverse=True)

    def _candidates(self, t0: float) -> list[dict]:
        items = self._headlines()
        self._say(f"Read {len(items)} funding headlines")
        with self._lock:
            self.s.update(headlines=len(items), step="Picking B2B software companies")
        try:
            known = json.loads(self.seen_path.read_text())   # headlines the model has read before are not paid for twice
        except (OSError, ValueError):
            known = {}
        ref, want = self.s["id"], TARGET + EXTRA + 6                 # a few spares: some have no website we can confirm
        have = self._on_the_list()
        old = lambda r: (r.get("headline") or "") in have or (r.get("company") or "").strip().lower() in have

        def read(batch):
            with job("search", ref):
                rows = triage(batch, self.llm)
                fill_rounds(rows, self.new_fetcher(), self.llm)
                return rows

        rows, i = [], 0
        while i < len(items) and time.time() - t0 < 60:
            chunk = items[i:i + 120]
            i += 120
            rows += [known[c["headline"]] for c in chunk if c["headline"] in known]
            new = [c for c in chunk if c["headline"] not in known]
            with ThreadPoolExecutor(WORKERS) as ex:
                for got in ex.map(read, [new[k:k + 20] for k in range(0, len(new), 20)]):
                    rows += got
                    known.update({r["headline"]: r for r in got})
            kept = rubric1(rows)[0]
            if sum(not old(r) for r in kept) >= want:
                break
        fresh = {i["headline"] for i in items}
        self.seen_path.write_text(json.dumps({k: v for k, v in known.items() if k in fresh}, default=str))
        if items and not rows:
            raise RuntimeError("the model classified none of the headlines")
        kept = rubric1(rows)[0]
        self._say(f"{len(kept)} are B2B software companies that raised a Series A to C")
        return sorted(kept, key=old)                         # new companies first; ones already on the list only fill the gap

    def _on_the_list(self) -> set[str]:
        """Headlines and names of the companies the weekly run already researched."""
        try:
            leads = json.loads((self.dir / "leads.json").read_text())["leads"]
        except (OSError, ValueError, KeyError):
            return set()
        return {(l.get("news") or {}).get("headline") or "" for l in leads} | {(l.get("company") or "").strip().lower() for l in leads} - {""}

    # --- companies -> verdicts --------------------------------------------------------------------------
    def _research(self, rows: list[dict], t0: float):
        ref, queue, taken, domains = self.s["id"], list(rows), {"n": 0}, set()
        with self._lock:
            self.s["step"] = "Researching companies"

        def worker():
            with job("search", ref):
                while True:
                    with self._lock:
                        if not queue or taken["n"] >= self.s.get("goal", TARGET) or time.time() - t0 > MAX_SECONDS:
                            return
                        row = queue.pop(0)
                        taken["n"] += 1
                    lead = self._one(row, domains)
                    with self._lock:
                        if lead is None:
                            taken["n"] -= 1              # no website: a spare takes its place
                        else:
                            self.s["companies"].append(lead)
                    if lead:
                        fit = lead["verdict"] in ("qualify", "review")
                        self._say(f"{'Shortlisted' if fit else 'Ruled out'} {lead['company']}: {lead['why']}")

        def everyone():
            with ThreadPoolExecutor(WORKERS) as ex:
                for f in [ex.submit(worker) for _ in range(WORKERS)]:
                    f.result()

        everyone()
        fit = sum(c["verdict"] in ("qualify", "review") for c in self.s["companies"])
        if fit < FIT_GOAL and queue and time.time() - t0 < MAX_SECONDS - 30:
            more = min(EXTRA, len(queue))
            self._say(f"Only {fit} fit so far: looking at {more} more companies")
            with self._lock:
                self.s.update(goal=len(self.s["companies"]) + more, step="Looking at more companies")
            taken["n"] = len(self.s["companies"])
            everyone()

    # --- companies that fit -> a contact, a verified email, a first draft ----------------------------------
    def _contacts(self):
        if not self.save:
            return
        from .live import unsure
        have = self._on_the_list()
        new = sorted((l for l in self.full.values() if l["verdict"] in FITS and l["domain"] not in have
                      and l["company"].strip().lower() not in have),
                     key=lambda l: (unsure(l), -((l.get("score") or {}).get("total") or 0)))[:CONTACTS]
        if not new:
            return
        with self._lock:
            self.s["step"] = "Finding contacts and writing emails"
            left = max(0, HUNTER_PER_DAY - len(self.s["hunter"]))
        ref, share = self.s["id"], [min(2, max(0, left - 2 * i)) for i in range(len(new))]     # two calls a company at most

        def one(lead, calls):
            with job("search", ref):
                name = lead["company"]
                if not calls:
                    return self._no_hunter(name, "today's Hunter lookups are used up")
                hunter = self.new_hunter(max_calls=calls)
                try:
                    try:
                        lead.update(find_contact(lead, self.new_fetcher(), self.llm))
                    except Exception as e:                    # their site did not answer: Hunter may still know them
                        lead.update(contact=None, alternates=[], email=None, contact_error=str(e)[:200])
                    got = enrich(lead, hunter)
                finally:
                    with self._lock:
                        self.s["hunter"] += [time.time()] * hunter.calls
                if not got["hunter"]["used"]:                 # not saved, so the next search asks again
                    return self._no_hunter(name, got["hunter"]["note"])
                lead.update(got, status="not_contacted", found_at=_now())
                lead.pop("article_text", None)
                who, mail = lead.get("contact") or {}, lead.get("email") or {}
                if mail.get("address"):
                    self._say(f"Found {who.get('name') or 'a contact'} at {name}"
                              + (", work email verified by Hunter" if mail.get("verified") else ", work email not verified"))
                else:
                    self._say(f"No work email found for {name}")
                if self.save(lead):
                    self._say(f"Wrote the first email for {name}. It waits for your review")
                with self._lock:
                    self.s["saved"].append(lead["domain"])

        with ThreadPoolExecutor(CONTACTS or 1) as ex:
            for f in [ex.submit(one, l, n) for l, n in zip(new, share)]:
                try:
                    f.result()
                except Exception as e:                        # one company must not stop the others
                    print("live search, contact: " + config.redact(f"{type(e).__name__}: {e}")[:200], flush=True)

    def _no_hunter(self, name: str, why: str):
        with self._lock:
            self.s["note"] = f"No contact lookup: {why}"
        self._say(f"Could not look up a contact for {name}: {why}")

    def _one(self, row: dict, domains: set) -> dict | None:
        from .live import reasons, sources
        fetcher = self.new_fetcher()
        try:
            t = resolve(row, fetcher, self.llm)
            if not t["domain"] or t["domain"] in config.EXISTING_CUSTOMERS:
                return None
            with self._lock:
                if t["domain"] in domains:           # the same company under another spelling
                    return None
                domains.add(t["domain"])
            lead = research(t, fetcher, self.llm)
        except Exception as e:
            print(f"live search: {row.get('company')} failed: {type(e).__name__}: {str(e)[:160]}", flush=True)
            return None
        if lead["verdict"] == "unresolved":
            return None
        with self._lock:
            self.full[lead["domain"]] = lead
        return {"id": lead["domain"], "company": lead["company"], "verdict": lead["verdict"],
                "score": (lead.get("score") or {}).get("total"), "why": reasons(lead), "sources": sources(lead),
                "round": (lead.get("news") or {}).get("round")}

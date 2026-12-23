"""The feedback loop: Signal -> Capture -> Store -> Retrieve -> Apply.

Signal:   approve as-is, edit and approve, or reject.
Capture:  the exact before/after text, the action, the reason and the disagreement score.
Store:    review records (before/after pairs) and the lessons drawn from them: Postgres (Supabase or Neon)
          when DATABASE_URL is set, else data/feedback.json.
Retrieve: per lead, filter lessons by segment, score them (structured + BM25), keep the top 5 above a floor.
Apply:    drafts.write_draft puts them in their own prompt section.

Disagreement (Knowledge Base, section 5): unchanged approval = 0; edited = share of words changed x 100
(normalised word-level edit distance); rejection = 100."""
import json
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .safety import poisoned, scrub

LOCK = threading.RLock()


def words(text: str) -> list[str]:
    return re.findall(r"\w+|[^\w\s]", (text or "").lower())


def edit_distance(a: list, b: list) -> int:
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def disagreement(action: str, before: dict, after: dict | None) -> float:
    if action == "reject":
        return 100.0
    if action == "approve" or not after:
        return 0.0
    a = words(before.get("subject", "") + " \n " + before.get("body", ""))
    b = words(after.get("subject", "") + " \n " + after.get("body", ""))
    if not a and not b:
        return 0.0
    return round(100 * edit_distance(a, b) / max(len(a), len(b)), 1)


def band(round_: str | None) -> str:
    r = (round_ or "").lower()
    if any(k in r for k in ("pre-seed", "seed", "angel")):
        return "seed"
    if "series a" in r:
        return "series_a"
    if "series b" in r:
        return "series_b"
    if r.startswith("series") or any(k in r for k in ("growth", "late")):
        return "series_c_plus"
    return "unknown"


def segment_of(lead: dict) -> str:
    f = (lead.get("fields") or {}).get("funding_stage")
    return band((f.get("value") if isinstance(f, dict) else f) or (lead.get("news") or {}).get("round"))


def sectors_of(lead: dict) -> set:
    f = (lead.get("fields") or {}).get("regulated_buyers")
    v = f.get("value") if isinstance(f, dict) else f
    return {str(x).lower() for x in v} if isinstance(v, list) else set()


def context_of(lead: dict) -> str:
    def val(k):
        f = (lead.get("fields") or {}).get(k)
        v = f.get("value") if isinstance(f, dict) else f
        return " ".join(map(str, v)) if isinstance(v, list) else str(v or "")
    n = lead.get("news") or {}
    return " ".join([val("buyer"), val("regulated_buyers"), val("security_features"), n.get("what") or "",
                     n.get("round") or "", (lead.get("contact") or {}).get("title") or ""])


def bm25(query: list[str], docs: list[list[str]], k1: float = 1.2, b: float = 0.75) -> list[float]:
    import math
    q = {w for w in query if w.isalnum() and len(w) > 2}
    n, avg = len(docs), (sum(map(len, docs)) / len(docs)) if docs else 1
    out = []
    for d in docs:
        s = 0.0
        for w in q:
            tf = d.count(w)
            if tf:
                df = sum(1 for x in docs if w in x)
                s += math.log(1 + (n - df + 0.5) / (df + 0.5)) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(d) / avg))
        out.append(s)
    return out


class Store:
    """In memory while running; saved to Postgres (Supabase / Neon) when DATABASE_URL is set, else to a file."""

    def __init__(self, path: Path, database_url: str | None = None):
        self.path = path
        url = config.DATABASE_URL if database_url is None else database_url
        self.db = None
        if url:
            from .pgstore import PgBackend, import_file
            self.db = PgBackend(url)
            self.data = self.db.load() or import_file(self.db, path) or {"version": 0, "records": [], "lessons": []}
        else:
            self.data = json.loads(path.read_text()) if path.exists() else {"version": 0, "records": [], "lessons": []}
        self.data["records"] = [self._clean(r) for r in self.data["records"]]

    @property
    def where(self) -> str:
        return "postgres" if self.db else "file"

    def save(self):
        if self.db:
            with LOCK:
                self.db.save(self.data)
            return
        with LOCK:   # the review thread and the learning worker both save; they share one temp file
            tmp = self.path.with_suffix(".tmp")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self.data, indent=1))
            tmp.replace(self.path)

    @property
    def version(self) -> int:
        return self.data["version"]

    @staticmethod
    def _clean(rec: dict) -> dict:
        """A key or phone number pasted into an email is never kept here, nor shown to the model later."""
        return {**rec, **{k: scrub(rec[k]) for k in ("before", "after", "reason") if rec.get(k)}}

    def add_record(self, rec: dict) -> dict:
        rec = self._clean({"id": uuid.uuid4().hex[:10], "at": datetime.now(timezone.utc).isoformat(), **rec})
        self.data["records"].append(rec)
        self.save()
        return rec

    # --- retrieve ---------------------------------------------------------------
    def top_lessons(self) -> list[dict]:
        ls = sorted((l for l in self.data["lessons"] if not poisoned(l["rule"])), key=lambda l: (l["support"], l["updated"]), reverse=True)
        return ls[: config.LESSONS_IN_PROMPT]

    def lessons_for(self, lead: dict) -> list[dict]:
        """Session 3 retrieval: filter by segment, hybrid score, rerank, keep the top 5 above a floor.

        Filter:  lessons learned from reviews in the lead's segment (funding band), plus lessons
                 confirmed in two or more reviews (general rules), so a new segment is never empty.
        Score:   structured match (segment, ladder rung, regulated sector) + lexical BM25 of the rule
                 against the lead's context + support. No semantic embeddings: this deployment has no
                 embedding API, so 'hybrid' here means structured + lexical.
        Floor:   a lesson below RETRIEVAL_FLOOR is left out even if fewer than 5 remain."""
        lessons = [l for l in self.data["lessons"] if not poisoned(l["rule"])]
        if not lessons:
            return []
        recs = {r["id"]: r for r in self.data["records"]}
        seg, rung, sectors = segment_of(lead), (lead.get("contact") or {}).get("rung"), sectors_of(lead)
        query = words(context_of(lead))
        docs = [words(l["rule"] + " " + l.get("part", "")) for l in lessons]
        lex = bm25(query, docs)
        top = max(lex) or 1
        scored = []
        for l, x in zip(lessons, lex):
            src = [recs[i] for i in l.get("from", []) if i in recs]
            segs = {r.get("segment") or band(r.get("round")) for r in src}
            if seg not in segs and l["support"] < 2 and segs:
                continue                                   # another segment's one-off: filtered out
            s = (0.35 * (seg in segs) + 0.15 * any(r.get("rung") == rung for r in src)
                 + 0.1 * bool(sectors & {x for r in src for x in r.get("sectors") or []})
                 + 0.25 * (x / top) + 0.15 * min(l["support"], 5) / 5)
            if s >= config.RETRIEVAL_FLOOR:
                scored.append((round(s, 3), l))
        scored.sort(key=lambda t: (t[0], t[1]["updated"]), reverse=True)
        return [{**l, "relevance": s} for s, l in scored[: config.LESSONS_IN_PROMPT]]

    def examples_for(self, lead: dict) -> list[dict]:
        """Before/after pairs from edited reviews; same segment and rung first, then most recent."""
        rung, seg = (lead.get("contact") or {}).get("rung"), segment_of(lead)
        edited = [r for r in self.data["records"] if r["action"] == "edit" and not any(
            poisoned(f"{(r.get(k) or {}).get('subject') or ''}\n{(r.get(k) or {}).get('body') or ''}") for k in ("before", "after"))]
        edited.sort(key=lambda r: ((r.get("segment") or band(r.get("round"))) == seg, r.get("rung") == rung, r["at"]), reverse=True)
        return edited[: config.EXAMPLES_IN_PROMPT]

    # --- learn ------------------------------------------------------------------
    def learn(self, rec: dict, llm) -> list[dict]:
        """Turn one review into general lessons, or reinforce ones already known."""
        if rec["action"] == "approve":
            for lid in rec.get("lessons_applied", []):   # an untouched draft confirms the lessons it used
                for l in self.data["lessons"]:
                    if l["id"] == lid:
                        l["support"] += 1
            self.save()
            return []
        known = [{"id": l["id"], "rule": l["rule"]} for l in self.data["lessons"]]
        if rec["action"] == "reject":
            change = f"She REJECTED this draft. Reason: {rec.get('reason') or '(none given)'}\nDRAFT:\n{rec['before']['body']}"
        else:
            change = (f"BEFORE (AI draft):\nSubject: {rec['before']['subject']}\n{rec['before']['body']}\n\n"
                      f"AFTER (what she approved):\nSubject: {rec['after']['subject']}\n{rec['after']['body']}"
                      + (f"\n\nHer note: {rec['reason']}" if rec.get("reason") else ""))
        prompt = (
            "The Growth Lead reviewed an outbound email draft. Work out what she consistently wants, as "
            "short general rules that would improve FUTURE drafts to OTHER companies (not facts about this "
            "company). Ignore pure typo fixes.\n\n" + change +
            f"\n\nLessons already known: {json.dumps(known)}\n\n"
            'Return {"new": [{"rule": "imperative, under 20 words", "part": "subject|opening|body|pitch|ask|tone"}], '
            '"reinforced": ["<id of a known lesson this edit confirms>"]}. At most 3 new rules; none that repeat a known one.'
        )
        res = llm.json(prompt, "You turn editor feedback into reusable writing rules. Reply with JSON only.",
                       model=config.MODEL_SMART, max_tokens=700)
        now = datetime.now(timezone.utc).isoformat()
        added = []
        with LOCK:
            for lid in res.get("reinforced") or []:
                for l in self.data["lessons"]:
                    if l["id"] == lid:
                        l["support"] += 1
                        l["updated"] = now
                        l["from"].append(rec["id"])
            for n in (res.get("new") or [])[:3]:
                rule = str(n.get("rule") or "").strip()
                if not rule or poisoned(rule):
                    continue
                l = {"id": uuid.uuid4().hex[:8], "rule": rule, "part": n.get("part") or "body", "support": 1,
                     "created": now, "updated": now, "from": [rec["id"]]}
                self.data["lessons"].append(l)
                added.append(l)
            self.data["lessons"].sort(key=lambda l: (l["support"], l["updated"]), reverse=True)
            self.data["lessons"] = self.data["lessons"][: config.MAX_LESSONS]
            self.data["version"] += 1
            rec["lessons_added"] = [l["id"] for l in added]
            self.save()
        return added


def series(records: list[dict]) -> list[dict]:
    """One point per review, in order: the chart data."""
    pts, lessons = [], set()
    for i, r in enumerate(sorted(records, key=lambda r: r["at"]), 1):
        lessons |= set(r.get("lessons_added") or [])
        pts.append({"n": i, "company": r["company"], "action": r["action"], "disagreement": r["disagreement"],
                    "personalization": r.get("personalization_before"), "lessons_total": len(lessons),
                    "lessons_used": len(r.get("lessons_applied") or []), "at": r["at"]})
    return pts

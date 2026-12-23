"""What each part of the agent costs. Every model call is booked to the job it was made for (search, drafts,
replies, evals), so the dashboard can show the cost of a search and the cost of answering one reply."""
import json
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

JOB: ContextVar[tuple] = ContextVar("llm_job", default=("other", ""))   # LangGraph copies the context into its threads


@contextmanager
def job(name: str, ref: str = ""):
    """Everything the model does inside this block is booked to `name` (and to `ref`, e.g. one company)."""
    if JOB.get()[0] == "evals":                  # a test conversation is not a real reply
        name, ref = JOB.get()
    token = JOB.set((name, ref))
    try:
        yield
    finally:
        JOB.reset(token)


class Ledger:
    def __init__(self, path: Path):
        self.path, self._lock = Path(path), threading.Lock()
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {"since": datetime.now(timezone.utc).isoformat(timespec="seconds"), "jobs": {}}

    def today(self) -> dict:
        """Money and calls since midnight UTC, whatever the job: what the daily limit looks at."""
        d, day = self.data.get("today") or {}, datetime.now(timezone.utc).date().isoformat()
        return d if d.get("day") == day else {"day": day, "usd": 0.0, "calls": 0}

    def add(self, usd: float):
        name, ref = JOB.get()
        with self._lock:
            t = self.today()
            self.data["today"] = {**t, "usd": t["usd"] + usd, "calls": t["calls"] + 1}
            j = self.data["jobs"].setdefault(name, {"calls": 0, "usd": 0.0, "refs": {}})
            j["calls"] += 1
            j["usd"] += usd
            if ref:
                j["refs"][ref] = j["refs"].get(ref, 0.0) + usd
                while len(j["refs"]) > 200:                  # keep the newest: this file must not grow for ever
                    j["refs"].pop(next(iter(j["refs"])))
            self._save()

    def _save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(self.path)
        except OSError:
            pass                                             # a full disk must not stop the agent answering

    def count(self, name: str, n: int = 1):
        """Units of work done in a job (replies answered), for the cost of one."""
        if JOB.get()[0] == "evals":
            return
        with self._lock:
            j = self.data["jobs"].setdefault(name, {"calls": 0, "usd": 0.0, "refs": {}})
            j["units"] = j.get("units", 0) + n
            self._save()

    def usd(self, name: str, ref: str = "") -> float:
        with self._lock:
            j = self.data["jobs"].get(name) or {}
            return j.get("refs", {}).get(ref, 0.0) if ref else j.get("usd", 0.0)

    def summary(self) -> dict:
        with self._lock:
            jobs = {k: {"calls": v["calls"], "usd": round(v["usd"], 6), "units": v.get("units", 0)}
                    for k, v in self.data["jobs"].items()}
            r = jobs.get("reply") or {}
            return {"since": self.data["since"], "jobs": jobs, "total": round(sum(j["usd"] for j in jobs.values()), 6),
                    "per_reply": round(r["usd"] / r["units"], 6) if r.get("units") else None}

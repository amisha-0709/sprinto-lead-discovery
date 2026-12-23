"""Start the outreach over: every draft waits for review again, and nothing has been sent. The research, the drafts,
the lessons and the do-not-contact list stay. Everything it clears is copied to data/backups first.

It runs once per word in LEADS_RESET_OUTREACH, before the server opens its files. The dashboard is public, so there
is no button for it."""
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

THREADS = ("sequence2.sqlite", "sequence2.sqlite-wal", "sequence2.sqlite-shm", "sequence2.sqlite-journal",
           "sequence2_sent.json", "crm.json", "second_reads.json", "alerts.json")


def started_at(data_dir: Path) -> str:
    """When the outreach was last started over ("" = never). The score charts count reviews from here on."""
    try:
        return json.loads((Path(data_dir) / "outreach_reset.json").read_text())["at"]
    except (OSError, ValueError, KeyError):
        return ""


def start_over(data_dir: Path, word: str, log=print) -> bool:
    data_dir, mark = Path(data_dir), Path(data_dir) / "outreach_reset.json"
    book = data_dir / "drafts.json"
    if not word or not book.exists() or (mark.exists() and json.loads(mark.read_text()).get("word") == word):
        return False
    keep = data_dir / "backups" / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}"
    keep.mkdir(parents=True)
    files = [data_dir / n for n in THREADS if (data_dir / n).exists()]
    for f in [book, *files]:
        shutil.copy2(f, keep / f.name)
    out = {}
    for lid, d in json.loads(book.read_text()).items():
        before, sent = list(d.get("before") or []), d.get("sent") or {}
        if sent.get("to"):                         # remembered, so a real contact never gets a second "first" email
            before.append({"to": sent["to"], "at": sent.get("at")})
        out[lid] = {"versions": d.get("versions") or [], "status": "pending", **({"before": before} if before else {})}
    for f in files:
        f.unlink()
    tmp = book.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1))
    tmp.replace(book)
    mark.write_text(json.dumps({"word": word, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "backup": keep.name}))
    log(f"outreach started over: {len(out)} drafts wait for review, the old state is in backups/{keep.name}")
    return True

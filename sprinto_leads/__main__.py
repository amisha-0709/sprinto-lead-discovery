import argparse
import json
import os
from pathlib import Path

from . import config
from .pipeline import discover_only, run

ROOT = Path(__file__).resolve().parent.parent


def main():
    ap = argparse.ArgumentParser(prog="python -m sprinto_leads")
    ap.add_argument("--llm", choices=list(config.DEFAULT_MODELS),
                    help="model route (default: Claude if ANTHROPIC_API_KEY is set, Gemini if GEMINI_API_KEY is set, else OpenRouter)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="discover, qualify and find contacts; writes data/leads.json")
    r.add_argument("--max", type=int, default=config.MAX_COMPANIES, help="companies to research (default 15)")
    r.add_argument("--days", type=int, default=config.NEWS_WINDOW_DAYS, help="news window in days (default 30)")
    r.add_argument("--domains", help="skip discovery: comma-separated websites, e.g. acme.com,foo.io")
    r.add_argument("--out", default=os.environ.get("LEADS_DATA_DIR", str(ROOT / "data")))
    d = sub.add_parser("discover", help="daily: bank today's funding headlines into data/headline_pool.json")
    d.add_argument("--days", type=int, default=config.NEWS_WINDOW_DAYS)
    d.add_argument("--out", default=os.environ.get("LEADS_DATA_DIR", str(ROOT / "data")))
    s = sub.add_parser("serve", help="dashboard + review queue at http://localhost:8000/dashboard/")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    s.add_argument("--host", help="interface to listen on (default 127.0.0.1, or LEADS_HOST); "
                                  "anything else needs LEADS_DASHBOARD_PASSWORD")
    s.add_argument("--data", default=os.environ.get("LEADS_DATA_DIR", str(ROOT / "data")))
    e = sub.add_parser("evals", help="run the eval cases against the real model (nothing is sent)")
    e.add_argument("--code", action="store_true", help="only the cases that need no model")
    e.add_argument("--failed", action="store_true", help="only last time's failures, on fresh wording")
    e.add_argument("--fresh", action="store_true", help="everything, on the second wording of each case")
    e.add_argument("--out", default=os.environ.get("LEADS_DATA_DIR", str(ROOT / "data")))
    a = ap.parse_args()
    if a.llm:
        config.set_provider(a.llm)
    if a.cmd == "run":
        doms = [d.strip() for d in a.domains.split(",") if d.strip()] if a.domains else None
        run(Path(a.out), a.max, a.days, doms)
    elif a.cmd == "evals":
        from . import evals
        path = Path(a.out) / "evals.json"
        old = json.loads(path.read_text()) if path.exists() else None
        from .llm import LLM
        rep = evals.run(None if a.code else LLM(), "code" if a.code else "failed" if a.failed else "fresh" if a.fresh else "", old)
        if not a.code:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(rep, indent=1))
        for sev, n in rep["score"].items():
            print(f"{sev}: {n['passed']} of {n['total']}")
        print("tool cases only: run without --code for the full verdict" if a.code and rep["ships"] else "ships" if rep["ships"] else "does NOT ship: a Critical case failed")
        raise SystemExit(0 if rep["ships"] else 1)
    elif a.cmd == "discover":
        discover_only(Path(a.out), a.days)
    else:
        from .server import serve
        serve(a.port, Path(a.data), host=a.host)


if __name__ == "__main__":
    main()

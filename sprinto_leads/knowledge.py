"""The facts the reply agent may use when a prospect asks a question: the fixed notes in knowledge.md
plus the text of a few public sprinto.com pages, fetched politely (robots.txt) and cached for a day."""
import json
import os
import time
from pathlib import Path

from .clean import clean_html
from .fetch import Fetcher

NOTES = Path(__file__).with_name("knowledge.md")
URLS = [u.strip() for u in os.environ.get(
    "LEADS_KNOWLEDGE_URLS", "https://sprinto.com/").split(",") if u.strip()]
MAX_CHARS_PER_PAGE = 6000
REFRESH_SECONDS = 24 * 3600


class Knowledge:
    def __init__(self, data_dir: Path, fetcher: Fetcher | None = None, urls: list[str] | None = None):
        self.cache = Path(data_dir) / "knowledge_cache.json"
        self.fetcher, self.urls = fetcher, URLS if urls is None else urls

    def _pages(self) -> list[dict]:
        try:
            c = json.loads(self.cache.read_text())
            if time.time() - c["at"] < REFRESH_SECONDS and c.get("urls") == self.urls:
                return c["pages"]
        except (OSError, ValueError, KeyError):
            c = None
        f, pages = self.fetcher or Fetcher(), []
        for u in self.urls:
            try:
                p = f.get(u)
                if p.ok:
                    cl = clean_html(p.html, p.final_url or u)
                    pages.append({"url": u, "title": cl.title, "text": cl.text[:MAX_CHARS_PER_PAGE]})
            except Exception as e:      # the page is a bonus: the notes alone are enough to answer a prospect
                print(f"knowledge page {u} skipped: {type(e).__name__}: {e}", flush=True)
        if pages or c is None:   # keep yesterday's copy if today's fetch failed
            try:
                self.cache.write_text(json.dumps({"at": time.time(), "urls": self.urls, "pages": pages}))
            except OSError:
                pass
            return pages
        try:                     # and look again in an hour, not on every reply
            self.cache.write_text(json.dumps({**c, "at": time.time() - REFRESH_SECONDS + 3600, "urls": self.urls}))
        except OSError:
            pass
        return c["pages"]

    def text(self) -> str:
        out = [NOTES.read_text()]
        for p in self._pages():
            out.append(f"\n## Public page: {p['url']} ({p['title']})\n{p['text']}")
        return "\n".join(out)

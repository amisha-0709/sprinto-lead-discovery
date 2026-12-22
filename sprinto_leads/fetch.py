"""Polite fetcher. Every fetch is recorded, including the ones that fail silently elsewhere:
Cloudflare challenges, JavaScript-only shells, robots.txt refusals and empty pages."""
import time
from dataclasses import dataclass, field
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
import urllib3

from . import config


@dataclass
class Page:
    url: str
    ok: bool
    status: int | None = None
    reason: str = ""          # why it failed, or "" when ok
    html: str = ""
    final_url: str = ""


@dataclass
class Fetcher:
    session: requests.Session = field(default_factory=requests.Session)
    _robots: dict = field(default_factory=dict)
    log: list = field(default_factory=list)
    context: str = ""          # the company being researched: tags each fetch for the research replay

    def __post_init__(self):
        self.session.headers.update({"User-Agent": config.USER_AGENT, "Accept-Language": "en"})

    def allowed(self, url: str) -> bool:
        base = "{0.scheme}://{0.netloc}".format(urlparse(url))
        if base not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get(urljoin(base, "/robots.txt"), timeout=config.FETCH_TIMEOUT)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except requests.RequestException:
                rp.parse([])
            self._robots[base] = rp
        return self._robots[base].can_fetch(config.USER_AGENT, url)

    def get(self, url: str) -> Page:
        page = self._get(url)
        self.log.append({"url": url, "ok": page.ok, "status": page.status, "reason": page.reason,
                         "at": round(time.time(), 2), "lead": self.context, "chars": len(page.html or "")})
        return page

    def _get(self, url: str) -> Page:
        if not self.allowed(url):
            return Page(url, False, reason="robots_disallow")
        try:
            r = self.session.get(url, timeout=config.FETCH_TIMEOUT, allow_redirects=True, stream=True)
            raw = r.raw.read(config.MAX_PAGE_BYTES, decode_content=True)
            html = raw.decode(r.encoding or "utf-8", errors="replace")
        except (requests.RequestException, urllib3.exceptions.HTTPError, OSError, LookupError) as e:
            # the body is read from the raw stream, so a stall or a bad charset arrives as a lower-level error
            msg = str(e)
            reason = "network_blocked" if "403" in msg and "proxy" in msg.lower() else "network_error"
            return Page(url, False, reason=reason)
        page = Page(url, r.status_code == 200, r.status_code, "", html, r.url)
        if r.status_code != 200:
            page.reason = f"http_{r.status_code}"
            if r.status_code in (403, 503) and ("cf-chl" in html or "Just a moment" in html):
                page.reason = "bot_challenge"
            page.ok = False
            return page
        ctype = r.headers.get("Content-Type", "")
        if "html" not in ctype and "xml" not in ctype and "json" not in ctype:
            page.ok, page.reason = False, f"not_html:{ctype.split(';')[0]}"
        return page

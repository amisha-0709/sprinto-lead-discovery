"""Rubric 1 (qualifying): find B2B software companies that raised a Series A-C round recently.
Sources: funding-news RSS feeds (config.FEEDS). The model reads headlines;
code applies the rubric. Domains come from the article's own outbound link when we can read the
article, otherwise from a model guess that must be confirmed by the company's homepage."""
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from . import config
from .clean import clean_html, squash
from .llm import LLMError

TRIAGE_SYSTEM = (
    "You classify startup funding headlines for a B2B sales team. Reply with JSON only. "
    "Do not guess facts that are not in the headline, except b2b_software, which you may judge from "
    "the headline wording and your general knowledge of the company."
)

NOT_COMPANY_HOSTS = ("twitter.com", "x.com", "linkedin.com", "facebook.com", "crunchbase.com", "youtube.com",
                     "techcrunch.com", "crunchbase.com", "bit.ly", "instagram.com", "github.com", "medium.com", "apple.com",
                     "google.com", "wikipedia.org", "bloomberg.com", "reuters.com", "wsj.com")


def read_feeds(fetcher, days: int) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    items, seen = [], set()
    for feed, url in config.FEEDS.items():
        for n in range(1, config.MAX_FEED_PAGES + 1):
            page_items = _feed_page(fetcher, url if n == 1 else f"{url}?paged={n}")
            fresh = 0
            for it in page_items:
                fresh += _add_item(it, feed, since, items, seen)
            if not page_items or not fresh:   # past the news window, or no more pages
                break
    return items


def _feed_page(fetcher, url: str) -> list:
    page = fetcher.get(url)
    if not page.ok:
        return []
    try:
        return list(ET.fromstring(page.html.encode()).iter("item"))
    except ET.ParseError:
        return []


def _add_item(it, feed: str, since, items: list, seen: set) -> int:
    """Append one RSS item if it is new and inside the window; return 1 if it was inside the window."""
    title = squash(it.findtext("title") or "")
    try:
        date = parsedate_to_datetime(it.findtext("pubDate"))
    except (TypeError, ValueError):
        date = None
    if date and date < since:
        return 0
    key = re.sub(r"\W+", " ", title.lower()).strip()
    if title and key not in seen:
        seen.add(key)
        summary = squash(BeautifulSoup(it.findtext("description") or "", "html.parser").get_text(" "))[:300]
        items.append({"headline": title, "summary": summary, "url": it.findtext("link"), "source": feed,
                      "date": date.isoformat() if date else None, "feed": feed})
    return 1


def update_pool(pool_path, fresh: list[dict], days: int) -> list[dict]:
    """RSS keeps only the newest ~20 items, so a daily `discover` run banks headlines into a pool
    and the Monday run reads the whole window from it."""
    import json
    pool = json.loads(pool_path.read_text()) if pool_path.exists() else []
    seen = {re.sub(r"\W+", " ", p["headline"].lower()).strip() for p in pool}
    pool += [f for f in fresh if re.sub(r"\W+", " ", f["headline"].lower()).strip() not in seen]
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    pool = [p for p in pool if (p.get("date") or since) >= since]
    pool_path.parent.mkdir(parents=True, exist_ok=True)
    pool_path.write_text(json.dumps(pool, indent=1))
    return pool


def triage(items: list[dict], llm) -> list[dict]:
    out = []
    for i in range(0, len(items), 40):
        batch = items[i:i + 40]
        lines = "\n".join(f"{n}. {it['headline']} -- {it['summary']}" for n, it in enumerate(batch))
        prompt = (
            "For each numbered headline (with its summary after --) return an object with keys: n, is_funding_round (true if a single company "
            "announces it raised money), company (the company that raised, as written), round (one of 'pre-seed', "
            "'seed', 'pre-series a', 'series a', 'series b', 'series c', 'series d+', 'other', 'unknown'), amount "
            "(as written or null), b2b_software (true if the company sells software or SaaS to businesses, false "
            "if consumer, hardware, biotech, fund, or a non-software business; null if you cannot tell), what "
            "(under 12 words: what the company sells). Return a JSON list.\n\n" + lines
        )
        try:
            res = llm.json(prompt, TRIAGE_SYSTEM, model=config.MODEL_FAST, max_tokens=4000)
        except LLMError as e:
            print(f"triage batch {i // 40 + 1} failed: {e}", flush=True)
            continue
        if isinstance(res, dict):   # the model sometimes wraps the list: {"results": [...]}
            res = next((v for v in res.values() if isinstance(v, list)), [])
        if not res:
            print(f"triage batch {i // 40 + 1}: model returned no rows", flush=True)
        for r in res if isinstance(res, list) else []:
            if not isinstance(r, dict):
                continue
            try:
                n = int(r.get("n"))
            except (TypeError, ValueError):
                continue
            if 0 <= n < len(batch):
                out.append({**batch[n], **{k: r.get(k) for k in
                                           ("is_funding_round", "company", "round", "amount", "b2b_software", "what")}})
    return out


def fill_rounds(rows: list[dict], fetcher, llm) -> int:
    """Headlines often say only "raises $90M". For funding rows whose round is unknown, read the
    article (the start is enough) and let the model name the round and judge B2B from the text."""
    todo = [r for r in rows if r.get("is_funding_round") and r.get("company") and r.get("b2b_software") is not False
            and str(r.get("round") or "unknown").lower() in ("unknown", "other", "")][:config.MAX_ROUND_LOOKUPS]
    filled = 0
    for r in todo:
        page = fetcher.get(r["url"]) if r.get("url") else None
        if not page or not page.ok:
            continue
        text = clean_html(page.html, r["url"]).text[:4000]
        try:
            res = llm.json(
                f"Company: {r['company']}\nArticle start:\n{text}\n\nReturn JSON with keys: round (one of 'pre-seed', "
                "'seed', 'pre-series a', 'series a', 'series b', 'series c', 'series d+', 'other', 'unknown'; use "
                "'unknown' unless the article states the round), b2b_software (true, false or null, as in the headline task), "
                "what (under 12 words: what the company sells).",
                TRIAGE_SYSTEM, model=config.MODEL_FAST, max_tokens=300)
        except LLMError:
            continue
        if not isinstance(res, dict):
            continue
        rnd = str(res.get("round") or "unknown").lower()
        if rnd != "unknown":
            r["round"], r["round_source"] = rnd, "funding article"
            filled += 1
        if res.get("b2b_software") is not None:
            r["b2b_software"] = res["b2b_software"]
        r["what"] = res.get("what") or r.get("what")
    return filled


def rubric1(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Keep Series A-C B2B software rounds, one row per company, most recent first."""
    kept, dropped, by_company = [], [], {}
    for r in rows:
        rnd = str(r.get("round") or "").lower()
        why = None
        if not r.get("is_funding_round") or not r.get("company"):
            why = "not a funding round"
        elif rnd not in config.ALLOWED_ROUNDS:
            why = f"round outside Series A-C ({rnd or 'unknown'})"
        elif r.get("b2b_software") is not True:
            why = "not B2B software" if r.get("b2b_software") is False else "B2B software unclear"
        if why:
            dropped.append({**r, "rubric1_drop": why})
            continue
        key = re.sub(r"[^a-z0-9]", "", r["company"].lower())
        best = by_company.get(key)
        if not best or (r.get("date") or "") > (best.get("date") or ""):
            by_company[key] = r
    kept = sorted(by_company.values(), key=lambda r: r.get("date") or "", reverse=True)
    return kept, dropped


def name_tokens(company: str) -> list[str]:
    toks = [t for t in re.split(r"[^a-z0-9]+", company.lower()) if len(t) >= 3 and t not in ("the", "inc", "labs", "ai")]
    return toks or [re.sub(r"[^a-z0-9]", "", company.lower())]


def registrable(host: str) -> str:
    host = host.lower().split(":")[0].removeprefix("www.")
    parts = host.split(".")
    if len(parts) > 2 and parts[-2] in ("co", "com", "net", "org") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def news_sites() -> set[str]:
    """The feeds' own domains: never a company's website, even when an article links the company's name to its tag page."""
    return {registrable(urlparse(u).netloc) for u in config.FEEDS.values()}


def from_article(row: dict, fetcher) -> tuple[str | None, str]:
    """Read the funding article: the company's own link gives the domain, and the text names people."""
    page = fetcher.get(row["url"])
    if not page.ok:
        return None, ""
    soup = BeautifulSoup(page.html, "html.parser")
    body = soup.select_one("div.entry-content, .wp-block-post-content, .td-post-content, .post-content, article") or soup
    text = squash(body.get_text(" ", strip=True))[:8000]
    toks = name_tokens(row["company"])
    for a in body.find_all("a", href=True):
        host = urlparse(a["href"]).netloc.lower()
        if not host or any(h in host for h in NOT_COMPANY_HOSTS):
            continue
        dom = registrable(host)
        if dom in news_sites():
            continue
        label = dom.split(".")[0]
        anchor = a.get_text(" ", strip=True).lower()
        if any(t in label for t in toks) or any(t in anchor for t in toks):
            return dom, text
    return None, text


def guess_domain(row: dict, llm) -> list[str]:
    res = llm.json(
        f"Company: {row['company']}\nWhat it does: {row.get('what')}\nHeadline: {row['headline']}\n"
        'Give up to 3 candidate official website domains for this company, most likely first, as '
        '{"domains": ["example.com"]}. Use {"domains": []} if you do not know.',
        "You suggest company website domains. Reply with JSON only.", model=config.MODEL_FAST, max_tokens=200)
    doms = res.get("domains", []) if isinstance(res, dict) else []
    return [registrable(d.replace("https://", "").replace("http://", "").split("/")[0]) for d in doms if d][:3]


def confirm_domain(domain: str, company: str, fetcher) -> bool:
    """A guessed domain counts only if its homepage names the company."""
    page = fetcher.get(f"https://{domain}/")
    if not page.ok:
        return False
    c = clean_html(page.html, f"https://{domain}/")
    hay = (c.title + " " + c.text[:3000]).lower()
    short = [t for t in re.split(r"[^a-z0-9]+", company.lower()) if len(t) == 2 and t not in ("ai", "co", "io", "bv", "ag", "sa", "ab", "as", "oy", "by", "of")]
    return all(t in hay for t in name_tokens(company)[:2]) and all(re.search(rf"\b{t}\b", hay) for t in short)   # "Orbit HR" is not Orbit Coffee


def resolve(row: dict, fetcher, llm) -> dict:
    domain, article, how = None, "", None
    if row.get("url"):
        domain, article = from_article(row, fetcher)
        how = "linked from the funding article" if domain else None
    if not domain:
        try:
            cands = guess_domain(row, llm)
        except LLMError:
            cands = []
        for cand in cands:
            if cand not in news_sites() and confirm_domain(cand, row["company"], fetcher):
                domain, how = cand, "model guess, confirmed by the homepage naming the company"
                break
    return {"company": row["company"], "domain": domain, "domain_source": how,
            "news": {"headline": row["headline"], "url": row["url"], "source": row["source"], "date": row.get("date"),
                     "round": row.get("round"), "amount": row.get("amount"), "what": row.get("what"),
                     "feed": row["feed"]},
            "article_text": article}

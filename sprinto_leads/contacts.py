"""Rubric 3: the decision-maker ladder, from public company pages and the funding article only.
No LinkedIn. Titles map to rungs in code; anyone below the ladder is never picked."""
import re

from . import config
from .clean import ascii_fold, clean_html, norm, quote_in, same_site

LADDER = [
    (1, "Security / Compliance owner", re.compile(
        r"\b(ciso|chief (information )?security officer|chief compliance officer|chief trust officer|"
        r"(head|vp|vice president|director|lead) (of )?(information )?(security|compliance|grc|trust|risk)|"
        r"compliance (lead|manager|officer)|security (lead|officer))\b", re.I)),
    (2, "IT / Infrastructure owner", re.compile(
        r"\b(head of (it|infrastructure|platform)|it director|director of (it|infrastructure|platform)|"
        r"vp,? (of )?(it|infrastructure))\b", re.I)),
    (3, "Technical decision-maker", re.compile(
        r"\b(cto|chief technology officer|vp,? (of )?engineering|vice president,? (of )?engineering|"
        r"head of engineering|svp,? engineering|chief architect)\b", re.I)),
    (4, "Founder / CEO", re.compile(r"\b(co-?founder|founder|ceo|chief executive( officer)?)\b", re.I)),
]

SYSTEM = ("You list people named on a company web page or news article, with their job titles, for B2B "
          "research. Only people who work at the named company. Copy a verbatim quote that contains the "
          "person's name. Reply with JSON only.")


def rung_of(title: str) -> tuple[int, str] | None:
    for n, label, rx in LADDER:
        if rx.search(title or ""):
            return n, label
    return None


def people_from(text: str, company: str, url: str, llm) -> list[dict]:
    if not text.strip():
        return []
    res = llm.json(
        f"Company: {company}\nSource: {url}\n\nList people who work at {company} as "
        '{"people": [{"name": "...", "title": "...", "quote": "..."}]}. Empty list if none.\n\nTEXT:\n'
        + text[: config.PAGE_TEXT_CHARS], SYSTEM, model=config.MODEL_SMART, max_tokens=1500)
    out = []
    for p in (res.get("people", []) if isinstance(res, dict) else []):
        name, title, quote = str(p.get("name") or ""), str(p.get("title") or ""), str(p.get("quote") or "")
        if len(name.split()) < 2 or not quote_in(quote, text) or norm(name.split()[0]) not in norm(quote):
            continue  # need a full name, and the quote has to be real
        r = rung_of(title)
        out.append({"name": name, "title": title, "quote": quote, "source_url": url,
                    "rung": r[0] if r else None, "rung_label": r[1] if r else "below the ladder"})
    return out


def pick(people: list[dict], headcount: int | None) -> tuple[dict | None, list, bool]:
    early = headcount is not None and headcount < config.EARLY_STAGE_HEADCOUNT
    order = [3, 4, 1, 2] if early else [1, 2, 3, 4]
    on_ladder = [p for p in people if p["rung"]]
    uniq = {}
    for p in on_ladder:
        uniq.setdefault(norm(p["name"]), p)
    ranked = sorted(uniq.values(), key=lambda p: order.index(p["rung"]))
    return (ranked[0] if ranked else None), ranked[1:4], early


EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ROLE_INBOXES = ("security", "compliance", "trust", "privacy", "legal", "sales", "hello", "contact", "info")


def find_contact(lead: dict, fetcher, llm) -> dict:
    domain, company = lead["domain"], lead["company"]
    headcount = (lead["fields"].get("headcount") or {}).get("value")
    people, emails, used, pages = [], set(lead.get("site_emails") or []), 0, []

    article = lead.get("article_text") or ""
    if article:
        people += people_from(article, company, lead["news"]["url"], llm)

    def best_rung():
        b, _, _ = pick(people, headcount)
        return b["rung"] if b else None

    target = 3 if (headcount or 999) < config.EARLY_STAGE_HEADCOUNT else 1
    links = []
    home = fetcher.get(f"https://{domain}/")
    if home.ok:
        c = clean_html(home.html, home.final_url or f"https://{domain}/")
        links = c.links
        emails |= set(EMAIL_RX.findall(home.html))
    words = ("team", "leadership", "people", "founders", "about", "company")
    cands = [u for u, text in links if same_site(u, domain)
             and any(w in (u.lower().rstrip("/").rsplit("/", 1)[-1] + " " + text.lower()) for w in words)]
    cands.sort(key=lambda u: next((i for i, w in enumerate(words) if w in u.lower()), 99))
    if not cands:
        cands = [f"https://{domain}{p}" for p in ("/team", "/about")]
    for url in dict.fromkeys(cands):
        if used >= config.MAX_CONTACT_FETCHES or best_rung() == target:
            break
        if not same_site(url, domain):
            continue
        page = fetcher.get(url)
        used += 1
        pages.append({"url": url, "ok": page.ok, "reason": page.reason})
        if not page.ok:
            continue
        c = clean_html(page.html, page.final_url or url)
        emails |= set(EMAIL_RX.findall(page.html))
        people += people_from(c.text, company, url, llm)

    best, alternates, early = pick(people, headcount)
    site_emails = sorted({e.lower() for e in emails if e.lower().endswith("@" + domain)})
    return {
        "contact": best, "alternates": alternates, "early_stage_rule": early,
        "people_seen": len(people), "contact_fetches": used, "contact_pages": pages,
        "email": email_for(best, site_emails, domain, people) if best else role_inbox(site_emails),
        "needs_human": best is None,
    }


def parts(name: str):
    bits = [re.sub(r"[^a-z]", "", b) for b in ascii_fold(name).lower().split()]
    bits = [b for b in bits if b and b not in ("dr", "mr", "ms", "mrs", "prof")]
    return (bits[0], bits[-1]) if bits else ("", "")


PATTERNS = {
    "first": lambda f, l: f, "first.last": lambda f, l: f"{f}.{l}", "firstlast": lambda f, l: f + l,
    "flast": lambda f, l: f[0] + l, "f.last": lambda f, l: f"{f[0]}.{l}", "first_last": lambda f, l: f"{f}_{l}",
    "last": lambda f, l: l,
}


NOT_FOUND = {"address": None, "confidence": "none", "method": "no address found: look it up by hand", "alternatives": []}


def without_guess(lead: dict) -> dict:
    """Runs saved before 23 Dec 2026 could hold an address guessed from the person's name: it is not shown or used."""
    e = lead.get("email") or {}
    return {**lead, "email": dict(NOT_FOUND)} if str(e.get("method") or "").startswith("unverified guess") else lead


def email_for(person: dict, site_emails: list, domain: str, people: list) -> dict:
    f, l = parts(person["name"])
    if not f or not l:
        return role_inbox(site_emails)
    for e in site_emails:
        local = e.split("@")[0]
        if local in {fn(f, l) for fn in PATTERNS.values()}:
            return {"address": e, "confidence": "high", "method": "found on the company's site", "alternatives": []}
    # learn the pattern from any other named person whose address is on the site
    for p in people:
        pf, pl = parts(p["name"])
        for e in site_emails:
            local = e.split("@")[0]
            for pat, fn in PATTERNS.items():
                if local == fn(pf, pl) and pat != "last":
                    return {"address": f"{PATTERNS[pat](f, l)}@{domain}", "confidence": "medium",
                            "method": f"pattern '{pat}' learned from {e} on the site", "alternatives": []}
    return {**NOT_FOUND, "role_inbox": role_inbox(site_emails).get("address")}      # never made up from the name


def role_inbox(site_emails: list) -> dict:
    for want in ROLE_INBOXES:
        for e in site_emails:
            if e.split("@")[0] == want:
                return {"address": e, "confidence": "role inbox", "method": "shared inbox published on the site",
                        "alternatives": []}
    return {"address": None, "confidence": "none", "method": "no person on the ladder and no shared inbox found",
            "alternatives": []}

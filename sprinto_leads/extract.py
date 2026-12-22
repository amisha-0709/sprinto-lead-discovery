"""The AI box: read one cleaned page and fill named fields, each with a verbatim quote.
Code then checks every quote against the page and drops any field whose quote is not there."""
import json
import re

from . import config
from .clean import Clean, quote_in
from .evidence_map import FIELDS

SYSTEM = (
    "You extract facts from a company's public web page for B2B sales research. "
    "Only report what the page itself says. For every field you fill, copy a short verbatim quote "
    "(under 160 characters) from the page that proves it. If the page does not say it, use null. "
    "Never guess. Reply with JSON only."
)


def extract_fields(llm, page_type: str, url: str, page: Clean, wanted: list[str], company: str) -> tuple[dict, list]:
    spec = {k: FIELDS[k] for k in wanted}
    body = f"TITLE: {page.title}\nMAIN TEXT: {page.text[:config.PAGE_TEXT_CHARS]}\nFOOTER: {page.footer[:3000]}"
    prompt = (
        f"Company: {company}\nPage type: {page_type}\nURL: {url}\n\n"
        f"Fields to fill (key: meaning):\n{json.dumps(spec, indent=1)}\n\n"
        'Return {"<field>": {"value": <value or null>, "quote": "<verbatim text from the page>"}} for every field.\n\n'
        f"PAGE:\n{body}"
    )
    raw = llm.json(prompt, SYSTEM, model=config.MODEL_SMART, max_tokens=1800)
    return validate(raw if isinstance(raw, dict) else {}, wanted, page, url, page_type)


def validate(raw: dict, wanted: list, page: Clean, url: str, page_type: str) -> tuple[dict, list]:
    kept, rejected = {}, []
    for key in wanted:
        item = raw.get(key)
        if not isinstance(item, dict):
            continue
        value, quote = item.get("value"), str(item.get("quote") or "")
        if value in (None, "", [], False) and key not in ("sells_to_business", "enterprise_tier"):
            continue
        if value is None:
            continue
        if not quote_in(quote, page.title, page.text, page.footer):
            rejected.append({"field": key, "value": value, "quote": quote, "url": url, "why": "quote not on page"})
            continue
        if key in ("open_roles", "headcount"):
            value = to_int(value)
            if value is None:
                continue
        if key == "certifications":
            value = certs(value, quote)
            if not value:
                rejected.append({"field": key, "value": item.get("value"), "quote": quote, "url": url,
                                 "why": "quote does not name a certification"})
                continue
        elif key in LIST_FIELDS:
            value = [str(v) for v in (value if isinstance(value, list) else [value]) if v not in (None, "")]
            if not value:
                continue
        kept[key] = {"value": value, "quote": quote, "url": url, "page": page_type}
    return kept, rejected


LIST_FIELDS = {"enterprise_customers", "security_features", "compliance_roles", "regulated_buyers", "cloud_stack"}
ISO = r"iso(?: ?/ ?iec)?[ /-]?"
CERT_RE = re.compile(rf"\bsoc[ \-\u2010\u2011]?[123](?!\d)|aicpa soc|{ISO}(?:27001|27701|42001)|hipaa|pci[ -]?dss|gdpr|fedramp|hitrust", re.I)
# Certifications an outside auditor grants. Companies show these as a bare badge ("SOC 2 Type II"), so naming one
# as their own is the claim. GDPR and HIPAA are laws, not certificates: those still need a held-status word.
AUDITED = [re.compile(p, re.I) for p in (r"\bsoc[ \-\u2010\u2011]?[123](?!\d)|aicpa soc", ISO + r"27001", ISO + r"27701", ISO + r"42001",
                                         r"pci[ -]?dss", r"fedramp", r"hitrust")]
NOT_OWN_RE = re.compile(r"\b(help(s|ing)?|automat\w+|read(y|iness)|roadmap|checklist|requirements?|your (soc|iso|pci)|"
                        r"get(ting)? (soc|iso|pci|certified|compliant))\b", re.I)
HELD_RE = re.compile(r"\b(certified|compliant|attested|audited|accredited|achieved|holds?|type (ii|2) report)\b", re.I)
PURSUING_RE = re.compile(r"in progress|underway|pursuing|working (towards|toward|on)|expected|planned|preparing", re.I)


def certs(value, quote: str) -> list[dict]:
    """Keep only certifications the quote really names. 'certified' must be backed by a held-status word, or be
    an audited certification shown as a badge; 'in progress' wording always downgrades it."""
    if not CERT_RE.search(quote or ""):
        return []
    items = value if isinstance(value, list) else [value]
    out = []
    for c in items:
        if isinstance(c, str):
            c = {"name": c, "status": "mentioned"}
        if not isinstance(c, dict) or not c.get("name"):
            continue
        status = str(c.get("status") or "mentioned").lower()
        if status in ("certified", "mentioned"):
            if PURSUING_RE.search(quote):
                status = "in_progress" if status == "certified" else status
            elif badge(str(c["name"]), quote):
                status = "certified"
            elif status == "certified" and not HELD_RE.search(quote):
                status = "mentioned"
        out.append({"name": str(c["name"]), "status": status})
    return out


def badge(name: str, quote: str) -> bool:
    """The quote shows this audited certification as the company's own, not as something it helps customers get."""
    return not NOT_OWN_RE.search(quote) and any(rx.search(name) and rx.search(quote) for rx in AUDITED)


def to_int(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    m = re.search(r"\d[\d,]*", str(v))
    return int(m.group().replace(",", "")) if m else None

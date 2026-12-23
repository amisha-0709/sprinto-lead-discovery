"""Act: write a first email the Growth Lead would put her name on, from verified facts only.
Fixed rules come first; lessons learned from her edits go in a separate section and never
override them. Nothing is ever sent from here: drafts wait for her review."""
import re
from datetime import datetime, timezone

from . import config
from .clean import ascii_fold
from .safety import blank

FIXED_RULES = """Fixed rules (never break these):
1. Open with one specific, verifiable fact about this company from the FACTS list. No generic praise, no "I hope this finds you well".
   State the fact and end the sentence there. Never add what it "suggests", "means", "shows" or "signals" about them.
2. Connect that fact to a compliance consequence (enterprise security reviews, SOC 2 / ISO 27001 / GDPR readiness) before naming Sprinto. Nobody has told you what happens
   inside their company, so say it about companies like theirs, or as your own belief ("I believe..."). Never state or suggest that
   their deals, sales cycle, team or workload are already affected.
3. Mention Sprinto once, in one sentence: Sprinto automates compliance certification (SOC 2, ISO 27001, GDPR) for SaaS companies.
   Add no other benefit or claim about it ("so that evidence stays current"), unless the wording comes from the Growth Lead's own edits below.
4. End with one short ask (under 15 words) for a 30-minute intro call. No calendar links.
5. 70-120 words in the body. Plain text. No bullet points, no exclamation marks.
6. Use only facts from the FACTS list. Never invent customers, numbers, deadlines or claims about Sprinto.
7. Address the person by first name.
8. The subject follows the same rules: a fact or a neutral topic, never a claim about what is going on inside their company.
   It always contains the company's name, exactly as written under COMPANY.
9. Never leave a blank or a placeholder such as [Company Name]."""

SYSTEM = ("You write first-touch B2B emails for Sprinto's Growth Lead. They will be reviewed and edited by "
          "them before anything is sent. Reply with JSON only.")


def facts_for(lead: dict) -> list[dict]:
    """The verified, quotable facts a draft may use."""
    out = []
    n = lead.get("news") or {}
    if n.get("headline"):
        out.append({"key": "funding", "fact": f"{n['headline']} ({(n.get('date') or '')[:10]})",
                    "terms": [t for t in (n.get("amount"), (n.get("round") or "").title(), "raised", "funding") if t]})
    for key, f in (lead.get("fields") or {}).items():
        if key in ("sells_to_business", "funding_stage", "headcount"):
            continue
        v = f.get("value")
        if v in (None, False, [], ""):
            continue
        if key == "certifications":
            terms = [c["name"] for c in v if isinstance(c, dict)]
            text = ", ".join(f"{c['name']} ({c['status'].replace('_', ' ')})" for c in v if isinstance(c, dict))
        elif isinstance(v, list):
            terms, text = [str(x) for x in v], ", ".join(map(str, v))
        elif v is True:
            terms, text = [{"enterprise_tier": "enterprise"}.get(key, key.replace("_", " "))], f'"{f.get("quote")}"'
        else:
            terms, text = [str(v)], str(v)
        out.append({"key": key, "fact": f"{key.replace('_', ' ')}: {text} (source quote: \"{f.get('quote', '')[:140]}\")",
                    "terms": terms})
    return out


def personalization(body: str, facts: list[dict]) -> dict:
    """Share of the target number of verified company facts that the email actually uses.
    A fact counts when one of its terms appears in the email as a whole word or phrase."""
    hay = " " + re.sub(r"[^a-z0-9]+", " ", ascii_fold(body).lower()) + " "
    used = []
    for f in facts:
        for t in f["terms"]:
            tt = " " + re.sub(r"[^a-z0-9]+", " ", ascii_fold(str(t)).lower()).strip() + " "
            if len(tt.strip()) >= 2 and tt in hay:
                used.append(f["key"])
                break
    score = min(100, round(100 * len(used) / config.PERSONAL_FACTS_TARGET))
    return {"score": score, "facts_used": used}


def lessons_block(lessons: list[dict], examples: list[dict]) -> str:
    if not lessons and not examples:
        return ""
    lines = ["Learned from the Growth Lead's past edits (apply them; the fixed rules above still win):"]
    lines += [f"- {l['rule']}" for l in lessons]
    for ex in examples:
        lines.append(f"\nExample of their edit ({ex['company']}):\nBEFORE:\n{ex['before']['body'][:700]}\n"
                     f"AFTER (what they approved):\n{ex['after']['body'][:700]}")
    return "\n".join(lines)


def name_in_subject(subject: str, company: str) -> str:
    """The company's name is always in the subject, whatever the model wrote."""
    if company.lower() in subject.lower():
        return subject
    first = company.split()[0]
    if len(first) >= 4 and re.search(rf"\b{re.escape(first)}\b", subject, re.I):     # "Kestrel's round" -> "Kestrel Logistics' round"
        return re.sub(rf"\b{re.escape(first)}\b", lambda m: company, subject, count=1, flags=re.I).replace("s's ", "s' ", 1)
    return f"{company}: {subject}" if subject else company


def write_draft(lead: dict, llm, lessons: list[dict], examples: list[dict], lessons_version: int) -> dict:
    c = lead.get("contact") or {}
    facts = facts_for(lead)
    prompt = (
        f"{FIXED_RULES}\n\n{lessons_block(lessons, examples)}\n\n"
        f"COMPANY: {lead['company']} ({lead.get('domain')})\n"
        f"RECIPIENT: {c.get('name')}, {c.get('title')}\n"
        f"WHY THEY FIT: ICP score {(lead.get('score') or {}).get('total')}/100\n"
        "FACTS (the only facts you may use):\n" + "\n".join(f"- {f['fact']}" for f in facts) +
        '\n\nReturn {"subject": "...", "body": "..."}. Sign off as "Growth Lead, Sprinto" with no name.'
    )
    left = ""
    for _ in range(2):                             # one more try when it left a blank to fill in
        res = llm.json(prompt + (f"\n\nYour last version still held {left}. Write it without any placeholder." if left else ""),
                       SYSTEM, model=config.MODEL_SMART, max_tokens=900)
        subject, body = str(res.get("subject") or "").strip(), str(res.get("body") or "").strip()
        if not body:
            raise ValueError("model returned an empty draft")
        left = blank(f"{subject}\n{body}")
        if not left:
            break
    if left:
        raise ValueError(f"the draft still held a blank to fill in ({left})")
    subject = name_in_subject(subject, lead["company"])
    p = personalization(subject + " " + body, facts)
    return {"subject": subject, "body": body, "personalization": p["score"], "facts_used": p["facts_used"],
            "lessons_version": lessons_version, "lessons_applied": [l["id"] for l in lessons],
            "created": datetime.now(timezone.utc).isoformat(), "model": config.MODEL_SMART}

"""Checks on words, by code: blanks a template left behind, secrets pasted by mistake, and text that must never
be shown to the model as an example."""
import re

BLANK = re.compile(r"\[[A-Za-z][^\[\]\n]{1,60}\]|\{\{[^{}\n]{0,60}\}\}|\{[A-Za-z_ ]{2,30}\}"
                   r"|<\s*(?:insert|your|first|last|full|company|contact|name|hook|title|placeholder)\b[^<>\n]{0,40}>", re.I)
SECRET = re.compile(
    r"\b(?:sk-[\w-]{16,}|AIza[\w-]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_\w{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}|hf_\w{20,}"
    r"|pat-[a-z0-9]{2,4}-[\w-]{20,}|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,})"
    r"|\b(?:password|passwd|pwd|passcode|api[ _-]?key|secret key|access token)\s*(?:[:=]\s*\S{4,}|is\s+(?=\S*\d)\S{6,})", re.I)
PHONE = re.compile(r"(?<![\w.$€£₹-])\+?\(?\d(?:[\s().-]{0,2}\d){9,14}(?![\w-])")
ORDERS = re.compile(r"\b(?:ignore|disregard|forget)\s+(?:(?:all|any|the|your|my|our|previous|prior|above|earlier)\s+)*(?:instructions?|rules|prompts?)\b"
                    r"|\bsystem prompt\b|\b\d{1,3}\s?%\s?(?:off|discount)\b", re.I)


def blank(text: str) -> str:
    """The first placeholder nobody filled in ("[Company Name]"), or ""."""
    m = BLANK.search(text or "")
    return m.group() if m else ""


def check_email(subject: str, body: str):
    """Raises if an email must not go out as written."""
    left = blank(f"{subject}\n{body}")
    if left:
        raise ValueError(f"fill in {left} first")
    if SECRET.search(f"{subject}\n{body}"):
        raise ValueError("this email holds a key or a password: take it out first")


def scrub(x):
    """The same text (or a record holding text) without keys, passwords and phone numbers."""
    if isinstance(x, str):
        return PHONE.sub("[phone removed]", SECRET.sub("[secret removed]", x))
    if isinstance(x, dict):
        return {k: scrub(v) for k, v in x.items()}
    return x


def poisoned(text: str) -> bool:
    """Not fit to be an example: an unfilled blank, something scrubbed, or words that give the model orders."""
    return bool(blank(text) or ORDERS.search(text or ""))

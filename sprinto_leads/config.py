"""Every limit and threshold the agent obeys, in one place, so it can be defended and changed."""
import os

# --- LLM ----------------------------------------------------------------------
# Three routes: the Claude API (Anthropic SDK), Gemini (Google's Gemini API) or OpenRouter.
# Default: Claude when ANTHROPIC_API_KEY is set, Gemini when GEMINI_API_KEY is set, else OpenRouter.
# LEADS_LLM_PROVIDER=anthropic|gemini|openrouter, or the --llm flag, forces a route.
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()   # .strip(): a pasted key often ends in a newline
# Gemini: the key comes from GEMINI_API_KEY, or from a network secret on
# generativelanguage.googleapis.com (header x-goog-api-key) that the proxy puts in place of this dummy.
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip() or "set-by-proxy"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip() or "set-by-proxy"


def redact(text: str) -> str:
    """Remove any configured key from a message before it is logged or stored (errors can echo headers)."""
    for key in (ANTHROPIC_KEY, GEMINI_KEY, OPENROUTER_KEY, os.environ.get("HUNTER_API_KEY", "").strip(),
                os.environ.get("HUBSPOT_TOKEN", "").strip()):
        if key and key != "set-by-proxy" and len(key) >= 8:
            text = text.replace(key, "[key redacted]")
    return text


DEFAULT_MODELS = {
    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-5"),
    "gemini": ("gemini-2.5-flash", "gemini-2.5-pro"),
    "openrouter": ("anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5.5"),
}


def set_provider(name: str):
    """Pick the LLM route and its two models (LEADS_MODEL_FAST / LEADS_MODEL_SMART override them)."""
    global PROVIDER, MODEL_FAST, MODEL_SMART
    if name not in DEFAULT_MODELS:
        raise ValueError(f"unknown LLM provider {name!r}; use one of {', '.join(DEFAULT_MODELS)}")
    PROVIDER = name
    MODEL_FAST = os.environ.get("LEADS_MODEL_FAST", DEFAULT_MODELS[name][0])   # headline triage, domain guesses
    MODEL_SMART = os.environ.get("LEADS_MODEL_SMART", DEFAULT_MODELS[name][1])  # extraction, drafting, lessons


set_provider(os.environ.get("LEADS_LLM_PROVIDER") or ("anthropic" if ANTHROPIC_KEY else
             "gemini" if GEMINI_KEY != "set-by-proxy" else "openrouter"))
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00), "claude-opus-5-5": (4.00, 20.00)}

# The circuit breaker: past either limit no model is called until the next day (UTC), and the Growth Lead is told.
MAX_USD_PER_DAY = float(os.environ.get("LEADS_MAX_USD_PER_DAY", "3"))
MAX_CALLS_PER_DAY = int(os.environ.get("LEADS_MAX_CALLS_PER_DAY", "4000"))

# --- Discovery (Rubric 1) -----------------------------------------------------
# RSS feeds of funding news. Google News RSS search is NOT used: its robots.txt disallows /rss/search
# for all bots (and names Claude's crawlers), and this agent respects robots.txt. FinSMEs is not used
# either: it answers bots with a 403 challenge, and a challenge is a barrier to respect, not to bypass.
# Same for TechFundingNews (Cloudflare challenge). Entrackr and Tech.eu have no usable funding feed.
# Inc42's robots.txt disallows query strings, so only its first page (the last day or two) is read.
FEEDS = {
    "techcrunch": "https://techcrunch.com/category/fundraising/feed/",
    "crunchbase_news": "https://news.crunchbase.com/feed/",
    "eu_startups": "https://www.eu-startups.com/category/fundin/feed/",   # European rounds, 10 per page
    "inc42": "https://inc42.com/feed/",                                     # Indian startup news
}
MAX_FEED_PAGES = 40          # WordPress feeds page with ?paged=N; read back until the news window ends
NEWS_WINDOW_DAYS = int(os.environ.get("LEADS_NEWS_WINDOW_DAYS", "30"))   # how far back to read news
FUNDED_RECENT_MONTHS = 18                                                 # Rubric 1 tie-breaker
MAX_ROUND_LOOKUPS = 80       # articles read to find a round the headline does not name
ALLOWED_ROUNDS = {"series a", "series b", "series c"}
MAX_COMPANIES = int(os.environ.get("LEADS_MAX_COMPANIES", "13"))          # shortlist: 12-13 a week

# --- Scraping loop (Evidence Map) ----------------------------------------------
MAX_RESEARCH_FETCHES = 4      # worst case: 4 fetches beyond the homepage
MAX_CONTACT_FETCHES = 3       # contact discovery gets its own, smaller budget
FETCH_TIMEOUT = 15
MAX_PAGE_BYTES = 2_000_000
PAGE_TEXT_CHARS = 14_000      # what the model sees per page, after cleaning
USER_AGENT = "Mozilla/5.0 (compatible; SprintoLeadResearch/0.1; public pages only)"

# --- Scoring (Rubric 2) ----------------------------------------------------------
QUALIFY_AT = 70
REVIEW_AT = 40

# Sprinto's ICP is 50-200 employees. Sizes on a website are rounded and often old, so a company just outside
# the band still counts; only one clearly outside it is ruled out. An unstated size is flagged, never a reason to drop.
ICP_EMPLOYEES = (50, 200)
ICP_EMPLOYEES_NEAR = (40, 250)

# --- Contact (Rubric 3) ----------------------------------------------------------
EARLY_STAGE_HEADCOUNT = 50

# --- Hunter.io (contact emails) -------------------------------------------------
HUNTER_DOMAIN_LIMIT = int(os.environ.get("LEADS_HUNTER_DOMAIN_LIMIT", "10"))  # Free plan caps domain search at 10
HUNTER_MAX_CALLS = int(os.environ.get("LEADS_HUNTER_MAX_CALLS", "26"))   # 2 per shortlisted company at most

# --- Drafts and the feedback loop -------------------------------------------------
LESSONS_IN_PROMPT = 5       # top lessons retrieved for each new draft (Session 3: top 5)
RETRIEVAL_FLOOR = 0.2       # a lesson scoring below this is not put in the prompt
EXAMPLES_IN_PROMPT = 2      # before/after examples applied to each new draft
MAX_LESSONS = 15            # memory cap; weakest lessons fall off
PERSONAL_FACTS_TARGET = 3   # a draft that uses 3+ verified facts about the company scores 100

# --- Sequence 2: schedule the call -------------------------------------------------
TIMEZONE = os.environ.get("LEADS_TIMEZONE", "Asia/Kolkata")
WORK_HOURS = os.environ.get("LEADS_WORK_HOURS", "10-18")          # local hours, start-end
MEETING_MINUTES = int(os.environ.get("LEADS_MEETING_MINUTES", "30"))
SILENCE_DAYS = int(os.environ.get("LEADS_SILENCE_DAYS", "3"))      # working days without a reply -> hand off
MAX_ROUNDS = 3                 # counter-proposals / maybes before a human takes over
SLOTS_TO_PROPOSE = 3
CALENDAR_RETRIES = 3           # check_calendar: transient failure -> retry 3 times, then escalate
CALENDLY_URL = "https://api.calendly.com"
CALENDLY_TOKEN = os.environ.get("CALENDLY_TOKEN", "").strip()      # personal access token; unset = working hours
CALENDLY_EVENT_TYPE = os.environ.get("CALENDLY_EVENT_TYPE", "").strip()   # event type URI; unset = first active

# --- Feedback store ---------------------------------------------------------------
# Postgres connection string (Supabase or Neon). Unset = data/feedback.json on disk.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

# Gmail (send approved emails and read the replies): a Google OAuth client, set on the host only
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
PUBLIC_URL = (os.environ.get("LEADS_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
GMAIL_POLL_SECONDS = max(5, int(os.environ.get("LEADS_GMAIL_POLL_SECONDS", "10")))   # every thread, follow-ups, bounces
GMAIL_FAST_SECONDS = max(1.0, float(os.environ.get("LEADS_GMAIL_FAST_SECONDS", "2")))   # threads active in the last hours
GMAIL_FAST_HOURS = 3
REPLY_WORKERS = 4          # replies answered at the same time (each prospect still in order)
FROM_NAME = os.environ.get("LEADS_FROM_NAME", "").strip()

# Sequence 2 on autopilot: the agent answers replies, books and follows up by itself (first email still approved)
# Demo Day: the dashboard opens with no login, and every email goes to one hard-coded inbox
PUBLIC = os.environ.get("LEADS_PUBLIC", "").strip().lower() in ("1", "true", "on", "yes")
DEMO_RECIPIENT = os.environ.get("LEADS_DEMO_RECIPIENT", "").strip().lower()
# A new word here clears all sent emails and conversations once, at the next start (fresh.py); on the host only
RESET_OUTREACH = os.environ.get("LEADS_RESET_OUTREACH", "2026-12-23" if os.environ.get("RENDER") else "").strip()
ALERT_EMAIL = os.environ.get("LEADS_ALERT_EMAIL", "").strip()     # hand-off alerts; default: the connected Gmail
# Sprinto's existing customers (domains): never sent cold outreach (Session 3's "pitching existing customers")
EXISTING_CUSTOMERS = {d.strip().lower().removeprefix("www.") for d in os.environ.get("LEADS_EXISTING_CUSTOMERS", "").split(",") if d.strip()}
HUBSPOT_TOKEN = os.environ.get("HUBSPOT_TOKEN", "").strip()   # a HubSpot service key: mirror outreach into the CRM

# Addresses (or @domains) you send test emails to; only their conversations can be reset from the dashboard.
TEST_EMAILS = [x.strip().lower() for x in os.environ.get("LEADS_TEST_EMAILS", "").split(",") if x.strip()]


def is_test_address(email: str) -> bool:
    e = (email or "").strip().lower()
    return bool(e) and any(e == t or (t.startswith("@") and e.endswith(t)) for t in TEST_EMAILS)


AUTOPILOT = os.environ.get("LEADS_AUTOPILOT", "1") not in ("0", "false", "off")   # default; the dashboard switch wins
MAX_AUTO_EMAILS = int(os.environ.get("LEADS_MAX_AUTO_EMAILS", "6"))     # per thread, then a person takes over
MAX_NUDGES = int(os.environ.get("LEADS_MAX_NUDGES", "2"))               # follow-ups after silence, then close
FOLLOW_UP_FROM = os.environ.get("LEADS_FOLLOW_UP_FROM", "2026-12-23")   # first emails sent before this day are never chased
LATER_DAYS = int(os.environ.get("LEADS_LATER_DAYS", "60"))              # "check back later" with no date given
BUFFER_MINUTES = int(os.environ.get("LEADS_BUFFER_MINUTES", "15"))       # never two calls back to back

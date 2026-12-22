# Design: the scraping loop and its evidence map

## Components map

| Box | What it is here |
|---|---|
| **Trigger** | Monday run (`run`); optional daily `discover` that banks headlines |
| **Input** | Funding-news RSS (TechCrunch fundraising, Crunchbase News), or a list of domains |
| **Context** | The three rubrics and the evidence map (`sprinto_leads/evidence_map.py`, `config.py`) |
| **Processing (code)** | Feed parsing, Rubric 1 filter, robots.txt, fetching, HTML cleaning, quote checks, "is this field filled?", scoring, ladder mapping, email patterns, fetch budget |
| **AI (judgment)** | Headline triage, reading a page into named fields, listing people and titles |
| **Output** | `data/leads.json`, `drafts.json`, `feedback.json` → dashboard: verdict, score, POC, email, draft, learning curve |
| **Human step** | Review band (40–69), every flag, unresolved websites, "nobody on the ladder", and approve / edit / reject on every draft. Nothing is sent. |
| **When it breaks** | Each fetch failure is recorded with a reason (404, robots, bot challenge, JavaScript-only page); one bad site never stops the run |

## The evidence map

The Session 2 map had three rows: pass/fail gates. Rubric 2 scores six signals, and none of them said
where its data lives, so the score would have been a guess. Rows 4–9 fill that gap.

| # | Question | Fact that settles it | Where it lives | Sufficient when (code) | Limit | If unanswered | Short-circuit |
|---|---|---|---|---|---|---|---|
| 1 | Already certified? | named certification or trust page | homepage footer, /trust, /security | a certification with status `certified` is quoted | 1 | treat as not certified, flag | **YES → disqualify, stop** |
| 2 | B2B SaaS? | product description naming a business buyer | homepage hero, /about, /product | `sells_to_business` filled | 1 | manual review | **NO → disqualify, stop** |
| 3 | Right stage? | funding stage, open roles, enterprise tier | funding news, /careers, /pricing | stage named, or 5+ roles, or enterprise tier | 2 | qualify at lower rank, flagged | — |
| 4 | Enterprise buyer pressure (25) | enterprise plan, enterprise logos, SSO/SAML/audit logs | /pricing, /customers, homepage | any of the three filled | 2 | 0 points | — |
| 5 | Active compliance intent (25) | compliance/GRC/security hiring, certification in progress | /careers, /trust | `compliance_roles` filled or a cert `in_progress` | 1 | 0 points | — |
| 6 | Growth momentum (15) | funded in the last 18 months, or 5+ open roles | funding news, /careers | date ≤ 18 months or roles ≥ 5 | 1 | 0 points | — |
| 7 | Certification gap (15) | no certification held | homepage, /trust | trust/security page read, none held | 1 | award, flagged unverified | — |
| 8 | Security-sensitive buyers (10) | fintech, health, government customers | /customers, homepage | `regulated_buyers` filled | 1 | 0 points | — |
| 9 | Cloud-native stack (10) | AWS / GCP / Azure / Kubernetes | /careers (job ads), homepage | `cloud_stack` filled | 1 | 0 points | — |

**Worst case:** 4 fetches beyond the homepage for research, 3 for contacts.
`/careers` is rung one for stage: one request answers rows 3, 5, 6 and 9.

**Two of three answered, one unknown?** Stage unknown → qualify at a lower rank, flagged.
B2B unknown → at most "review". Certification unknown → treated as not certified, flagged;
if the company runs a trust center that could not be read, it is at most "review".

## Decisions worth defending

- **"Enough" is decided in code, not by the model.** The model fills named fields; code checks whether
  they are filled. A model can be confident about an empty page; a field is either there or not.
- **Stop when the decision can't change.** Each signal is settled once earned or once every page that
  could earn it was read. If the worst case clears 70 or the best case can't reach 40, the loop stops,
  even with budget left.
- **Quotes or it didn't happen.** Every model claim carries a verbatim quote; code rejects any quote not
  found on the page. Rejections are shown, not hidden.
- **A guessed URL that 404s still costs a fetch.** Links the site shows come first; guessed paths are
  limited to each question's fetch limit.
- **Structured data before scraping.** Job boards on Greenhouse, Lever and Ashby are read through their
  public JSON; open roles are counted by code.
- **Barriers are respected.** Google News RSS search is not used (its robots.txt disallows it for bots
  and names Claude's crawlers); FinSMEs is not used (it serves bots a challenge). No LinkedIn.
- **Emails are never presented as verified when they are guesses.** Confidence and method are shown
  on every address.

## Known limits

- Two feeds give roughly 30 headlines a month, mostly larger rounds. Run `discover` daily to build
  the pool, and add more feeds in `config.FEEDS` (check each site's robots.txt first).
- When a funding article doesn't link to the company, the domain comes from a model guess that must be
  confirmed by the company's homepage naming it; otherwise the row is left for a human.
- Pages that need JavaScript to render are flagged, not read.
- No email verification service is wired in (no Hunter/Apollo key); there is no SMTP or MX check.

## The feedback loop (Session 3, Knowledge Base section 5)

| Step | Here |
|---|---|
| Act | `drafts.write_draft`: fixed rules + verified facts + learned lessons in a separate section |
| Signal | approve as-is / edit and approve / reject with reason (`review.Reviewer.review`) |
| Capture | exact before and after text, action, reason, ladder rung, round, draft and lessons version |
| Store | `data/feedback.json`: records and lessons (rule, part of the email, support count, source reviews) |
| Retrieve | top 6 lessons by support, plus 2 before/after examples (same ladder rung first, then most recent) |
| Apply | every unreviewed draft is rewritten after each review; the dashboard shows which lessons it used |

**Disagreement** = 0 for an unchanged approval, 100 for a rejection, otherwise word-level edit distance
between the AI draft and the approved text ÷ the longer of the two × 100. Saving with no changes counts as
an approval. **Personalization** = verified evidence facts the draft uses (term match in code) ÷ 3, capped at 100.
An unchanged approval adds support to the lessons that draft used.

Known limits: lessons are merged by the model, not embedded or deduplicated by similarity; retrieval is
a structured filter, not semantic search; the chart has one point per review, so it is noisy until a few
weeks of reviews accumulate.

# sprinto-lead-discovery

Lead discovery and outreach drafts for Sprinto's Growth Lead: find SaaS companies that just raised a
Series A–C round, decide from their public website whether they fit Sprinto's ICP, find the
decision-maker and their email (Hunter.io), and write a first email for her to review. Her edits
teach the next draft, and the dashboard shows it learning.

```
funding news ─► Rubric 1 ─► scraping loop (evidence map) ─► Rubric 2 score ─► Rubric 3 POC + Hunter.io email
            ─► AI draft ─► YOUR REVIEW (approve / edit / reject) ─► you send it from your own mail ─► lessons ─► better next draft
```

![dashboard](docs/dashboard.png)

## Run it

```bash
pip install -r requirements.txt
python -m sprinto_leads run            # discover, research, find POCs + emails, write drafts
python -m sprinto_leads serve          # dashboard + review queue: http://localhost:8000/dashboard/
```

Other commands:

```bash
python -m sprinto_leads discover                 # daily: bank today's funding headlines (RSS keeps only the newest)
python -m sprinto_leads run --domains acme.com,foo.io   # skip discovery: research a given list of websites
python -m sprinto_leads run --max 10 --days 14
python -m examples.make_demo                     # rebuild the fictional demo data
python -m pytest -q
```

Keys (or let a network proxy inject them):

| Service | Variable | Used for |
|---|---|---|
| Claude API (Anthropic) | `ANTHROPIC_API_KEY` | reading pages, drafting, learning from edits (used when set) |
| or Gemini (Google) | `GEMINI_API_KEY` (sent as `x-goog-api-key`) | the same, when no Anthropic key is set |
| or OpenRouter (Claude) | `OPENROUTER_API_KEY` | the same, when neither key is set |
| Hunter.io | `HUNTER_API_KEY` (sent as `X-API-KEY`) | POC emails: domain search, then email finder |

With the Claude API the models are `claude-haiku-5-5` (triage) and `claude-sonnet-5-5` (extraction,
drafts, lessons); Sonnet requests turn on the API's server-side fallback, so a safety decline is retried
on another model. With Gemini they are `gemini-2.5-flash` and `gemini-2.5-pro`; if your key is not
offered one of them, the newest Flash or Pro model it is offered is used instead.
`python -m sprinto_leads --llm gemini run` (or `LEADS_LLM_PROVIDER=anthropic|gemini|openrouter`) forces a route;
`LEADS_MODEL_FAST` / `LEADS_MODEL_SMART` change the models; `LEADS_MAX_COMPANIES` (default 13; 60 on Render) the
shortlist; `LEADS_HUNTER_MAX_CALLS` (default 26) caps Hunter credits per run. Hunter's free plan has
25 searches a month.

With no `data/leads.json`, the dashboard shows a read-only **demo**: fictional companies on `.test`
domains. The page reader, the drafter and four of the Growth Lead's edits are scripted there; the
scoring, review gate, disagreement score and learning store are the real code.

## Deploy (Render)

The repo ships a `Dockerfile` and a Render Blueprint (`render.yaml`): one web service with a 1 GB
persistent disk at `/data`. Real leads, drafts and review history live only on that disk; `data/` is
gitignored and `.dockerignore`d, so they never reach the repo or an image.

1. In Render: **New → Blueprint**, pick this repo, **Apply**.
2. Enter the three secrets it asks for: `LEADS_DASHBOARD_PASSWORD`, `OPENROUTER_API_KEY`, `HUNTER_API_KEY`.
3. Open the service URL and log in as `growth` with that password.

On a fresh disk the dashboard starts at once (showing the demo) and runs the pipeline in the background;
the real leads appear when the run finishes (`/data/first_run.log` has its output). To run again, open
the service's **Shell** and run `python -m sprinto_leads run`; the dashboard reloads on its own.

The login is HTTP Basic auth over Render's HTTPS. `serve` refuses to listen on anything but localhost
unless `LEADS_DASHBOARD_PASSWORD` is set (user name: `LEADS_DASHBOARD_USER`, default `growth`).
`/healthz` is the only path open without the login. `LEADS_FROM_NAME` and `LEADS_FROM_EMAIL` set the From line
on each draft; the To address can be edited before approving, and the edit is kept with the draft. The server never sends email itself.

## How a company gets onto the list

1. **Rubric 1, from the news.** Headlines from TechCrunch's fundraising feed, Crunchbase News, EU-Startups funding and Inc42 are
   triaged by a small model (who raised, which round, is it B2B software); plain code keeps only
   Series A–C B2B software, one row per company, most recent first.
2. **Website.** Taken from the company's own link in the funding article. If there is none, the model
   suggests domains and one counts only if its homepage names the company.
3. **The scraping loop** (`sprinto_leads/research.py`). Read the homepage, fill named fields, check in
   code what is still missing, and fetch only the next page that can answer it:
   trust/security → about/product → careers (or its Greenhouse / Lever / Ashby job-board JSON) →
   pricing → customers. It stops when:
   - a gate settles it: **already certified** or **not B2B** → disqualified, no more fetches. A SOC 2, ISO 27001, PCI DSS,
     FedRAMP or HITRUST badge on the company's own site counts as certified, even with no word like "certified" beside it.
     GDPR and HIPAA are laws, so a badge alone doesn't count. A trust center that gave no answer is flagged for a hand
     check, and the company can't be more than "review";
   - the score band can no longer change (the worst case already clears 70, or the best case can't reach 40);
   - the budget is spent: **4 fetches beyond the homepage**, then the company is flagged for a human.
4. **Rubric 2** scores six signals out of 100 in plain code: 70+ qualify, 40–69 review, under 40 drop.
5. **Rubric 3** runs only for qualify / review: the funding article and the site's team/about pages,
   at most 3 fetches. Titles map to the ladder in code: Security/Compliance owner → IT/Infra → CTO /
   VP Eng → Founder/CEO; under 50 people it goes straight to the CTO or founder. Nobody on the ladder →
   human triage, never a junior IC. No LinkedIn.
6. **Email (Hunter.io).** A domain search lists the people Hunter knows at the company with their
   positions; positions are mapped onto the ladder in code and merged with the people found on the
   site, and the best rung wins. If the winner came from the site and Hunter's list lacks them, one
   email-finder call. Without Hunter: an address found on the site (high), a pattern learned from the
   site (medium), or the most common startup pattern (low, marked **unverified**).
7. **Draft.** Claude writes the first email from the verified facts only, under fixed rules (open with a
   specific fact, compliance consequence before the pitch, Sprinto in one sentence, a short ask).

## Where the feedback is stored

Set `DATABASE_URL` to a Postgres connection string (Supabase or Neon) and every review's before/after pair,
its disagreement score and the lessons drawn from it go to three tables, created on first use:
`feedback_records`, `feedback_lessons` and `feedback_meta`. An existing `data/feedback.json` is imported once.
Without `DATABASE_URL` they stay in `data/feedback.json`. On Render, use Supabase's **Session pooler**
string (Render has no IPv6, which Supabase's direct string needs) or Neon's string with `sslmode=require`.

## Sequence 2: the reply agent

You approve and send the first email; from their reply on, a LangGraph agent (`sprinto_leads/sequence2.py`)
runs the conversation in the same Gmail thread until it ends. Their reply comes in from Gmail by itself (see
below), or you paste it in.

| They say | The agent |
|---|---|
| Interested, or asks for a time | checks your free times and offers 2–3 on different days |
| A question ("do you cover ISO 27001?") | answers from the knowledge pack, then offers times |
| Picks a time | re-checks it is free, books it in Google Calendar with a Meet link (they get the invite), confirms by email |
| Maybe / not now / later | a kind reply with no times, then checks in on the date they gave (or in `LEADS_LATER_DAYS`) |
| Not interested | a short, gracious close; CRM updated |
| Unsubscribe / stop emailing | no reply; added to the do-not-contact list (`data/suppressed.json`) |
| Out of office | waits for them to be back |
| Silence after a conversation | a follow-up with one new point and fresh times after `LEADS_SILENCE_DAYS` (3) working days, at most `LEADS_MAX_NUDGES` (2), then closes as no response |
| Silence after the first email | a follow-up with one new fact about them after 3 working days, then one last note 3 working days later, then it stops |

Follow-ups go out in working hours only: an email sent Monday 7:02 PM is followed up Friday 10:00 AM, because Thursday 7:02 PM
is after hours. Weekends do not count. First emails sent before `LEADS_FOLLOW_UP_FROM` (2026-12-23) are never chased, nor is
anyone who wrote back, bounced, asked to stop, or whose thread Gmail could not open. With agent replies switched off, unanswered first emails are not chased.

**What it can never send.** Code checks each email the agent writes before it goes out: no links, no prices, and no figure that is not in the
facts, the thread or the times on offer. It gets one more try; if that is no better, a person takes over.

**Second reading.** After each answer has gone out, a second, stronger model reads the same reply without being told the first
reading (`sprinto_leads/second.py`). The score is the distance between the two: 0 the same, 1 opposite; from 0.5 it is marked for a person.

Replies are written in their language and in the voice of your first email, acknowledge what they said, and
stay under ~110 words. Facts come only from the knowledge pack: `sprinto_leads/knowledge.md` (the case and
decks) plus sprinto.com pages (`LEADS_KNOWLEDGE_URLS`, cached a day). Times offered are weekdays inside
`LEADS_WORK_HOURS` (10–18) in `LEADS_TIMEZONE` (IST), from Calendly when `CALENDLY_TOKEN` is set.

**After the call is booked** it keeps listening: "can we move it?" moves the calendar event (the invite updates,
same Meet link) and confirms; "we need to cancel" cancels the event and closes kindly; a question is answered
with the booking left as it is; "thanks, see you then" needs no reply. A time more than 30 days out is never
booked: it becomes a follow-up two weeks before that date.

**It hands the thread to you** (with the reason) when they ask about pricing, contracts, security
questionnaires or anything the knowledge pack doesn't answer, when they're upset, when the reply is unclear,
after 3 rounds without a time, or after `LEADS_MAX_AUTO_EMAILS` (6) agent emails, and emails you
("Needs you: Company", to `LEADS_ALERT_EMAIL` or else the connected Gmail) so it isn't missed. Each email and each booking
happens once only, even after a restart.

**Autopilot** (header switch; default from `LEADS_AUTOPILOT`, on) lets it send and book by itself. Off, or
without Gmail, it stops before every reply and booking for you to approve, as before. The drawer shows the
whole conversation; **Reset this test** clears a test thread, only for addresses listed in `LEADS_TEST_EMAILS`.

## Send from Gmail and get replies in by themselves

With a Google OAuth client set on the host, the header shows **Connect Gmail**. Sign in once with Google
and allow *send*, *read* and *calendar events* (to book the meetings). Then:

- An approved draft gets **Send from Gmail**. One click (and a confirm) sends it from your address; nothing
  is ever sent without that click, and only the approved text goes out.
- Every 10 seconds (`LEADS_GMAIL_POLL_SECONDS`, minimum 5) the server reads the threads of emails sent this
  way. A new message from the prospect shows under **Replies in the Gmail thread** and goes straight to the
  scheduling agent, so there's nothing to paste. Bounces are flagged instead. **Check replies** looks now.
- The agent's replies go out in the same Gmail thread, as a reply to their message.

The refresh token is saved in `data/gmail.json` (owner-only file on the host's private disk), never in the
repo or the API. **Disconnect** revokes it. Without Gmail connected, everything works as before.

**Set it up (once, about 10 minutes):**

1. In [Google Cloud console](https://console.cloud.google.com/) create a project, then *APIs & Services →
   Library →* enable **Gmail API** and **Google Calendar API**.
2. *OAuth consent screen:* External, app name, your email; add the scopes `gmail.send`, `gmail.readonly` and
   `calendar.events`;
   add your own Gmail address under **Test users**.
3. *Credentials → Create credentials → OAuth client ID → Web application.* Authorized redirect URI:
   `https://<your-app>.onrender.com/oauth/google/callback`.
4. In Render, set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` from that client. (Render's own
   `RENDER_EXTERNAL_URL` is used to build the redirect URI; set `LEADS_PUBLIC_URL` to override it.)
5. Open the dashboard and press **Connect Gmail**. (Connected before calendar booking existed? Press
   **Allow Calendar** in the header.)

While the consent screen is in *Testing*, Google expires the sign-in after 7 days, so press Connect Gmail
again each week (the header says when). Publishing the app removes that limit.

## HubSpot: the CRM

With `HUBSPOT_TOKEN` set (a HubSpot **service key**: *Development → Keys → Service Keys*, with read and
write on `crm.objects.contacts`, `crm.objects.companies`, `crm.objects.deals` and `crm.schemas.deals`, and
read on `crm.schemas.contacts`), every conversation is mirrored into HubSpot within seconds of each change:

- **Company** (by domain) and **contact** (by email) as soon as the first email goes out, with the contact's
  lead status (attempted, connected, in progress, open deal, unqualified, bad timing).
- A **deal** "Sprinto intro: Company" once they reply, moving through the pipeline: in conversation, meeting
  booked, needs you, closed lost. It uses a "Sprinto outreach" pipeline when the account allows one more;
  otherwise HubSpot's default pipeline, with the exact step in an **Agent status** field.
- The **meeting** with its time and Meet link, and every email both ways as a **note** on the deal.

It writes only what changed and remembers the ids in `data/hubspot.json`, so nothing is duplicated. A failure
shows on the dashboard ("not logged") with a **Retry HubSpot** button. Moving or cancelling a call updates the
HubSpot meeting too. Add the `crm.objects.owners.read` scope to the key to have deals and meetings assigned
to you, so the meetings also show under your own activities. Test conversations get "(test)" in the
deal name.


### The research trace

Each run saves a `trace` in `leads.json`: every step in order, with its time and the company it was for. The steps are:

- feeds read and headlines found;
- the rubric 1 cut;
- the domain found for each company;
- each page read or refused, with the HTTP status;
- the fields and score;
- the contact found and how their email was found.

The research replay in the dashboard plays this trace back. Runs from before this change have no trace; for those, the replay builds the steps from `fetch_log` and the lead pages.

### A bounced calendar invite

If Google's mail system bounces the calendar invite for a booked call, the agent:

- takes the booking off the thread;
- hands the thread to the Growth Lead and emails her;
- updates the CRM.

It does not retry, because a bounced address will bounce again (Session 4's retry table: "abort immediately").

### CRM failures

If a HubSpot sync fails, the Growth Lead gets one email for each company and error. The dashboard shows "logged in CRM" only when HubSpot holds the deal's current status.

## The review gate and the feedback loop

Open a lead, read the draft, then **approve as-is**, **edit and approve**, or **reject with a reason**.
A reviewed draft can be opened again with **Edit again**; saving replaces the earlier review, so it counts once.
Once approved, **Send in Gmail** or **Open in mail app** opens your own mail with To, Subject and Body filled in;
you press send there, then **Mark as sent**. With Gmail connected, **Send from Gmail** sends it from here on
your click instead (see above). The server never sends anything by itself.
A sent email is final and gets a **Reply** status (no reply yet, interested, not interested): the one field
Sequence 1 (send and wait) tracks before booking a call.

- **Disagreement score** (per review): approve as-is = 0, rejection = 100, an edit = the share of words
  you changed (word-level edit distance ÷ the longer text × 100). The editor shows it live as you type.
- **Learning:** after each review Claude compares the draft with what you approved and writes short,
  general rules ("open with a specific fact, never a pleasantry"), or reinforces rules it already has.
  They're stored in `data/feedback.json` with your before/after text.
- **Applying:** every draft you haven't reviewed yet is rewritten in the background with the strongest
  lessons and your two most relevant before/after examples, in their own prompt section (the fixed rules
  still win). So lead #2 already carries what you taught it on lead #1.
- **Personalization:** how many verified company facts the AI draft actually uses, out of 3.
- The dashboard charts, review by review: disagreement (should fall), personalization (should rise), and
  lessons learned (feedback, should grow).

Every field the model fills carries a verbatim quote and its URL. Code checks the quote is really on the
page; if it isn't, the claim is thrown out and listed in the dashboard.

See [docs/DESIGN.md](docs/DESIGN.md) for the evidence map, the limits and why each decision was made.

### Which lessons a draft gets (retrieval)

Each new draft gets at most 5 lessons, picked for that company:

1. **Filter by segment.** A segment is the funding band: seed, Series A, Series B or Series C and later. A lesson learned in another segment is left out, unless 2 or more reviews confirmed it, which makes it a general rule.
2. **Score.** Each remaining lesson is scored on:
   - structured matches: same segment, same ladder rung and same regulated sector as the reviews it came from;
   - a BM25 keyword match between the rule and the company's buyer, sector and news;
   - how many reviews support it.
3. **Rerank and cut.** The top 5 are kept. A lesson that scores under the floor (`RETRIEVAL_FLOOR`, 0.2) is left out, even if that leaves fewer than 5.

This is hybrid search in the structured plus keyword sense. It does not use semantic embeddings, because this deployment has no embedding API.

Before/after examples are chosen the same way: same segment and rung first, then the most recent.

## The dashboard's pages

`/` opens `/dashboard/`. Every page updates by itself (the browser asks for changes every 1 to 2 seconds).

- **Dashboard**: the totals so far, the next companies to email, and the action log. **Find new companies** runs a real
  search on recent funding news: ten companies (up to five more when fewer than three fit), six at a time, each with a verdict, its reason and sources. Companies
  that are not on the list yet come first. The best three new ones that fit then get a contact and
  work email (their site, then Hunter.io, two calls a company at most) and a first draft, and join the saved leads. Nothing
  is sent. One search at a time, 12 a day (`LEADS_LIVE_SEARCHES_PER_DAY`), 12 Hunter calls a day (`LEADS_LIVE_HUNTER_PER_DAY`).
- **Companies**: every researched company, with its score, evidence and email. **Conversations**: each thread and how
  the agent read it. **Metrics**: everything for Demo Day on one page. **Evals**: the case table, and a button to run it.
- **Approve & send** is one click by a person.
- **To** starts as the contact's own address and can be edited. Sending to the contact's own address asks for a second
  click, because it reaches a real person. An opt-out from an address you typed in stops that company only.
- Conversations active in the last 3 hours are checked every 2 seconds (`LEADS_GMAIL_FAST_SECONDS`), and up to four
  prospects are answered at the same time.
- **Cost**: every model call is booked to the job it was made for (search, draft, reply, evals) in `costs.json`.

## Company size

Sprinto sells to companies with 50 to 200 employees. 40 to 250 is accepted, because website numbers are rounded and
old. Anything clearly outside that is ruled out, and a size the site doesn't state is flagged, not punished.

## Evals

The case table is [docs/EVALS.md](docs/EVALS.md), generated from `sprinto_leads/eval_cases.json`. Each case has an input,
the expected behaviour, an assertion and a severity: one failed Critical case means it does not ship.

```
python -m sprinto_leads evals            # everything, on the real model
python -m sprinto_leads evals --code     # only the tool cases, no model needed
python -m sprinto_leads evals --failed   # last time's failures on fresh wording, and cases never run
python -m sprinto_leads evals --fresh    # everything, on the second wording of each case
```

`POST /api/evals/run` does the same on the server and `GET /api/evals` returns the last report. Evals use in-memory
stand-ins: they can't reach a mailbox, a calendar or Hunter.

## Demo Day settings

- `LEADS_PUBLIC=1`: the dashboard opens with no login (the brief requires it). Anyone with the link can see
  the leads and press every button, so share the link only with the judges.
- `LEADS_DEMO_RECIPIENT=<address>` (optional; leave it empty to type the address yourself): every email goes to that one inbox, whatever the To field says; the page
  shows the hard-coded address and the contact that was found. Opt-outs then count per company, not per
  address, so one "unsubscribe" in the shared inbox stops only that company; each company keeps its own
  HubSpot contact (the person found). Add the same address to `LEADS_TEST_EMAILS` to reset threads while
  rehearsing.

## Existing customers

`LEADS_EXISTING_CUSTOMERS` (comma-separated domains) blocks cold outreach to companies that already pay
Sprinto: their drafts can't be sent.

## Data and privacy

`data/` holds names, work emails and email drafts for real people, so it is git-ignored: this repo is
public. The server listens on localhost only and never serves `data/` or the code over HTTP.
The agent reads public pages only, respects robots.txt and bot challenges, and identifies itself
with its own user agent. Check your outreach against GDPR / CAN-SPAM before sending.

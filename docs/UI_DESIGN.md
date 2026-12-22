# UI design: the dashboard

> **Update, 22 Dec:** the chosen direction is the soft Bauhaus look: ivory and dark brown surfaces, large rounded
> cards, Jost for headings, and red, yellow and blue used only with a meaning (red circle = qualified, yellow square =
> review, outlined triangle = ruled out, red button = the next step). `dashboard/live.html` is the first screen in it.
> The five-view plan below moves to this look after Demo Day.

This sets the direction for `dashboard/index.html`. (`DESIGN.md` covers the scraping loop.)

**Who uses it**
- Sprinto's Growth Lead, on a laptop, every working day.
- Judges at Demo Day, for 90 seconds.

**The feeling:** calm, exact and trustworthy, like a tool a compliance company would build. The reference points are the patterns used by enterprise sales and GRC tools such as HubSpot, Attio, Linear and Vanta. These patterns are:
- quiet neutrals;
- one strong action colour;
- big numbers;
- tables you can act on;
- detail that opens in a side panel rather than a new page.

None of these products' branding is copied.

## What changes, and why

| Today | Problem | New rule |
|---|---|---|
| 9 font sizes, mostly 11.5–13 px | Hard to read, and it looks cluttered | 6 sizes; **nothing under 14 px** |
| Explanations under every heading | Walls of small grey text | One plain line at most. The rest goes behind an ⓘ popover |
| 36 colours | No visual hierarchy | Neutrals + one primary + 3 status colours |
| Everything on one 7,200 px page | The story is lost | 5 views in a left rail that follow the pipeline |
| 6 header buttons of equal weight | No clear next step | One primary CTA per view; the rest are quiet or in a menu |
| Gmail, HubSpot and Autopilot status as long text | Noise in the header | One "Systems" pill with a dot. Click it for details |

## Layout

```
┌────────┬───────────────────────────────────────────────────────────────┐
│ Logo   │  View title                                [Primary CTA]  ● Systems │
│        ├───────────────────────────────────────────────────────────────┤
│ 1 Research   │  KPI strip (3–4 big numbers, this view only)                     │
│ 2 Shortlist  │                                                                  │
│ 3 Review     │  Main content (table / player / thread)  │ Detail panel (opens)  │
│ 4 Replies    │                                          │                       │
│ 5 Results    │                                                                  │
└────────┴───────────────────────────────────────────────────────────────┘
```

- **Left rail:** 240 px wide; 64 px with icons only below 1100 px. Each item shows a count badge, e.g. "Review 27".
- **Detail panel:** a 560 px right-hand panel that slides in. The table stays visible and keeps its scroll position.
- **Content width:** fluid, with a 32 px gutter (16 px on a phone).

## The five views (the demo runs top to bottom)

| View | Shows | Primary CTA | Interactive elements |
|---|---|---|---|
| **1 Research** | A replay of the real run: feeds → Rubric 1 → each company's pages → evidence → score | **▶ Replay research** | See "Research view in detail" below |
| **2 Shortlist** | The ranked companies | **Review top fit →** | See "Shortlist view in detail" below |
| **3 Review** | Draft queue, plus the editor | **Approve & send** | See "Review view in detail" below |
| **4 Replies** | Agent conversations | **Check replies now** | See "Replies view in detail" below |
| **5 Results** | Funnel, targets, learning curve, CRM | **Open in HubSpot ↗** | See "Results view in detail" below |

### Research view in detail

- Play, pause and 1× / 2× / 4× speed.
- A step timeline you can scrub.
- Each step is a card that appears in turn: "Read 1,085 headlines", "Kept 65", "Daytona: read /pricing ✓ 200", "Score 82 → Qualify".
- A live counter for each step.

### Shortlist view in detail

- **Segmented filter:** Qualify 6 · Review 32 · All.
- **Search** with a ⌘K hint.
- **Score bar in each row**, with a colour by verdict.
- **Row hover** shows quick actions.
- **Detail panel:** clicking a row opens a panel with evidence quotes, the pages read and the contact.

### Review view in detail

- The editor is laid out To / Subject / Body, with a live "You changed 12%" meter.
- The lessons the draft used appear as chips; hover one to see the rule.
- A sticky action bar holds: Approve & send (primary), Save edits, Reject (danger, quiet).

### Replies view in detail

- Each thread is a timeline: their email, then the agent's decision chip (e.g. "Interested → offered 3 times"), then the agent's reply, then "Booked Wed 3 PM, Meet".
- A pulsing "Listening · every 10 s" dot.
- An Autopilot switch.

### Results view in detail

- A funnel with hover values.
- The targets as met / missed pills.
- A learning chart showing disagreement falling over time.
- The HubSpot deal stages as a small board.

## Colour (CSS variables in `:root`, with dark mode)

| Token | Light | Dark | Role |
|---|---|---|---|
| `--bg` | #F7F8FA | #0E1116 | Page background |
| `--surface` | #FFFFFF | #161B22 | Cards, panels, tables |
| `--surface-2` | #F1F3F6 | #1E242D | Hover, table header, rail |
| `--border` | #E3E6EB | #2A313B | All borders, 1 px |
| `--text` | #0F172A | #E6EAF0 | Body and numbers |
| `--text-2` | #475569 | #9AA4B2 | Labels and the one-line subtitles. Still ≥ 4.5:1, never lighter |
| `--primary` | #2563EB | #4C8DFF | The one primary button per view, links, focus ring, selected nav item |
| `--primary-soft` | #EAF1FF | #1A2A4A | Selected row and selected chip background |
| `--good` | #15803D | #4ADE80 | Qualify, met, booked, sent |
| `--warn` | #B45309 | #FBBF24 | Review band, needs you, at risk |
| `--bad` | #B91C1C | #F87171 | Reject, missed, errors |

- **No other colours.** Charts use `--primary` plus neutrals, and status colours only where a status is meant.
- **No gradients and no glass effects.**

## Type: Inter (Google Fonts), tabular numbers

| Token | Size / line height | Weight | Use |
|---|---|---|---|
| `--t-display` | 32 / 40 | 650 | KPI numbers |
| `--t-h1` | 24 / 32 | 650 | View title |
| `--t-h2` | 18 / 26 | 600 | Card and panel titles |
| `--t-body` | 16 / 24 | 400 | Email text, descriptions |
| `--t-ui` | 15 / 22 | 500 | Table cells, buttons, nav |
| `--t-label` | 14 / 20 | 500 | Field labels, chips, table headers. **The smallest size allowed** |

- At most **one** subtitle line under a title.
- Text that only explains something goes in an ⓘ popover.

## Spacing, shape and depth

- **Spacing:** an 8-based scale — 4, 8, 12, 16, 24, 32, 48. Cards have 24 px padding; there are 24 px gaps between cards.
- **Radius:** 6 for inputs and chips, 10 for buttons and cards, 14 for the panel. Pills are 999.
- **Shadow:** one, used only on the panel, popovers and toasts: `0 8px 24px rgba(15,23,42,.12)`. Cards get borders, not shadows.

## Components

**Buttons.** All are 40 px tall, 10 px radius, 15 px text.
- *Primary:* solid `--primary` with white text. **One per view.**
- *Secondary:* `--surface` with a border.
- *Quiet:* text only.
- *Danger:* quiet, red text, and asks for confirmation.
- *Every button has:*
  - hover: 6% darker;
  - focus: a 2 px `--primary` ring with a 2 px offset;
  - disabled: 40% opacity, with the reason shown on hover;
  - loading: a spinner, with the label kept.

**Other elements**
- **Systems pill.** A green, amber or red dot, plus "All systems OK". Click it for a popover showing Gmail, Calendar, Calendly, HubSpot, Claude and Hunter, each with its status and one action.
- **Status chips.** A coloured dot and a 14 px label: Qualify, Review, Sent, Booked, Needs you.
- **Tables.** 52 px rows and a sticky header. The whole row is clickable. Numbers are right-aligned and tabular.
- **Toasts.** Bottom-right, 4 s, with an Undo where it makes sense. Every action confirms itself: "Sent to Daytona · View thread".
- **Empty, loading and error states.** Skeleton rows while loading. An empty state has one line and one button. An error says what happened and gives one fix.
- **Keyboard.** J/K moves between rows, Enter opens a row, A approves, E edits, Esc closes. "?" shows the list.

**Motion:** 150–200 ms ease-out for the panel and toasts. The replay steps fade in one by one. With `prefers-reduced-motion`, everything is instant.

## Icons

- One set: **Lucide**, inline SVG, 18 px, 1.75 stroke.
- No emoji as icons.
- Logos: company favicons only, in the shortlist, at 20 px.

## The 90-second demo path (what the judges see)

1. **Research → ▶ Replay** (15 s): the real run plays at 4×.
2. **Shortlist** (10 s): "6 qualify". Open the top company to show the evidence quotes and the score.
3. **Review** (25 s): edit one line, watch the meter, then **Approve & send**. A toast confirms.
4. **Replies** (30 s): the judge's reply arrives. The agent's decision chip appears, its answer goes out, and the call is booked.
5. **Results** (10 s): the funnel and the HubSpot deal in the "Meeting booked" stage.

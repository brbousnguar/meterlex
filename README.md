<p align="center">
  <img src="frontend/public/icon.svg" width="88" alt="Meterlex mark" />
</p>

<h1 align="center">Meterlex</h1>

<p align="center">
  Local-first cost intelligence for AI coding tools.<br />
  Every token priced. Every subscription measured.
</p>

<p align="center">
  <a href="actions/workflows/ci.yml"><img alt="CI" src="actions/workflows/ci.yml/badge.svg" /></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg" /></a>
  <img alt="Project status: active" src="https://img.shields.io/badge/status-active-2ea44f.svg" />
</p>

---

Meterlex reads the session logs your coding tools write to disk, prices every
model call at the public API rate, and shows you what the subscription actually
costs you versus what you would pay on consumption. The flat monthly fee hides
the real usage — Meterlex makes it visible.

It works across your machines. A small collector on each one (a single Python
file, no dependencies) reads that machine's logs and sends **token counts
only** to one hub. The hub is two Docker containers and a SQLite file you
host; transcripts never leave the machine that wrote them.

> **Project status:** actively developed and suitable for personal/local use.
> Log formats and model rate cards can change, so verify figures before using
> them for accounting. The API is unauthenticated and must not be exposed
> directly to the public internet.

## What it tracks

- **Claude Code** — every reply from `~/.claude/projects/**/*.jsonl`, with its input / output / cache token breakdown. Claude Code logs each part of a reply (thinking, text, each tool call) as its own line carrying the whole reply's usage, so replies are counted once, by message id, at their final numbers; counting lines overstated tokens about 2.5×. Each reply records whether it was interactive, an automated SDK run or a subagent, and the git branch it worked on.
- **Projects** — a Claude Code reply counts toward a **repository**, not the raw folder it ran in: its folder rolls up to the nearest parent with a `.git` (`…/minerva/frontend/src` → `minerva`), a git worktree counts toward its main checkout (a gone `<repo>-wt/<name>` folder too), and a dependency checkout (`node_modules`, `.build`, `Pods`…) toward the project using it. When a session started in a parent repository (say `~/Server`) works on files in another one (`~/Server/webapps/x`, `~/Projects/y`), the reply counts toward that one, found from the files its tool calls read, edited or `cd`'d into; the replies that follow without touching a project stay with it. Scratch files and `~/.claude` name no project. The paths are read on the machine and never sent.
- **Codex** — per-turn token deltas from `~/.codex/sessions/**/*.jsonl` via `token_count` events (a repeated event with an unchanged running total is skipped); OpenAI Codex endpoint billed against ChatGPT Pro quota
- **Antigravity** — per-conversation SQLite DBs at `~/.gemini/antigravity-cli/conversations/*.db`; token counts extracted from protobuf step payloads, model IDs from `gen_metadata` blobs
- **Gemini CLI** — each message from `~/.gemini/tmp/<project>/chats/*.jsonl`, once: the CLI appends a message again every time it updates it. Cached input is its own count and thoughts are billed as output.
- **Ollama** — non-Claude models run through Claude Code (`ollama launch claude`: GLM, Kimi, DeepSeek, MiniMax…). Ollama Cloud models are priced at Ollama's own per-token rates from Ratelex; models that ran locally are €0.
- **Copilot CLI** — per-session, per-model token totals from `~/.copilot/session-state/*/events.jsonl` (older CLIs: `~/.copilot/data.db`), priced at each model's rate. In-editor Copilot usage is not exposed locally and is not counted. Variable subscription charges can be entered as monthly bills in Prices & settings.
- **OpenClaw agents** — every `model.completed` event in each agent's own database (`~/.openclaw/agents/<id>/agent/openclaw-agent.sqlite`), read incrementally by the event's timestamp. The **agent is the project** (`nova`, `rex`, `forge`), the session key says whether a person, a schedule or another agent started the run, and a model someone else hosts is named by its host (`ollama/…`, `openrouter/…`) so the rate card prices it correctly. Newer OpenClaw versions compress these events with Brotli, which the collector reads through Node (`METERLEX_NODE` names one that isn't on the usual paths); an event it can't read is kept for the next run. OpenClaw carries **no subscription of its own**: its agents run on the plans already counted above, mostly Claude Max.
- **Hermes Agent** — each session's usage per model, from Hermes's own database (`~/.hermes/state.db`, and each profile's under `~/.hermes/profiles/`). Side work Hermes does with another model (titles, compression, vision) is kept apart from the agent's own loop, and usage that only the session row holds (a gateway writes running totals there) goes to the session's model. A run traced by [NeMo Relay](https://github.com/NVIDIA/nemoclaw-community) also leaves an ATIF trajectory, and the tutorial runs delete their Hermes home on exit, so the collector reads those too, from the folder given with `setup --path hermes_relay=DIR`. Both name a session by Hermes's own id and use the same key, so a session found in both is stored once. A model someone else hosts is named by its host, as for OpenClaw; NVIDIA's free endpoint has no rate and costs nothing. Hermes pays per call, so it has **no subscription**.
- **Machines** — every turn records the machine it came from, and each machine's projects are stored as a full path, a folder name or a hash, as you choose per machine.

### What the app shows

Five readings and a settings screen, over **today, this week (Monday start),
this month or this year** — periods counted in your own time zone, never UTC:

- **Now** — the reading itself: tokens (or euros, to the cent) as an odometer, the
  latest reading from each machine, list price against what the subscriptions
  actually cost over that period, how much the subscriptions earn, the share
  replayed from cache, the reading per day (per hour, on the Day period) — point
  at any bar for its harness split and its models; a Harness / Model switch
  stacks the bars by model instead — and a map of the folders the
  work happened in, each tile in the colour of the harness that did most of it.
- **Quota** — the Claude Max week: how much of the weekly quota is used against
  how much of the week has gone (ahead or behind pace), where this rate lands at
  the reset (point at any hour of the week line for the figure then, the even
  pace, and the tokens so far; a thin line estimates the hours between readings
  from tokens), the week's budget in tokens, what is left per day to land at 100%,
  tokens per day of the window, a weekday × hour map of when you use it, past
  weeks, and the week's models, folders and machines. See [The Claude Max quota](#the-claude-max-quota).
  Its switch (Week · 5 hours · API credit) also shows the **Claude API credit**
  a Claude plan brings to the Console org: what the org spent of it since it
  renewed, against an even month, where this rate lands by the renewal, and each
  Console workspace against its spend limit. See [The Claude API credit](#the-claude-api-credit).
- **Credits** — the same for ElevenLabs credits a month, on a tab of its own,
  and the OpenRouter and OpenAI balances paid ahead, one provider at a time.
  See [ElevenLabs credits](#elevenlabs-credits) and [OpenRouter and OpenAI balances](#openrouter-and-openai-balances).
- **Machines** — one meter per machine: its reading, its share, the shape of its
  period, when its collector last reported, and which machines went silent.
- **Harnesses** — per tool: tokens, replies, models, list price against its fee,
  and the token split. The tools that burned nothing in the period share one
  card, with any fee paid anyway.
- **Models** — every model in the period, ranked, with the harness that ran it.
- **More** — subscriptions and FX, the collectors and their last report, and a
  link to the rate card, which lives in its own app.

Costs are computed as `(input × prompt_rate + output × completion_rate + cache_read × cache_read_rate + cache_write × cache_write_rate) × fx_rate`. Savings are `API cost − subscription` — positive means the subscription wins.

## Quick start

### Prerequisites

- Docker Desktop or Docker Engine with Docker Compose v2 on the hub
- At least one supported coding tool with local session data, and Python 3.9+ (or [uv](https://docs.astral.sh/uv/)) on each machine that runs one
- Ports `5180` and `8692` free on the hub (both bind to 127.0.0.1)

Clone the repository, create the local configuration, and start the stack:

```sh
git clone <repository-url>
cd meterlex
cp .env.example .env
# Edit .env for your machine, then:
docker compose up -d
```

| Surface | Address |
| --- | --- |
| Dashboard | `http://localhost:5180` |
| Health check | `http://localhost:8692/api/health` |
| Interactive API docs | `http://localhost:8692/docs` |

Check startup health with `docker compose ps` and follow logs with
`docker compose logs -f`. Stop the application with `docker compose down`.
Usage data remains in `data/meterlex.db`; remove that file only when you
intentionally want a fresh local database.

### Configuration

Docker Compose automatically reads `.env` from the repository root.

| Variable | Purpose |
| --- | --- |
| `HUB_MACHINE` | The machine name for history stored before collectors reported per machine: use the name the hub machine's own collector reports under |
| `LOCAL_TZ` | The zone periods are counted in (default `Europe/Paris`). A week starts Monday 00:00 there and a day at local midnight; rows stay stored in UTC |
| `CONSOLE_READER` | The browser that reads the Claude API credit off the Console's billing page, as the page names it; empty, the balance is typed. See [Reading the balance instead of typing it](#reading-the-balance-instead-of-typing-it) |
| `PRICES_URL` | Where Ratelex is reachable from a browser. The Prices link on the More screen points there; leave empty to hide it |
| `OPENCLAW_SPEND_URL` | Where [Clawlex](https://github.com/brbousnguar/clawlex) is reachable, for per-agent and per-run detail. The More screen links there; leave empty to hide it |

The hub reads no session logs itself: every machine, the hub's own included,
runs the collector. To reach the hub from other machines, keep it off the
public internet and serve it on a private network, for example
`tailscale serve --bg --https=5180 http://127.0.0.1:5180`.

### Add a machine

The collector is `collector/meterlex_collector.py`: one file, standard library
only, Python 3.9+. It keeps its place in each log file, spools what it could
not send and retries, and sends **counts only**: tool, model, time, session id,
project label and token numbers. Prompts, replies and file contents are never
sent; `run --dry-run` prints exactly what would go.

1. On the hub, create the machine's key. It is shown once; only its hash is stored.

   ```sh
   docker compose exec backend python manage.py machine-add work-laptop --labels basename
   ```

   `--labels` sets how that machine's projects are stored: `full` (the path),
   `basename` (the folder name only) or `hash` (an opaque label). The collector
   applies it before sending and the hub enforces it again.

2. On the machine, keep the collector in a folder of its own (the scheduled
   job runs it from there). macOS or Linux:

   ```sh
   mkdir -p ~/meterlex && cd ~/meterlex
   curl -fsSLO https://raw.githubusercontent.com/brbousnguar/meterlex/main/collector/meterlex_collector.py
   python3 meterlex_collector.py setup --hub https://<hub>:5180 --key <key> --machine work-laptop --labels basename
   python3 meterlex_collector.py run --dry-run   # what would be sent
   python3 meterlex_collector.py run             # the first send
   python3 meterlex_collector.py install         # every 5 minutes: a launchd agent, or a systemd user timer on Linux
   ```

   On Linux a user's timers stop at logout unless the account lingers
   (`sudo loginctl enable-linger $USER`); `install` says so when it doesn't.

   Windows (PowerShell), with uv providing Python:

   ```powershell
   mkdir $HOME\meterlex; cd $HOME\meterlex
   irm https://raw.githubusercontent.com/brbousnguar/meterlex/main/collector/meterlex_collector.py -OutFile meterlex_collector.py
   uv run meterlex_collector.py setup --hub https://<hub>:5180 --key <key> --machine work-laptop --labels basename
   uv run meterlex_collector.py run --dry-run
   uv run meterlex_collector.py run
   uv run meterlex_collector.py install          # a Scheduled Task every 5 minutes
   ```

`status` shows the configuration, which tool folders were found, what is
waiting to be sent and the last run. The collector reads `~/.claude/projects`,
`~/.codex/sessions`, `~/.gemini/antigravity-cli`, `~/.gemini`, `~/.copilot`,
`~/.openclaw` and `~/.hermes`; `setup --path SOURCE=DIR` (repeatable, `SOURCE=`
for the default) points one elsewhere, and is the only way to turn on
`hermes_relay`, which has no default folder. The paths live in its `config.json`
(`~/.config/meterlex/`, or `%APPDATA%\meterlex\` on Windows). `manage.py machine-list`
shows each machine's last report; `machine-revoke` stops a key.

### The Claude Max quota

Anthropic meters the Max plan as a percentage of a weekly window with a reset
time, never in tokens. Claude Code hands both to its status line
(`rate_limits.seven_day` and `five_hour`), so the collector doubles as the
status line and keeps each new reading:

```json
// ~/.claude/settings.json
"statusLine": { "type": "command", "command": "/usr/bin/python3 /path/to/meterlex_collector.py statusline" }
```

It prints one line (`Opus 5.5 · Server · week 41% · 6 pts ahead · 5h 12%`),
appends readings to `quota.jsonl` in the collector's folder, and `run` sends
them with the turns. One machine is enough: the quota belongs to the account.

- **No status line, so the collector asks.** The desktop app and the Agent SDK
  run Claude Code without a status line, so they send no reading however much
  they spend (2026-10-23: the page held 81% for 16 hours while the account
  reached 88%). A headless `claude -p --output-format stream-json` call reports
  the same limits in its `rate_limit_event` (`unifiedWindows.five_hour` and
  `seven_day`). `run` makes one such call when it finds Claude turns from the
  last 15 minutes and nothing has been read for 10. The call uses Haiku with no
  tools, MCP servers, settings or transcript, about 3.6k tokens, and its
  readings are fresh. It only runs after real use, so it never opens a 5-hour
  window by itself. `meterlex_collector.py probe` makes one call on demand.
  `"probe": false` in `config.json` turns it off on a machine signed in to
  another account. When a reading is over 30 minutes old and Claude Code spent
  tokens after it, the Quota screen marks it stale and shows the tokens since.

- **A lower figure counts only when it is fresh.** Every open Claude Code
  session repaints its status line with the last figure it was given, so an
  idle session from days ago still shows an old, lower one. The collector
  remembers what each session painted last. A session whose own figure moved
  has just had an answer from Anthropic, so that reading is *fresh*: the truth
  even when it is lower. A session repainting its own figure is not news, and a
  session seen for the first time counts only for a later window or a higher
  figure. On the hub, fresh readings set the week's figure and the others can
  only raise it.
- **A plan change keeps the reset but rescales the percentage.** Going from
  Max 5x to Max 20x took the week from 73% to 7% within the same window. Each
  reading carries the plan Claude Code is signed in on (`oauthAccount`'s rate
  limit tier in `~/.claude.json`), and a new plan is fresh news. The screen
  names the plan, and the week line names each plan above the plot and cuts
  the line with a dashed hairline where it changed (after the last reading on
  the old plan, in either window): each side is its own series on its own
  scale, with its own estimate from tokens and its own "at this rate"
  projection (after a day on the new plan), and an hour's readout only reads
  its own side. A week with a switch says both plans under Past weeks. A
  change booked for a later day (More → next Claude plan, with the day) is
  marked ahead as a dotted hairline, the projection stops there, and the first
  reading on that plan takes over. Only weeks on the current plan lend a budget
  or an average. Within one plan the figure only rises: a lower one, even from
  a session whose own figure just moved, is a session that has fallen behind. Readings
  from collectors older than 0.6.0 carry no plan:
  `manage.py quota-plan default_claude_max_5x --before <ISO time> --apply`
  names it for the ones before a switch.
- **The week runs from the reset, not Monday.** The Quota screen has its own
  week control in place of the period control; its days are 24-hour steps
  from the reset hour.
- **Past weeks open.** The header's `‹` `›` step back through the last eight
  windows, a row under Past weeks opens its week, and `←` `→` do the same. A
  past window is read to its reset: its line with its plan marks, its days,
  its budget and what the reset found unused, its folders, models and
  machines, and the four weeks of hours before its reset. The pace, the
  projection, the 5-hour window and a booked plan belong to the live week.
- **The 5-hour window is the other view.** Claude meters a second figure,
  five hours from the first message, and it is the one that runs out
  mid-session. The header's **Week · 5 hours** switch (where the other
  screens have their period control; the choice is remembered) shows one or
  the other. In 5 hours the open window is the page: its figure against how
  much of the window is gone, the meter with the now tick, the pace chip,
  "at this rate, 100% at hh:mm, N before the reset" or "N% by the reset"
  (after a quarter of an hour, and not once it is capped), when it was
  capped, the tokens since it opened with the estimated budget and what is
  left, a line against an even five hours whose readout reads any ten
  minutes, and the last six windows, the open one in the accent, each with
  its final figure, its tokens and when it was capped. Between windows the
  page says when the last one ended and at what. The window is live only:
  picking 5 hours returns to the live week, and the steppers and `←` `→`
  belong to Week. Readings are grouped by reset (a reset can move by
  seconds), the running maximum of each group is its line, and the budget is
  the tokens from the window's start, so a window with little use has no
  budget yet.
- **The budget in tokens is an estimate:** Claude Code tokens up to a reading ÷
  that reading's percentage. After a plan change it is not known whether the
  new figure counts the whole week or only the time since the switch, so the
  budget is the tokens from the new plan's first tick (the first reading above
  the one before it) to its latest reading ÷ the points gained, once that is 3
  or more; past weeks with a switch use the same rule. What is left is the
  budget × the percentage still free, less the tokens since it was read. The
  budget moves with the model mix (a token of a dearer model takes more of the
  quota, cache reads count for little), and claude.ai or desktop use is in the
  percentage but not in the tokens. The percentage is the figure to trust.

### The Claude API credit

A Claude plan can come with a monthly Claude API credit in the Console org: it
renews on the same day each month, and the org's API calls stop when it runs out
(unless auto-reload is on). The Console's Usage and Cost Analytics API gives the
org's spend by UTC day and workspace (`GET /v1/organizations/analytics/cost`,
beta `analytics-usage-cost-2026-08-24`), and only to an **Admin API key**
(`sk-ant-admin…`, Console → Settings → Admin keys) or to an API key whose
**scope is the organization**, not a workspace (API keys → Create key → Scope).
Neither works in an individual Console org: it makes no Admin key until it is
converted to a team organization, and it answers a key scoped to the
organization with 403 ("Missing permissions"), or 404 on the cost endpoint.
The API reports neither the credit, nor the day it renews, nor a workspace's
spend limit, so those are set on the collector:

```bash
python3 collector/meterlex_collector.py credits --anthropic-ask          # paste the key, hidden
python3 collector/meterlex_collector.py credits --anthropic-credit 100 --anthropic-renews 14 \
  --anthropic-cap my-workspace=50 --anthropic-cap other=10
```

`--anthropic-ask` first tries the key on the cost API. Only when Anthropic
answers it does it write the key to `~/.config/anthropic/admin.env` (mode 600)
and point `config.json` at it; otherwise it prints Anthropic's reason and writes
nothing. `--anthropic-env FILE` uses a file that holds `ANTHROPIC_ADMIN_KEY=…`
instead (either kind of key), and the variable in the collector's environment
wins. Neither kind is read-only: an Admin key can manage the whole org, and a
key scoped to the organization acts as the person it is linked to and can call
Claude. So keep it on one machine and give it an expiry. `run` then reads the last
30 UTC days and today so far, with the workspaces' names, every 15 minutes; the
key goes only to `api.anthropic.com`, and the hub gets dollar figures (in
micro-dollars) and workspace names.

The view (Quota → **API credit**) shows:

- the share of the credit spent since the renewal, against an even month, and
  where this rate lands by the next renewal, or the day it runs out;
- where the costs end: they land 4 to 24 hours after the calls, so the figures,
  the pace and the rate are measured where the Console says they are complete;
- what is spent, what is left and what a day may cost to last to the renewal;
- each workspace this calendar month against its spend limit (Console limits
  reset on the 1st, UTC, whatever day the credit renews), and which one reaches
  its limit first at this rate;
- the credit's month against its pace, and the spend by UTC day.

The amounts are the costs after discounts, before the credit takes them.

#### Without an Admin key

An individual Console org can't make an Admin key, but its billing page shows
the credit left. On the same view, type that balance, with the whole credit and
its next renewal the first time. Meterlex keeps every balance and follows the
credit from there:

- between two balances it is shared out by what the agents' replies cost: the
  OpenClaw turns whose provider is `anthropic`, at API prices;
- after the last one it is that balance plus what the replies have cost since,
  raised by as much as the credit went down more than the replies cost up to
  that balance (apps call Claude too, and OpenClaw doesn't record every call);
- a balance typed while the credit is still whole marks where its spending
  starts: replies before it were paid some other way.

So the figures are exact at each balance and an estimate in between, and the
page says which. The pace is measured now, the rate over the last seven days,
and a balance over ten days old is flagged. **By agent** gives each agent's
replies since the credit renewed, their share of it and their last seven days;
*Everything else* is what left the credit and is on no record. Apps that report
their own calls get a line there and a list of their own (next section). An Admin
key, once the collector has one, takes over.

#### Claude calls from your own apps

An app built on the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview)
runs the Claude Code CLI, and the CLI can
[report its usage](https://code.claude.com/docs/en/monitoring-usage) over
OpenTelemetry. Point it at the hub and the app shows under **By app**, with no
change to its code. For an app in a container on the hub's own machine:

```yaml
    environment:
      CLAUDE_CODE_ENABLE_TELEMETRY: "1"
      OTEL_LOGS_EXPORTER: otlp
      OTEL_EXPORTER_OTLP_LOGS_PROTOCOL: http/json
      OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: http://host.docker.internal:8692/api/otel/v1/logs
      OTEL_LOGS_EXPORT_INTERVAL: "1000"
      OTEL_SERVICE_NAME: my-app          # the name on the page
```

A process on the machine itself uses `http://127.0.0.1:8692/api/otel/v1/logs`.

- Only for apps that pay with an **API key** of the org the credit belongs to: the
  hub can't tell a call on a plan from one on a key, and would count both.
- Of each call the hub keeps the app, the time, the model, the tokens and the cost
  Claude Code gives. It drops every other event, and the account and session ids.
  Prompts and answers are not in the events unless `OTEL_LOG_USER_PROMPTS` or its
  neighbours are set: leave them out.
- An app is counted from the day it is switched on. What it spent before stays in
  *Everything else*, and the estimate between balances keeps following the agents'
  replies alone.
- Meterlex being down doesn't stop an app: the call goes on, only its record is lost.
- The intake takes no key. It answers on the hub's loopback port only, and nginx
  refuses the path.
- Don't use the `console` exporter in an SDK app: it writes on the output the SDK reads.

#### Reading the balance instead of typing it

On a Mac with a Chrome that is signed in to the Console, the refresh can read the
balance itself. It needs [Claude Code](https://code.claude.com/docs) with its
Chrome extension, driven by a `brb-chrome` command: any program that takes
`read --json --budget N --timeout S --wait S --model M [--browser NAME] -- PROMPT`,
opens the page read-only and prints `{"ok": true, "transcript": "<its .jsonl>"}`, or
`{"ok": false, "exit": N}` (2 Claude's sign-in ended, 5 the browser is busy, 6 it
can't be reached, 7 the site wants a sign-in). `METERLEX_CHROME` names it.

```bash
python3 host/console_balance.py --print      # one read, printed; nothing is saved
python3 host/console_balance.py --install    # a LaunchAgent that waits for the hub's requests
echo "CONSOLE_READER=the laptop's Chrome" >> .env && docker compose up -d
```

`CONSOLE_READER` is the browser's name on the page. **Read the balance now**, the
refresh in the header and a pull on the phone then do the same thing on the API
credit view: the hub writes `data/console-read.request`, launchd starts the script,
the script opens the billing page and sends the credit left, the whole credit and
its renewal to the hub. It takes 10 to 20 seconds, with **Stop** beside the bar, and
says why when it fails (the laptop is asleep, the Console wants a sign-in…). Typing
stays as the other way in.

- Nothing is read unless someone asks: no schedule, and opening the page starts nothing.
- The figures come from the page's own text, never from what the model says about it.
- `METERLEX_BROWSER` picks another browser that `brb-chrome` knows, and
  `METERLEX_READ_MODEL` another model; set them when you run `--install`, which keeps
  them. The log is `~/.config/meterlex/console-balance.log`, and `--uninstall` removes
  the agent.

### ElevenLabs credits

ElevenLabs bills text to speech in credits a month: a limit, a count, and the
time the count resets. Its own API reports all three, plus the credits used each
day, so the figure is exact and nothing is estimated. The collector on the
machine that holds the API key reads them:

```bash
python3 collector/meterlex_collector.py credits --elevenlabs-env ~/.config/elevenlabs.env
```

The file holds `ELEVENLABS_API_KEY=…` (`export` and quotes are fine), or set
`ELEVENLABS_API_KEY` in the collector's environment, which wins. `credits` saves
the file's path in `config.json` (only the path, never the key) and prints one
reading; `--elevenlabs-env ""` forgets it. From then on `run` asks ElevenLabs
every 15 minutes and sends the reading with the turns. The key stays on that
machine: the hub gets the counts. An ElevenLabs error (a revoked key, the API
down) is shown by `status` and retried at the next run, and never holds up the
turns.

The **Credits** tab shows the month, from one reset to the next (the same day
and time a calendar month apart). It keeps clear of the Claude quota:

- the plan as ElevenLabs reports it: how it is billed and how often its credits
  refresh (a yearly plan still refreshes them every month), its price with tax
  and the day it renews (collector 0.11 or later). On a yearly plan the header
  names the year ("paid yearly, $264 · renews …") and a plain line says the
  credits still come month by month, how many this month holds and the day the
  next ones arrive, so the monthly refresh never reads as the plan ending; "the
  reset" is then written as that day ("by 27 Dec");
- the share of the month's credits used against the share of the month gone,
  on the same meter as the Claude week, with a legend under it (used, where the
  month lands at this rate, the now tick, what the full bar holds), and the pace
  chip ("N pts under an even month");
- the month's limit split into the plan's own credits and the credits the month
  before left unused and carried over (on a monthly plan, with the share of the
  plan's own credits used). ElevenLabs doesn't tell the two apart: the plan's credits are a month's
  limit at its start less what the month before left at its last reading (taken
  within a day of its end), the largest such figure of the last four months on
  the same tier, since a late reading or expired credits only make it smaller;
- "at this rate, used up <day>, N before the reset", or "N% by the reset",
  from the month's own rate (credits from the reset to the last reading),
  once the month is a day old;
- what is used, what is left and how much a day lasts to the reset, the rate
  a day (the month's and the last seven days'), and the credits at the reset;
- the month against its pace, the Claude week's line chart: the share used at
  the end of each day (exact, from ElevenLabs' daily counts), an even month, and
  at this rate to the reset or to where it hits 100%. Point at any day for its
  figure, the credits that day and so far, and how far it ran ahead of pace;
  `←` `→` move a day, Shift a week;
- credits by day, UTC days as ElevenLabs counts them;
- **By key**: each API key's credits this month against its own cap, its part
  of the month's credits, and the day it reaches its cap at the month's rate,
  with a red chip at the top for the first key that gets there.

A reading over an hour old is marked stale. Once the reset has passed, the page
shows the new month empty until the next reading.

#### Caps by key

ElevenLabs reports each key's credits by name (`breakdown_type=all_api_keys`,
read with the same key), but not the cap set on its keys page: a personal key
can't read other keys. So the caps are typed once on the collector's machine:

```bash
python3 collector/meterlex_collector.py credits --elevenlabs-cap site=60000 --elevenlabs-cap app=15000
```

Each `NAME=CREDITS` saves a cap in `config.json`, `NAME=` clears it, and the
reading printed after lists every key. The name is the key's name on the
ElevenLabs keys page. A key without a cap still shows its credits and its part
of the month. When a cap changes on ElevenLabs, run it again.

#### The pace gate

Every ElevenLabs spend stays under its track (#105): the cap times the share of
the month gone, the NOW tick on the Credits tab. A tool that spends credits asks
first:

```bash
/usr/bin/python3 collector/meterlex_collector.py pace edu-videos --cost 1200
```

It reads the month live and checks the key (its cap above) and the account (the
month's limit, carry-over included). Exit 0: the used credits plus the cost stay
at or under both tracks. Exit 3: one would pass it; the lines say by how much and
from when the spend fits, later this month or early in the next. It fails
closed: 1 when the month can't be read, 2 for a key with no cap. With
`ELEVENLABS_PACE_OK=1` (only with Brahim's OK) it prints the same lines and lets
one spend through. The edu-videos voice and music, the site narration, the demo
videos and the Tachelhit trial run it before they call ElevenLabs.

### OpenRouter and OpenAI balances

OpenRouter and the OpenAI platform are paid ahead: money goes in, calls take it
out, and nothing resets. The Credits tab's switch (ElevenLabs · OpenRouter ·
OpenAI) shows one at a time.

- **OpenRouter** reports what the account bought and used, all time, to any of
  its API keys (`GET /api/v1/credits`), so the balance is its own figure. What
  was used since the reading before goes to that reading's UTC day: the days
  start with the first reading. A rise in what was bought between two readings
  is a top-up: the meter measures what was spent since the last one out of what
  the account held after it. **Start over** measures from what is left now
  instead, until the next top-up; Undo goes back.
- **OpenAI** has no API for the balance. Its costs API (`/v1/organization/costs`)
  gives the spend by UTC day, and only to an **admin key** (platform.openai.com →
  Settings → Organization → Admin keys; a project key answers 403). Type the
  balance from the billing page on the OpenAI view: what was spent from then on
  comes off it. After a top-up, **Add credits** with the credits bought (before
  tax), which counts them from that moment and makes today the top-up day;
  **Start over** types the billing page's balance again. No API reports a
  purchase, so it never arrives by itself. The costs can lag a few hours,
  so for the day the balance was typed the hub asks the collector for that
  day's usage by the hour (`/v1/organization/usage/completions`, same admin
  key) and counts only the share of the day's spend that came after it. With
  the balance, give the day of the last top-up (Billing history): the bar then
  measures what was spent since that top-up out of what the account held after it.

On the Credits tab, a meter that is 90% or more used turns red.

```bash
python3 collector/meterlex_collector.py credits --openrouter-env ~/.brb-git/.env --openai-env ~/.config/openai-admin.env
```

The files hold `OPENROUTER_API_KEY=…` and `OPENAI_ADMIN_KEY=…`; the variables
in the collector's environment win. As for ElevenLabs, only the paths go in
`config.json`, `run` reads both every 15 minutes, each key goes only to its own
provider, and the hub gets the dollar figures (in micro-dollars). The view
shows the balance left (and the share of what was bought, or of the balance
typed, already spent), how long it lasts at the last seven days' rate, what
went today, in the last 7 days and this month, and the spend by day over the
last 30 UTC days.

## How it is put together

```text
collector/
  meterlex_collector.py  Runs on each machine: reads the tools' logs, sends counts
backend/
  main.py           FastAPI application and REST API
  ingest.py         Stores collectors' batches: one row per reply, tool attribution, pricing
  machines.py       Machine keys (stored hashed)
  app_calls.py      Takes the usage events of apps built on the Claude Agent SDK: one row per call
  claude_credit.py  The Claude API credit without an Admin key: its balances, and the agents' replies between them
  console_read.py   Asks the host for a read of the Console's billing page, and says how it goes
  credits.py        ElevenLabs credits and the Claude API credit: the month, pace and projection from the collector's readings
  prepaid.py        OpenRouter and OpenAI balances: what is left, the spend by day, how long it lasts
  manage.py         Admin commands: machine keys, legacy dedupe, quota plan
  pricing.py        Price resolution: mirrored rate card → Meterlex's fallbacks → free,
                    at the rate in force on the turn's day
  models.py         SQLModel schema (UsageTurn, Machine, ModelPrice, Setting, ManualBill, CreditReading, CreditDay, CreditKey, BalanceReading, AppCall)
  database.py       Engine, session helpers, column migrations
host/
  console_balance.py  Reads the balance off the Console's billing page when the hub asks (macOS, launchd)
frontend/
  src/
    App.tsx         Shell: header, tabs, period and unit controls
    screens/        Now, Machines, Harnesses, Models, More
    components/     Bars (the chart), Odometer, Treemap, charts (ranked rows, split bar)
    index.css       The design system's tokens and components
  public/
    icon.svg        Identity mark; the PNG icons and favicon are rendered from it
scripts/
  check-bars.mjs    Browser check of the chart's readout and focus
  ux.config.json    Screen list for the contrast, reflow and style audits
docs/
  meter-room.md     The previous design system, kept for the apps that still use it
data/
  meterlex.db       SQLite database
DESIGN.md           The design system: Atlas, cut square
docker-compose.yml  Two-service stack (backend + nginx-served frontend)
```

Nginx serves the React frontend and proxies `/api/` to FastAPI, so one address serves the dashboard and collectors' `/api/ingest`. The backend pulls the shared rate card at startup; collectors send new usage every 5 minutes.

Upgrading from the in-container scanner: after deploying, run the hub machine's
collector once (it re-sends every transcript still on disk, which folds the old
one-row-per-logged-part Claude Code rows into one per reply), then
`manage.py dedupe-legacy` to report the same fold for rows whose transcripts
are gone, and `dedupe-legacy --apply` to do it. Back up `data/meterlex.db` first.

Attributing history to repositories: a reply keeps the project it was first
stored under, so update each machine's collector and run
`meterlex_collector.py run --reattribute` once: it re-reads every transcript
still on disk and replaces the project and branch of those replies. For older
rows, whose transcripts are gone, run `meterlex_collector.py rollup` on each
machine: it asks the hub which folders it stored for that machine, checks each
one on its own disk, and reports the repository it belongs to; `rollup --apply`
moves them. Only the machine can tell a repository from a plain folder, so a
folder that no longer exists keeps its name (it may have been a repository of
its own), except a gone `<repo>-wt/<name>` worktree whose repository is still
there. Full-path labels only.

## Privacy and security

- Collectors send token counts only, never prompts, replies or file contents;
  `run --dry-run` shows every field. Rows keep a project label: the full path,
  the folder name or a hash, per machine. A `hash` machine hashes its branch
  names too. The file paths used to pick a reply's project stay on the machine.
- Each machine sends with its own key, stored on the hub as a SHA-256 hash; a
  revoked key is refused. The apps' usage events carry none, so their intake is
  reachable from the hub's own machine only.
- Runtime databases, environment files, coverage output, and browser artifacts
  are ignored by Git.
- Use synthetic fixtures in issues and pull requests; never upload raw prompts,
  session logs, invoices, credentials, or employer/client data.
- The dashboard and read API have no authentication. Both ports bind to
  127.0.0.1; reach them over a private network (e.g. Tailscale) and review
  [SECURITY.md](SECURITY.md) before deployment.

Contributions are covered by the [MIT License](LICENSE); see
[CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow.

## Known limitations

- Results depend on undocumented local log formats that tool vendors may
  change without notice.
- Historical data is limited to what each local tool still retains.
- Model aliases and bundled/automatic model selection may require approximate
  pricing; rates are overridden at Ratelex, not in this UI.
- The application does not authenticate users or encrypt its SQLite database.
- Figures are estimates for engineering insight, not invoices or accounting
  records.

## Roadmap

The near-term priorities are parser fixtures for more log-format versions,
stronger end-to-end coverage, configurable retention, and easier export of
aggregated data. Feature requests and parser samples are welcome as GitHub
issues, but samples must be synthetic and contain no prompts or identifying
paths.

## API surface

| Method | Route | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Status, total turns, last ingest timestamp, turns per tool and per machine |
| `POST` | `/api/ingest` | A collector's batch (`Authorization: Bearer <machine key>`); returns inserted / updated / folded / rejected. An optional `quota` list carries rate-limit readings, `credits` (up to 50) metered-credit readings with their days, and `balances` (up to 50) prepaid-account readings in micro-dollars |
| `GET` | `/api/machines` | Each machine: label policy, last report, collector version, turns and tokens |
| `GET` | `/api/config` | What the UI needs about this deployment: the rate card's address and the period time zone |
| `GET` | `/api/overview` | Everything one screen needs for a period (`?period=weekly\|monthly\|yearly`, `?ref=`, `?machine=`, `?source=`): totals with the token split, the same-length period before, by machine, harness, model, project (with its top branches) and origin, and a bucketed series with the empty buckets kept |
| `GET` | `/api/quota` | The Claude Max week: window, used % against elapsed %, pace and projection, tokens, the estimated budget and what is left, per-day bars, tokens per hour of the window, past weeks, weekday × hour, top models, folders and machines, and `five_hour`: the open 5-hour window (used, elapsed, minutes left, pace and projection, when it was capped, its readings, tokens per ten minutes, tokens, budget and what is left) and the last six windows. `reading` carries `tokens_since` and `stale` (over 30 minutes old with Claude Code tokens after it). `?back=N` (0–8) reads the window N weeks earlier to its reset, without pace, projection, 5-hour window or booked plan |
| `GET` | `/api/credits` | `?provider=elevenlabs`: the metered month: the latest reading and whether it is stale, the plan, the window from the reset before to the reset ahead, used / limit / left and %, pace and projection with the day the credits run out, what a day can spend to last to the reset, the last seven days' average, credits per UTC day, and `keys`: each API key's credits against its cap, its share of the month and when it reaches its cap. `reading: null` before the first one |
| `GET` | `/api/credits?provider=openrouter\|openai` | A prepaid account (`kind: "prepaid"`), in dollars: the latest reading and whether it is stale, bought / used (OpenRouter) or the balance typed and what was spent since (OpenAI), what is left, the rate a day over the last seven days, how many days it lasts and when it runs out, what went today / in 7 days / this month, and 30 UTC days of spend |
| `PUT` | `/api/credits/openai/balance` | `{"usd": 12.34, "topped_up": "2026-10-07"}`: the balance on the OpenAI billing page now (`null` clears it) and, optionally, the day of the last top-up; returns the OpenAI view |
| `GET` | `/api/credits?provider=anthropic` | The Claude API credit, in micro-dollars, in the shape of the metered month: from the Console's costs with an Admin key (`keys` are workspaces), or from typed balances (`source: "balance"`), with `balance` (the last one, what the estimate added since and by how much it raised the replies' cost), `agents`, `apps` (with `apps_from`, the first call one reported), `other_used` and each day's agents and apps |
| `PUT` | `/api/credits/anthropic/balance` | `{"usd": 62.5}`: the credit left on the Console's billing page now (`null` takes the last one back). The first comes with `"credit": 100, "renews_at": "2027-02-01T09:00:00Z"`; `"at"` dates a balance read earlier. Returns the credit's view |
| `GET` `PUT` `DELETE` | `/api/credits/anthropic/read` | The read of the Console's billing page: where it is (`state`, `seconds`, `usual`, `error`), ask for one, stop it. `PUT` answers at once; 409 on a hub without `CONSOLE_READER` |
| `POST` | `/api/otel/v1/logs` | The usage events of an app's Claude Code CLI, as OTLP logs over HTTP in JSON; keeps `api_request` events, each call once. On the loopback port only: nginx answers 404 |
| `GET` | `/api/sessions/{session_id}/usage` | One session's turns, tokens (input, output, cache), cost in EUR and USD, the same per model, first and last turn, and active seconds (gaps between turns, each capped at 5 minutes). `?from=` / `?to=` (ISO 8601, UTC without an offset) limit it to `[from, to)`. Subagent turns are stored under the parent session's id, so they are included. An unknown id answers `found: false` with zeros. Worklex uses it for the cost of each issue |
| `GET` | `/api/summary` | Per-tool cost summary with subscription comparison (`?machine=` filters) |
| `GET` | `/api/projects/mine` | The project labels stored for the calling machine (collector key) |
| `POST` | `/api/projects/rename` | Move the calling machine's rows from a stored label to its repository (`{"renames": {old: new}}`) |
| `GET` | `/api/spend` | Aggregated spend for a period, by model, project, branch, machine and origin (`?source=`, `?machine=`) |
| `GET` | `/api/spend/timeseries` | Bucketed series (daily / monthly / yearly) with per-source, per-model and per-machine splits |
| `GET` | `/api/prices` | All model prices (mirrored from Ratelex) |
| `POST` | `/api/prices/mirror-pull` | Pull latest rates from Ratelex and recompute all costs |
| `GET/PATCH` | `/api/settings` | FX rate and per-tool subscription amounts |
| `GET` | `/api/bills/{source}` | Per-month manual bills (used for variable Copilot charges) |
| `PATCH` | `/api/bills/{source}/{year_month}` | Set or update a monthly bill |
| `POST` | `/api/recompute` | Reapply current prices to all history |

## Pricing policy

The rate card itself lives in [Ratelex](https://github.com/brbousnguar/ratelex), a small shared service also used by Clawlex and Orblex, and is mirrored into Meterlex's local `model_prices` table (read-only here — edit rates there, not in this app). A weekly cron pulls the latest rates into both apps every Monday at 05:00 and recomputes historical costs; use **Recompute all costs** to do that on demand. Each turn is priced at the rate in force on its day: the pull also mirrors each model's price history (Ratelex's `history` points) into `price_points`, so a turn from before a price cut keeps the launch price and the newest point hands over to today's rate. A model with no announced change has one point and is priced at today's rate throughout. Gemini models without an exact match fall back to the generic flash-tier entry; unrecognised `glm-*` IDs fall back to the GLM-5.2 tier; unrecognised `gpt-5*` IDs fall back to the base GPT-5 tier — this fallback logic itself stays local to Meterlex. Turns Ollama served are priced at Ollama Cloud's own per-token rates (Ratelex's `ollama/<model>:cloud` rows) when Ollama sells that model in its cloud; any other model Ollama served ran locally and is €0, like `local/*` and `<synthetic>` events. Copilot CLI models without a rate of their own use the representative `copilot-auto` rate. FX defaults to 0.92 (USD → EUR), editable in settings.

## Visual identity

**Atlas, cut square** — the full system, with every measured value, is in
[`DESIGN.md`](DESIGN.md); that file and `frontend/src/index.css` change together.
The short version: warm drafting paper with a dot grid, everything on a card that
lifts a little, a soft serif for every number, and no rounded corner anywhere:
bars, tiles, controls and the drums of the reading are all cut square. The app is
a meter, so the number is still the design.

Colour means exactly two things. **Harness identity** — one measured hue per
tool, Codex deliberately the ink — and **direction**, whether the list price sits
above or below what the subscriptions cost. Machines, models and folders carry no
colour; they are ranked by the number. The bright fills never set small type:
each has a deeper twin for that.

| Role | Colour | Use |
| --- | --- | --- |
| Paper | `#f7f2e8` | The sheet (cards are `#fffdf8`) |
| Ink | `#1f2a44` | Type and structure; Codex |
| Claude Code | `#d2643c` | Harness identity, and the clay of the mark (as type: `#a4471f`) |
| OpenClaw | `#286f73` | Harness identity |
| Hermes | `#64307c` | Harness identity |
| Ollama | `#8d72d4` | Harness identity (as type: `#6b55b0`) |
| Antigravity | `#6fa87e` | Harness identity (as type: `#3f7a50`, also "under the fee") |
| Gemini CLI | `#7faee9` | Harness identity (as type: `#3a69a6`) |
| Copilot | `#d9a932` | Harness identity (as type: `#7a5a0c`) |
| Over | `#b8324f` | List price above the fees |

Numbers and headings are **Fraunces**, body text **Inter**, machine names and
model ids **JetBrains Mono**. The theme is light only. The mark is a meter dial
cut from paper in six flat facets on a clay tile; the PNG icons are rendered from
`frontend/public/icon.svg` with
`rsvg-convert -w <size> -h <size> icon.svg -o icon-<size>.png`.

The app installs as a PWA: serve it over HTTPS on your private network and add it
to a phone's home screen.

---

<p align="center"><code>SCAN / PRICE / TRACK</code></p>

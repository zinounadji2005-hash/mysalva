# Dual-sided matchmaking (brands ↔ YouTube creators)

Sellbird can run two outreach pipelines at once:

- **Brand side** — discovers AI tools / productivity SaaS brands, finds a
  decision-maker and contact address, asks about budget, timeline and target
  audience, and records the answer as `interested` or `qualified`.
- **Creator side** — discovers YouTube creators in the same niche, applies the
  subscriber / average-view thresholds, asks for rates and a media kit, and
  records the confirmed integration or dedicated sponsorship rate.

When a **qualified brand** can be paired with **1–5 creators who have
confirmed rates**, the `Matchmaker` builds a deal. The deal is always created
as `READY_FOR_REVIEW_AND_SIGNING`. Both sides are paused, no further autonomous
email or negotiation happens, and a Telegram alert asks a human to review and
sign. Sellbird never signs the deal by itself.

Both switches start off:

```yaml
matchmaking:
  enabled: false     # no matchmaking at all while false
  autonomous: false  # heartbeat discovery/matching only when also true
```

Set `enabled: true` to use the CLI matcher. Set `autonomous: true` as well only
when you want `sellbird run` to discover, write to both sides and match on a
throttled schedule (`discovery_interval_minutes`). The existing suppression,
DNC, warm-up, daily-cap, quiet-hours, SMTP/native send and Outbox approval
rules still apply to every email on either side.

## Configuration

All discovery is config-driven — there is no hand-maintained list of brands or
channels. Edit `matchmaking:` in `sellbird.yaml`:

```yaml
matchmaking:
  enabled: true
  autonomous: false
  discovery_limit: 8
  niche: "AI Tools & Productivity SaaS"
  target_countries: ["US", "GB", "CA"]
  brand_discovery_queries: ["\"AI tool\" SaaS pricing \"workflow\""]
  creator_discovery_queries: ["best AI productivity tools review"]
  min_creator_subscribers: 2000
  max_creator_subscribers: 500000
  min_creator_avg_views: 500
  agency_margin_pct: 25.0
  min_match_score: 65
  min_creators_per_match: 1
  max_creators_per_match: 5
  auto_pause_matched_deal: true
```

`agency_margin_pct` must be below 100: the creators always receive the rest of
the brand price. A creator who is already in an active deal is not offered a
second one.

Put secrets in `.env` (or Railway Variables), never in the YAML:

```dotenv
TELEGRAM_BOT_TOKEN=your-bot-token
TELEGRAM_CHAT_ID=your-private-chat-id
```

The Telegram handoff is skipped when either value is missing; the deal still
waits in the CLI and the database. A handoff is only sent while the deal is
`READY_FOR_REVIEW_AND_SIGNING` (or `paused`) and has no recorded
`telegram_notified_at`. If a send fails, retry it explicitly with
`sellbird matchmaking notify <deal-id>` — that never resends a deal Telegram
already accepted. Use `preview <deal-id>` to print the text again at any time.

## Safe preview first

```bash
sellbird matchmaking run --dry-run
sellbird matchmaking run --side brand --dry-run
sellbird matchmaking run --side creator --dry-run
sellbird matchmaking run --side match --dry-run
```

`--dry-run` is a hard safety boundary for every `matchmaking` command:

- no database file, schema, row or migration is written (a temporary scratch
  database is used when no database exists yet);
- no email is sent and no Outbox item is created;
- no deal is created and no brand or creator is paused;
- no Telegram API call is made — `notify --dry-run` prints the message it would
  send, and `telegram-test --dry-run` only reports whether Telegram is configured;
- `approve`, `sign`, `reject` and `cancel` print the status change they would make.

Discovery may still read the web in a dry run, because it has to show what it
finds. It never saves those results.

## Day-to-day commands

```bash
sellbird matchmaking status                 # counts and enabled/autonomous state
sellbird matchmaking brands                 # brand side, with budgets
sellbird matchmaking creators               # creator side, with rates
sellbird matchmaking matches                # all deals
sellbird matchmaking preview <deal-id>      # print the Telegram handoff text
sellbird matchmaking notify <deal-id>       # send that handoff to Telegram
sellbird matchmaking approve <deal-id>      # a human approved it
sellbird matchmaking sign <deal-id>         # papers signed
sellbird matchmaking reject <deal-id>       # turned down
sellbird matchmaking cancel <deal-id>       # no longer going ahead
sellbird matchmaking telegram-test          # check the bot connection
```

A deal id may be a prefix. With no id, the most recent deal is used.

## Railway Variables (no YAML edit needed)

The same switches can be set as service Variables, which is what a container
redeploy needs:

```dotenv
BRAIN_PROVIDER=openai_compat
MATCHMAKING_ENABLED=true
MATCHMAKING_AUTONOMOUS=true
MATCHMAKING_DISCOVERY_INTERVAL_MINUTES=240
MATCHMAKING_DISCOVERY_LIMIT=8
MATCHMAKING_AGENCY_MARGIN_PCT=25
MATCHMAKING_MIN_MATCH_SCORE=65
SELLBIRD_AUTOSTART=1
```

`SELLBIRD_AUTOSTART=1` starts the heartbeat when the hosted dashboard boots;
otherwise it also starts when both matchmaking switches are enabled. Local
installs are unaffected. Values are clamped to the schema bounds, so a bad
digit in a Variable cannot prevent startup.

## Using an OpenAI-compatible model

On a host without Claude or Codex (Railway, for example), set
`BRAIN_PROVIDER=openai_compat` and an ordered provider chain:

```dotenv
OPENAI_COMPAT_PROVIDERS=[{"name":"agentrouter","base_url":"https://agentrouter.org/v1","api_key":"...","model":"gpt-5.6-sol"},{"name":"openrouter","base_url":"https://openrouter.ai/api/v1","api_key":"...","model":"meta-llama/llama-3.3-70b-instruct:free"},{"name":"nvidia","base_url":"https://integrate.api.nvidia.com/v1","api_key":"...","model":"meta/llama-3.3-70b-instruct"}]
OPENAI_COMPAT_TIMEOUT=60
OPENAI_COMPAT_MIN_INTERVAL=1
```

A semicolon shorthand is also accepted:
`name|base_url|api_key|model;name2|base_url2|key2|model2`. The legacy
`OPENAI_COMPAT_BASE_URL`, `_API_KEY`, `_MODEL` and `_FALLBACK_MODELS` variables
still work as a single provider.

Every entry has its own key and model(s). Requests use an explicit timeout,
are throttled to a configurable minimum interval, retry transient failures
with backoff, and move to the **next provider** after an auth failure, rate
limit, missing model or exhausted retry. AgentRouter
(`https://agentrouter.org/v1`), OpenRouter (`https://openrouter.ai/api/v1`),
NVIDIA (`https://integrate.api.nvidia.com/v1`) and Groq
(`https://api.groq.com/openai/v1`) all speak this protocol. Usage is recorded
as `openai_compat` in `sellbird usage`.

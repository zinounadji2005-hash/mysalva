# Deploying Sellbird on Railway

Railway runs the same image as Docker, but with the dashboard in **hosted**
mode. The dashboard binds `0.0.0.0` on the port Railway injects as `$PORT`,
and the repository's `railway.json` sets the start command and health check.
The Dockerfile entrypoint prepares the mounted volume, drops to the non-root
user and then runs the command; `startCommand` only supplies its arguments —
do not repeat `python -m sellbird`.

> Hosted mode relaxes the dashboard's Host/Origin checks because a Railway
> proxy supplies its own hostname. Keep the generated dashboard token private
> and terminate HTTPS at the proxy. Local installs still refuse non-loopback
> binds unless `--hosted` is passed explicitly.

## Deploy

1. Push this repository to GitHub and create a Railway service from it.
   Railway detects `Dockerfile` and `railway.json`; no `railway.toml` is needed.
2. Add a **volume** to the service and mount it at `/data`.
3. Set the three **bootstrap** variables first; the rest can be entered from
   inside the dashboard under **Set up → Hosted variables** (never in the repo):

   | Variable | Value |
   |---|---|
   | `DATA_DIR` | `/data` |
   | `SELLBIRD_HOME` | `/app` (already set in the image) |
   | `SELLBIRD_HOSTED` | `1` (required before the dashboard can save to the volume) |
   | `PUBLIC_DASHBOARD_HOST` | your Railway public hostname, without `https://` or a port |
   | `BRAIN_PROVIDER` | `openai_compat` (never Claude/Codex on a headless box) |
   | `EMAIL_PROVIDER` | `smtp` for Zoho/any SMTP+IMAP mailbox (or `gmail` / `microsoft`) |
   | `OPENAI_COMPAT_PROVIDERS` | JSON fallback chain, one line (see below) |
   | `TELEGRAM_BOT_TOKEN` | bot token for the human match handoff |
   | `TELEGRAM_CHAT_ID` | private chat that receives handoffs |
   | `MATCHMAKING_ENABLED` | `true` |
   | `MATCHMAKING_AUTONOMOUS` | `true` only after the dry run succeeds |
   | `MATCHMAKING_AGENCY_MARGIN_PCT` | `25` (or 20–30) |
   | `SELLBIRD_AUTOSTART` | `1` to start the heartbeat when the dashboard boots |

   The dashboard's **Hosted variables** screen writes to `/data/.env` on the
   mounted volume, so those values survive a redeploy. Secrets are never
   echoed back: an empty secret field means "keep what is saved". Stop and
   start the engine after saving. `DATA_DIR`, `SELLBIRD_HOSTED` and Railway's
   own `PORT` must stay as service Variables because the app needs them
   before it can read that file.

   Add only the mail/discovery keys you actually use (see `.env.example`).
   Railway injects `PORT`; do not hard-code it. Legacy
   `OPENAI_COMPAT_BASE_URL` / `_API_KEY` / `_MODEL` still work as a
   single-provider chain.

   `OPENAI_COMPAT_PROVIDERS` is ordered: an auth failure, rate limit, missing
   model or exhausted retry on one provider moves the request to the next.
   Each entry needs `base_url`, `api_key` and `model`; `fallback_models` is
   optional. AgentRouter uses `https://agentrouter.org/v1`, OpenRouter
   `https://openrouter.ai/api/v1`, NVIDIA
   `https://integrate.api.nvidia.com/v1` and Groq
   `https://api.groq.com/openai/v1`:

   ```json
   [
     {"name":"agentrouter","base_url":"https://agentrouter.org/v1","api_key":"...","model":"gpt-5.6-sol"},
     {"name":"openrouter","base_url":"https://openrouter.ai/api/v1","api_key":"...","model":"meta-llama/llama-3.3-70b-instruct:free"},
     {"name":"nvidia","base_url":"https://integrate.api.nvidia.com/v1","api_key":"...","model":"meta/llama-3.3-70b-instruct"}
   ]
   ```

   Put that JSON on one line in the Railway Variable field. Never paste keys
   into chat or commit them.

4. Fill in **Your company** in the dashboard (or run
   `railway run sellbird train --provider openai_compat <your-site-url>`).
   Company/product settings are saved to `/data/sellbird.local.yaml`, so they
   survive redeploys. Claude/Codex subscriptions are local-only; a hosted box
   has no CLI login.
5. Open the service's public HTTPS URL. The unlock link printed in the logs
   carries the dashboard token in a URL fragment; store it in a password
   manager and never paste it into an issue or chat.

## Persistent state

`DATA_DIR=/data` puts the SQLite database, OAuth tokens, logs, dashboard
tokens, trained skills and `sellbird.local.yaml` on the mounted volume.
Without the volume, a redeploy loses them. The image's entrypoint fixes the
volume's ownership as root, then drops to the non-root `sellbird` user, so a
root-owned Railway volume does not need a manual `chmod`. The tracked
`sellbird.yaml` template stays in the image under `/app` and is never edited.

To rotate the exposed dashboard token:

```bash
railway run rm -f /data/dashboard-token
railway restart
```

## Health and safety checks

`railway.json` uses `healthcheckPath: /`, which is the one public dashboard
route. The Dockerfile health check also connects to `127.0.0.1:$PORT`, so a
local `docker run` works without Railway's HTTP health check.

Before enabling autonomous work, verify a safe run. It writes nothing and
sends nothing:

```bash
railway run sellbird matchmaking run --dry-run
railway run sellbird matchmaking status --dry-run
```

Then set `MATCHMAKING_ENABLED=true` (and only later
`MATCHMAKING_AUTONOMOUS=true`) in Railway Variables, plus
`SELLBIRD_AUTOSTART=1` if you want the engine up as soon as the dashboard
boots. The dashboard also autostarts when both matchmaking switches are on.
See [matchmaking](matchmaking.md) for the human handoff gate. Existing
installs keep their behaviour while both switches are false.

## Cost notes

The stack is one small Python container, one volume, and paid API calls only
when you enable them. No worker fleet, no hosted database and no background
queue are required. Discovery sources without keys (OpenStreetMap, Hacker
News) remain free; the OpenAI-compatible provider, email verification and
TinyFish/Serper are opt-in. Daily caps, quiet hours and warm-up are enforced
in the same process, so a hosted install cannot multiply cost by scaling out.

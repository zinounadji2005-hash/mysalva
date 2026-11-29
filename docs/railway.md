# Deploying Sellbird on Railway

Railway runs the same image as Docker, but with the dashboard in **hosted**
mode. The dashboard binds `0.0.0.0` on the port Railway injects as `$PORT`,
and the repository's `railway.json` sets the start command and health check.
The Dockerfile already defines `ENTRYPOINT ["python", "-m", "sellbird"]`, so
`startCommand` only supplies its arguments — do not repeat the module path.

> Hosted mode relaxes the dashboard's Host/Origin checks because a Railway
> proxy supplies its own hostname. Keep the generated dashboard token private
> and terminate HTTPS at the proxy. Local installs still refuse non-loopback
> binds unless `--hosted` is passed explicitly.

## Deploy

1. Push this repository to GitHub and create a Railway service from it.
   Railway detects `Dockerfile` and `railway.json`; no `railway.toml` is needed.
2. Add a **volume** to the service and mount it at `/data`.
3. Set these variables in the Railway dashboard (never in the repo):

   | Variable | Value |
   |---|---|
   | `DATA_DIR` | `/data` |
   | `SELLBIRD_HOME` | `/app` (already set in the image) |
   | `SELLBIRD_HOSTED` | `1` (enables hosted bind even if the start command is overridden) |
   | `PUBLIC_DASHBOARD_HOST` | your Railway public hostname, without `https://` or a port |
   | `TELEGRAM_BOT_TOKEN` | bot token for the human match handoff |
   | `TELEGRAM_CHAT_ID` | private chat that receives handoffs |
   | `OPENAI_COMPAT_BASE_URL` | e.g. `https://api.openai.com/v1` |
   | `OPENAI_COMPAT_API_KEY` | key for that endpoint |
   | `OPENAI_COMPAT_MODEL` | model to use |
   | `OPENAI_COMPAT_FALLBACK_MODELS` | optional comma-separated fallbacks |

   Add only the mail/discovery keys you actually use (see `.env.example`).
   Railway injects `PORT`; do not hard-code it.

4. Set `brain.provider: openai_compat` in the deployed `sellbird.yaml`, or run
   `railway run sellbird train --provider openai_compat <your-site-url>`.
   Claude/Codex subscriptions are local-only; a hosted box has no CLI login.
5. Open the service's public HTTPS URL. The unlock link printed in the logs
   carries the dashboard token in a URL fragment; store it in a password
   manager and never paste it into an issue or chat.

## Persistent state

`DATA_DIR=/data` puts the SQLite database, OAuth tokens, logs and dashboard
tokens on the mounted volume. Without the volume, a redeploy loses them. The
image's entrypoint fixes the volume's ownership as root, then drops to the
non-root `sellbird` user, so a root-owned Railway volume does not need a manual
`chmod`. The config, prompts and skills live in the image under `/app`; train
once and back up `sellbird.local.yaml` from `/app` as well if you customise it.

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

Then set `matchmaking.enabled: true` (and only later
`matchmaking.autonomous: true`) in the deployed config. See
[matchmaking](matchmaking.md) for the human handoff gate. Existing installs
keep their behaviour while both switches are false.

## Cost notes

The stack is one small Python container, one volume, and paid API calls only
when you enable them. No worker fleet, no hosted database and no background
queue are required. Discovery sources without keys (OpenStreetMap, Hacker
News) remain free; the OpenAI-compatible provider, email verification and
TinyFish/Serper are opt-in. Daily caps, quiet hours and warm-up are enforced
in the same process, so a hosted install cannot multiply cost by scaling out.

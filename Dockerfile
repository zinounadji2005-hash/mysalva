FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SELLBIRD_HOME=/app

# System deps (curl for the Claude CLI installer; libatomic1 for Playwright's
# Node driver; gosu to drop root after preparing the mounted volume)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates libatomic1 gosu \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python deps first (cached layer — rebuilds only when requirements change),
# then Chromium + its system libraries in the same layer cleanup pass.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Match the checkout owner on Linux. The entrypoint drops to this user after
# fixing volume ownership, so the long-running process is still non-root.
ARG SELLBIRD_UID=1000
ARG SELLBIRD_GID=1000
RUN test "$SELLBIRD_UID" -gt 0 && test "$SELLBIRD_GID" -gt 0 \
    && groupadd --gid "$SELLBIRD_GID" sellbird \
    && useradd --create-home --uid "$SELLBIRD_UID" --gid "$SELLBIRD_GID" sellbird \
    && mkdir -p /app/data \
    && chown -R sellbird:sellbird /app /ms-playwright

# Railway mounts volumes root-owned. Prepare DATA_DIR as root, then drop
# privileges. Accept both app subcommands and arbitrary `railway run` commands.
RUN printf '%s\n' \
    '#!/bin/sh' \
    'set -e' \
    'DATA_DIR="${DATA_DIR:-/app/data}"' \
    'mkdir -p "$DATA_DIR"' \
    'chown -R sellbird:sellbird "$DATA_DIR"' \
    'chmod 700 "$DATA_DIR"' \
    'case "${1:-}" in' \
    '  sellbird) shift; exec gosu sellbird python -m sellbird "$@" ;;' \
    '  python|python3|sh|bash|rm|ls|cat|mkdir|touch|env|printf) exec gosu sellbird "$@" ;;' \
    '  *) exec gosu sellbird python -m sellbird "$@" ;;' \
    'esac' \
    > /usr/local/bin/sellbird-entrypoint \
    && chmod +x /usr/local/bin/sellbird-entrypoint

# Copy project (config/prompts are typically bind-mounted over these at runtime)
COPY --chown=sellbird:sellbird sellbird/ sellbird/
COPY --chown=sellbird:sellbird prompts/ prompts/
COPY --chown=sellbird:sellbird skills/ skills/
COPY --chown=sellbird:sellbird sellbird.yaml .

USER sellbird
ENV PATH="/home/sellbird/.local/bin:${PATH}"

# Claude Code CLI, installed as the runtime user so ~/.local/bin is correct.
# Download separately so fetch failures cannot be hidden by a shell pipeline.
# Fail the build if installation or Sellbird's CLI isolation check fails.
RUN installer="$(mktemp)" \
    && curl -fsSL https://claude.ai/install.sh -o "$installer" \
    && bash "$installer" \
    && rm "$installer" \
    && python -c "from sellbird.claude_runtime import check_cli; print(check_cli())"

# The entrypoint needs root only long enough to chown the mounted volume.
USER root

# Healthy = the dashboard is accepting connections on the port Railway gave
# us. Hosted mode binds 0.0.0.0, which still answers on loopback; a local
# container keeps its 127.0.0.1 bind. The heartbeat loop starts from the
# dashboard on demand, so database activity is not a liveness signal here.
HEALTHCHECK --interval=1m --timeout=10s --start-period=1m --retries=3 \
  CMD python -c "import os,socket; p=int(os.getenv('PORT','5555')); socket.create_connection(('127.0.0.1', p), timeout=5).close()"

# WebUI first: `docker run` serves the dashboard; it starts/stops the
# heartbeat loop itself. Any arguments replace the default command, so
# `railway run sellbird matchmaking status` runs the CLI, while
# `railway run rm -f /data/dashboard-token` runs the shell command as-is.
ENTRYPOINT ["/usr/local/bin/sellbird-entrypoint"]
CMD ["dashboard"]

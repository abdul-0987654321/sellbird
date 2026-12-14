FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SELLBIRD_HOME=/var/data/sellbird

# System deps, gosu (for dropping privileges after chowning the Render disk),
# libatomic1 (needed by Playwright's bundled driver), and Node.js 22 LTS.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates gnupg gosu libatomic1 \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
       | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" \
       > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && npm install -g @anthropic-ai/claude-code@latest \
    && npm cache clean --force \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python deps first (cached layer), then Playwright Chromium + system libs.
COPY requirements.txt .
RUN pip install --no-cache-dir setuptools \
    && pip install --no-cache-dir -r requirements.txt \
    && apt-get update \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Runtime non-root user + persistent disk mount point.
ARG SELLBIRD_UID=1000
ARG SELLBIRD_GID=1000
RUN test "$SELLBIRD_UID" -gt 0 && test "$SELLBIRD_GID" -gt 0 \
    && groupadd --gid "$SELLBIRD_GID" sellbird \
    && useradd --create-home --uid "$SELLBIRD_UID" --gid "$SELLBIRD_GID" sellbird \
    && mkdir -p /var/data/sellbird/data /var/data/.claude \
    && chown -R sellbird:sellbird /app /ms-playwright /var/data

# Copy application code and editable metadata so `sellbird` CLI works and
# `bundled_defaults()` can seed SELLBIRD_HOME on first boot.
COPY --chown=sellbird:sellbird pyproject.toml .
COPY --chown=sellbird:sellbird .env.example .
COPY --chown=sellbird:sellbird sellbird.yaml .
COPY --chown=sellbird:sellbird sellbird/ sellbird/
COPY --chown=sellbird:sellbird prompts/ prompts/
COPY --chown=sellbird:sellbird skills/ skills/
COPY --chown=sellbird:sellbird scripts/render_proxy.py scripts/render_proxy.py
COPY --chown=sellbird:sellbird start.sh /app/start.sh

RUN pip install --no-cache-dir --no-build-isolation --no-deps -e . \
    && chmod +x /app/start.sh

# Verify Claude CLI is installed and supports every isolation flag Sellbird requires.
RUN gosu sellbird claude --version \
    && gosu sellbird python -c "from sellbird.claude_runtime import check_cli; print(check_cli())"

EXPOSE 10000

HEALTHCHECK --interval=1m --timeout=10s --start-period=1m --retries=3 \
  CMD python -c "import os, socket; socket.create_connection(('127.0.0.1', int(os.environ.get('PORT', '10000'))), timeout=5).close()"

# Runs as root briefly in start.sh to fix /var/data ownership on Render Persistent Disks,
# then drops privileges to `sellbird` via gosu.
ENTRYPOINT ["/app/start.sh"]

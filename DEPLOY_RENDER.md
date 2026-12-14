# Deploying Sellbird 24/7 on Render

This guide deploys Sellbird as a single **always-on Render Web Service** backed by a **Render Persistent Disk** so your SQLite database, `sellbird.local.yaml`, Gmail/M365 tokens, dashboard token, and Claude Pro CLI credentials survive container restarts and redeploys.

---

## 1. Before You Push to GitHub

1. Push this repo to a **private** GitHub repository.
2. Verify `.gitignore` keeps secrets out of git (`git status` should never show `.env`, `.venv/`, `data/`, `*.db`, `*.log`, `.claude/`, `.claude.json`, or `sellbird.local.yaml`).

---

## 2. Render Service & Plan Settings

You can deploy via **Blueprint** (auto-reads `render.yaml`) or **Manual Web Service**:

- **Service type:** Web Service
- **Runtime:** Docker (`./Dockerfile`)
- **Instance Plan:** **Starter** (or higher). Do **not** use the Free plan — Free instances spin down after 15 minutes of inactivity and do not support Persistent Disks.
- **Health Check Path:** `/`
- **Persistent Disk:**
  - **Name:** `sellbird-data`
  - **Mount Path:** `/var/data`
  - **Size:** `5 GB` (minimum `1 GB` works; `5 GB` leaves plenty of room for SQLite history and logs)

> **Why `/var/data` matters:** `start.sh` sets `SELLBIRD_HOME=/var/data/sellbird` and symlinks `~/.claude` and `~/.claude.json` onto `/var/data/.claude` and `/var/data/.claude.json`. Nothing is lost on restarts or deploys.

---

## 3. Environment Variables (Render → Environment Tab)

Set these in the Render dashboard under **Environment**:

### Required runtime paths (already in `render.yaml`)
- `SELLBIRD_HOME=/var/data/sellbird`
- `RENDER_DISK_PATH=/var/data`
- `DASHBOARD_INTERNAL_PORT=5555`

### Email provider (pick ONE)
- **Gmail / Google Workspace OAuth (recommended for `<50` cold/day):**
  - `GMAIL_CLIENT_ID`
  - `GMAIL_CLIENT_SECRET`
- **OR SMTP + IMAP (Fastmail, AgentMail, Workspace App Password, etc.):**
  - `SMTP_HOST`, `SMTP_PORT` (`587`), `SMTP_USERNAME`, `SMTP_PASSWORD`
  - `IMAP_HOST`, `IMAP_PORT` (`993`), `IMAP_USERNAME`, `IMAP_PASSWORD`

### Email verification (strongly recommended)
Without a verifier key, found emails stay marked `guess` and Sellbird will never send to them:
- `REOON_API_KEY` (600 free checks/month)
- Optional: `ZEROBOUNCE_API_KEY` (100 free/month — best for Microsoft 365 / Google Workspace catch-alls)
- Optional: `HUNTER_API_KEY` (25 free domain searches + 50 verifications/month)

### Optional discovery / search
- `SERPER_API_KEY` (2,500 free Google searches)
- `DATAFORSEO_LOGIN`, `DATAFORSEO_PASSWORD`

> **No Anthropic API key needed:** Sellbird uses the `claude` CLI on your Claude Pro/Max subscription.

---

## 4. Authenticate Claude CLI in Render Shell

Once the container is live (check **Logs** until you see `Render proxy listening on 0.0.0.0:10000`), open the **Shell** tab in your Render service.

### Option A — Sign in directly via Render Shell (recommended)
Run as the `sellbird` user so file permissions match the running service:

```bash
gosu sellbird claude login
```

1. `claude login` prints an OAuth URL.
2. Open that URL in your browser, sign into your **Claude Pro** account, and paste the authorization code back into Render Shell.
3. Verify it works:
   ```bash
   gosu sellbird claude -p "Reply with OK" --safe-mode
   ```

### Option B — Transfer your local Claude session
If your local machine already has a working Claude Pro session (`~/.claude/` and `~/.claude.json`), you can copy `~/.claude/.credentials.json` (and `~/.claude.json`) into `/var/data/.claude/` and `/var/data/.claude.json` (via `base64` paste in Render Shell) and run:

```bash
chown -R sellbird:sellbird /var/data/.claude /var/data/.claude.json
chmod 600 /var/data/.claude/.credentials.json /var/data/.claude.json
```

---

## 5. Train Sellbird, Confirm Signals & Open the Dashboard

In **Render Shell**:

1. **Train on your company website** (creates `/var/data/sellbird/sellbird.local.yaml` with `require_approval: true` and `max_daily_claude_percent: 80` by default):
   ```bash
   gosu sellbird sellbird train https://your-website.com
   ```
   *(If you use SMTP instead of Gmail, ensure `channels.email.provider: "smtp"` is set in `/var/data/sellbird/sellbird.local.yaml`.)*

2. **Confirm free buying signals:**
   ```bash
   gosu sellbird sellbird signals --confirm free
   ```

3. **If using Gmail OAuth**, authenticate your mailbox (or copy `gmail_token.json` from local `data/gmail_token.json` into `/var/data/sellbird/data/gmail_token.json`):
   ```bash
   gosu sellbird sellbird gmail auth
   ```
   *(Note: Google Desktop OAuth opens a localhost callback URL; if running headless on Render, running `sellbird gmail auth` locally once and copying `data/gmail_token.json` to `/var/data/sellbird/data/gmail_token.json` is easiest.)*

4. **Get your Dashboard unlock URL:**
   ```bash
   gosu sellbird sellbird dashboard --url
   ```
   Take the `#token=...` fragment from that output and open:
   ```text
   https://<your-service-name>.onrender.com/#token=<YOUR_TOKEN>
   ```

Once trained, `start.sh`'s background supervisor automatically starts `sellbird run` within 30 seconds — and **human-in-the-loop approval remains ON** (`require_approval: true`), so nothing sends until you approve drafts in the **Outbound** tab.

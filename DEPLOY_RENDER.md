# Deploying Sellbird on Render (Free Tier or Paid)

This guide deploys Sellbird as a single Render Web Service (`Dockerfile` + `start.sh` + `scripts/render_proxy.py`).

> **Important note for Render Free tier (no Persistent Disk):**
> - Render Free instances do **not** support Persistent Disks. Whenever Render redeploys, restarts, or recycles the container, files under `/var/data` (SQLite database, `sellbird.local.yaml`, `gmail_token.json`, `dashboard-token`, and `.claude` login) are wiped and must be re-initialized.
> - Render Free instances normally sleep after 15 minutes with no inbound HTTP traffic. `scripts/render_proxy.py` includes an automatic **4-minute self-ping** (`SELF_PING_INTERVAL_SECONDS=240`) against `RENDER_EXTERNAL_URL` to help keep the instance awake between requests (within Render's monthly free hours limit).
> - For true 24/7 persistence across restarts, switch `plan: starter` and uncomment `disk:` in `render.yaml`.

---

## 1. Render Service Settings

- **Service type:** Web Service
- **Runtime:** Docker (`./Dockerfile`)
- **Instance Plan:** **Free** (matches `render.yaml`) — or **Starter** + Persistent Disk at `/var/data` for persistent storage
- **Health Check Path:** `/`

---

## 2. Environment Variables (Render → Environment Tab)

### Required runtime settings (already in `render.yaml`)
- `SELLBIRD_HOME=/var/data/sellbird`
- `RENDER_DISK_PATH=/var/data`
- `DASHBOARD_INTERNAL_PORT=5555`
- `SELF_PING_ENABLED=true`
- `SELF_PING_INTERVAL_SECONDS=240`

### Option A — Gmail / Google Workspace OAuth
- `GMAIL_CLIENT_ID`
- `GMAIL_CLIENT_SECRET`

**Where to get them:**
1. Open [Google Cloud Console](https://console.cloud.google.com) → create a project.
2. Enable **Gmail API** (**APIs & Services → Library**).
3. Configure **OAuth consent screen** and add your Gmail under **Test users**.
4. **Credentials → Create Credentials → OAuth client ID** → type **"Desktop app"** → copy Client ID and Client Secret.

### Email Verification (strongly recommended)
Without an email verifier key, Sellbird marks discovered addresses as `guess` and never sends to them:
- `REOON_API_KEY` — Reoon email verifier (600 free checks/month). Get it at `https://www.reoon.com/email-verifier/` → Dashboard → **API**.
- Optional extras: `ZEROBOUNCE_API_KEY` (100 free/month), `HUNTER_API_KEY` (25 free domain searches/month).

> **No Anthropic API key needed:** Sellbird runs via the `claude` CLI on your Claude Pro/Max subscription.

---

## 3. Authenticate & Train in Render Shell

Once the service is **Live**, open the **Shell** tab in Render:

```bash
gosu sellbird claude login
gosu sellbird sellbird train https://your-website.com
gosu sellbird sellbird signals --confirm free
```

If using Gmail OAuth, authorize Gmail (or copy `data/gmail_token.json` from local into `/var/data/sellbird/data/gmail_token.json`):
```bash
gosu sellbird sellbird gmail auth
```

Then print your Dashboard unlock token:
```bash
gosu sellbird sellbird dashboard --url
```
Open `https://<your-service-name>.onrender.com/#token=<YOUR_TOKEN>`.

Once trained, `start.sh` automatically starts `sellbird run` in the background, and human-in-the-loop approval stays **ON** (`require_approval: true`) so nothing sends without your OK.

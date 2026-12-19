# 24/7 Linux VPS Deployment Guide (Docker Compose)

This guide walks through deploying the Stage 2 **Giveaway Ticket Auditor** Discord bot onto any Linux VPS (`amd64` or `arm64` — e.g., Oracle Cloud Always Free ARM, Hetzner Cloud, or DigitalOcean) with Git-based code updates, automated SQLite backups, and zero-downtime Ticket Tool cookie refreshes.

---

## Recommended VPS Specs

- **OS:** Ubuntu 24.04 LTS or Debian 12 (64-bit, `amd64` or `arm64`)
- **RAM:** **2 GB+ recommended** (1 GB works with a 2 GB swap file because idle Playwright Chromium automatically shuts down after 15 minutes, dropping idle RAM to ~50 MB)
- **Disk:** 10 GB+ (container image + Chromium is ~1.5 GB; Docker logs are capped at 50 MB via `json-file` rotation)
- **Open inbound ports:** **None required** (the bot uses outbound Discord WebSockets + HTTPS only; healthcheck is local inside Docker)

---

## 1. Push This Repo to a Private GitHub Repository (Local PC)

`.gitignore` already excludes `.env`, `secrets/tickettool-auth.json`, `data/auditor.db`, `audits/*.json`, `reports/*.md`, and `backups/*` so secrets and live VPS data are never committed.

```powershell
# Confirm no secrets or runtime data are staged
git status

# Create your initial commit and push to a PRIVATE GitHub repo
git add .
git commit -m "Initial commit: Stage 1 + Stage 2 Discord bot with Docker 24/7 hosting"
git remote add origin git@github.com:<your-username>/giveaway-ticket-auditor.git
git push -u origin main
```

---

## 2. Install Docker Engine & Compose on the Linux VPS

SSH into your VPS (`ssh ubuntu@<VPS_IP>`):

```bash
# Install Docker Engine + Compose plugin (official script for Ubuntu/Debian)
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"

# Log out and back in (or run `newgrp docker`) so group changes take effect
newgrp docker
docker --version
docker compose version
```

*(Optional, recommended on 1 GB RAM VPS only)* Add a 2 GB swap file so Chromium spikes never trigger OOM:

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

---

## 3. Clone the Repository on the VPS

```bash
cd ~
git clone git@github.com:<your-username>/giveaway-ticket-auditor.git
cd giveaway-ticket-auditor
```

*(Tip: use an SSH deploy key or fine-grained GitHub Personal Access Token for read-only pulls on the VPS.)*

---

## 4. Migrate `.env`, Cookies, and Existing Audits (From Local PC)

Make sure your local bot is **stopped** first (so two instances don't fight over the same Discord token), then run the one-time migration helper from your Windows PC:

```powershell
.\scripts\sync-initial-state.ps1 -VpsHost ubuntu@<VPS_IP>
# Optional custom SSH key or path:
# .\scripts\sync-initial-state.ps1 -VpsHost ubuntu@<VPS_IP> -KeyPath ~\.ssh\my_key -RemoteDir ~/giveaway-ticket-auditor
```

This checkpoints local SQLite WAL, copies `.env`, `secrets/tickettool-auth.json`, `data/`, `audits/*.json`, and `reports/*.md`, and locks down `chmod 600` permissions on the VPS.

---

## 5. Build and Start the 24/7 Bot on the VPS

```bash
cd ~/giveaway-ticket-auditor
docker compose up -d --build
```

Verify startup and health (status switches from `starting` to `healthy` within ~60 seconds):

```bash
docker compose ps
docker compose logs -f --tail=100
```

In Discord, run `/auth-status` to verify:
- Ticket Tool cookies show `✅ Present` with expiry countdown
- Total audited tickets match your migrated audits
- Daily backup date is recorded (auto-created in `~/giveaway-ticket-auditor/backups/`)

---

## 6. Day-2 Operations

### Deploying Code Updates

Because live runtime data (`data/`, `audits/`, `reports/`, `backups/`, `secrets/`) is gitignored and bind-mounted, updates are always conflict-free:

```bash
cd ~/giveaway-ticket-auditor
git pull
docker compose up -d --build
```

> **Note:** Slash commands are automatically re-synced only when command definitions change (tracked by SHA-256 hash in SQLite `bot_meta`), preventing Discord sync rate-limits on restarts. To force a manual re-sync once, run with `FORCE_SYNC_COMMANDS=true` in `.env` and restart.

### Refreshing Ticket Tool Cookies (When Expiring or Expired)

You'll get an actionable alert in `#audit-logs` **48 hours before** persistent Ticket Tool cookies expire (and immediately if Ticket Tool returns `Login Required`).

From your local Windows PC, run:

```powershell
.\scripts\push-auth.ps1 -VpsHost ubuntu@<VPS_IP>
```

1. Chromium opens locally on your PC -> complete **Login with Discord** -> press `ENTER`.
2. The script validates `secrets/tickettool-auth.json` and uploads it atomically over SCP (`chmod 600`, never touching Discord CDN).
3. Within **30 seconds**, the running container detects the updated file, posts `✅ Fresh Ticket Tool cookies detected!` in `#audit-logs`, and automatically resumes any `auth_blocked` jobs — **no container restart needed**.

### Restoring a Daily SQLite Backup

Backups are created automatically once per UTC day in `~/giveaway-ticket-auditor/backups/auditor-YYYY-MM-DD.db` (7-day rolling retention):

```bash
cd ~/giveaway-ticket-auditor
docker compose down
cp backups/auditor-2026-12-19.db data/auditor.db
rm -f data/auditor.db-wal data/auditor.db-shm
docker compose up -d
```

### Elvebredd Firefox WebSocket Price Bridge (Tailscale + Auto-Tab)

Because Elvebredd blocks headless VPS browsers via Cloudflare, connect **Firefox** on your PC to the VPS bot using the pure Firefox Manifest V3 extension (`firefox_extension/`). It uses **WebSocket push (<100ms, 0 idle polling)** and opens a **silent background tab on demand**, closing it automatically after 45s idle (0 idle RAM).

1. **Enable the bridge + Tailscale on the VPS (`.env`):**
   Install Tailscale on both your VPS and Windows PC (free), then grab your VPS Tailscale IP (`tailscale ip -4`).
   Generate a random token:
   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
   Add to `~/giveaway-ticket-auditor/.env`:
   ```env
   PRICE_BRIDGE_ENABLED=true
   PRICE_BRIDGE_BIND_IP=<your-vps-tailscale-ip>
   PRICE_BRIDGE_PORT=8765
   PRICE_BRIDGE_TOKEN=<your_generated_token>
   PRICE_BRIDGE_WAIT_SECONDS=45
   ELVEBREDD_BOUNDARY_TTL_HOURS=24
   ELVEBREDD_STABLE_TTL_HOURS=72
   ```
   Rebuild/restart Docker: `docker compose up -d --build`. Port `8765` binds strictly to your private Tailscale interface (never public internet). *(Fallback if you skip Tailscale: leave `PRICE_BRIDGE_BIND_IP=127.0.0.1` and run `.\scripts\start-price-tunnel.ps1`.)*

2. **Package & Self-Sign the Firefox Extension (Permanent Install):**
   ```powershell
   .\scripts\build-firefox-extension.ps1
   ```
   - Upload `dist/elvebredd-price-bridge-firefox.zip` to [addons.mozilla.org/developers/](https://addons.mozilla.org/developers/) as **On your own (Unlisted)** — auto-signs in ~2 minutes for free.
   - Download the signed `.xpi` and drag it into Firefox to install permanently. *(To quick-test before signing, load `firefox_extension/manifest.json` via `about:debugging#/runtime/this-firefox`.)*

3. **Connect & Verify:**
   - Click the extension icon -> click **Grant Access** if prompted -> enter `http://<your-vps-tailscale-ip>:8765` + `PRICE_BRIDGE_TOKEN` -> click **Save & Connect**.
   - Click **Test Frost** with **no Elvebredd tab open** -> Firefox silently opens a background tab, reads `Frost Dragon (Normal FR)` in Shark mode, logs it, and closes the background tab after 45s idle.
   - If a ticket hits a cache miss while your PC is off, the VPS pauses it as `price_pending` and **auto-resumes** (0 repeat Gemini calls) the instant Firefox reconnects on boot (or when you run `/price`).

### Useful Docker Commands

```bash
docker compose ps                  # Check container uptime & health status
docker compose logs -f --tail=50   # Stream live logs
docker compose restart             # Graceful SIGTERM restart
docker stats --no-stream           # Check RAM/CPU (drops to ~50 MB when Chromium is idle)
```

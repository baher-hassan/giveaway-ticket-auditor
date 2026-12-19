# Giveaway Ticket Auditor

Automated local auditor for closed Roblox *Adopt Me!* giveaway and drop support tickets (`tickettool.xyz`) with live **Elvebredd** Shark/Frost value verification.

- **Stage 1 (Antigravity Local Skill):** Runs inside Antigravity at \$0 extra cost using the `audit-tickets` skill (`.agents/skills/audit-tickets/SKILL.md`), read-only browser access (`tickettool.xyz` + `elvebredd.com`), and the pure Python 3.13 stdlib helper CLI (`scripts/audit_tools.py`).
- **Stage 2 (Discord Bot — Implemented!):** Standalone `discord.py` bot (private server + User-Installable App right-click `Audit Ticket` context menu) powered by headless Playwright DOM extraction, SQLite WAL (`data/auditor.db`), deterministic `scripts/audit_tools.py` math, and a single-call Gemini Flash Free-Tier (`$0/month`) multimodal pipeline (~85–95% fewer tokens & ~10–30× faster).

---

## Workspace Layout

```text
giveaway-ticket-auditor/
├── .agents/skills/audit-tickets/SKILL.md   # Stage 1 Antigravity runbook
├── bot/                                    # Stage 2 Discord bot + Playwright + Gemini Flash
│   ├── __main__.py                         # Entry point (`py -m bot`)
│   ├── auth_login.py                       # One-time Ticket Tool Discord OAuth login helper
│   ├── browser_manager.py                  # Shared Playwright Chromium + per-domain rate limits
│   ├── config.py                           # Typed .env config loader
│   ├── discord_bot.py                      # User-App context menu, slash commands & #queue watcher
│   ├── elvebredd_client.py                 # Cache-first Elvebredd Shark/Value-Updates + Browser Bridge resolver
│   ├── embeds.py                           # Color-coded embeds & flagged-ticket thread chunks
│   ├── llm_auditor.py                      # 1-call Gemini Flash client + Free-Tier RPM/RPD limiter
│   ├── pipeline.py                         # Fetch -> Parse -> Gemini -> Elvebredd -> audit_tools
│   ├── price_bridge.py                     # Authenticated aiohttp WebSocket + HTTP bridge for Firefox
│   ├── prompts/audit_rubric.md             # Compact qualitative rubric (~2.2k tokens)
│   ├── storage.py                          # Persistent SQLite WAL store + tiered 24h/72h cache
│   ├── ticket_fetcher.py                   # Playwright iframe DOM + parallel pooled httpx image fetcher
│   └── transcript_parser.py                # Deterministic HTML pre-parser + Pillow image resizer
├── firefox_extension/                      # Pure Firefox MV3 WebSocket extension (on-demand background tab)
├── Dockerfile                              # Multi-arch (amd64/arm64) Python 3.13 + Playwright image
├── docker-compose.yml                      # 24/7 VPS Compose setup (volumes, healthcheck, log rotation)
├── DEPLOY.md                               # Step-by-step Linux VPS deployment & operations runbook
├── guidelines.md                           # Authoritative rules R1–R18 + Discord channel map
├── ROADMAP.md                              # Optional future optimizations & Phase 2 ideas
├── requirements.txt                        # Stage 2 Python dependencies
├── .env.example                            # Bot configuration template
├── schemas/audit-schema.json               # Strict JSON Schema (Draft 2020-12)
├── scripts/
│   ├── audit_tools.py                      # Pure stdlib Python CLI & importable library
│   ├── build-firefox-extension.ps1         # Validate & zip firefox_extension/ for Mozilla AMO signing
│   ├── push-auth.ps1                       # Local Ticket Tool login -> atomic SCP cookie upload to VPS
│   ├── start-price-tunnel.ps1              # Optional SSH loopback tunnel (fallback to Tailscale)
│   └── sync-initial-state.ps1              # One-time local -> VPS migration (.env, DB, audits, reports)
├── tests/
│   ├── test_audit_tools.py                 # Stage 1 deterministic core unittest suite
│   └── test_bot_components.py              # Stage 2 bot parser/storage/pipeline unittest suite
├── queue.txt                               # Optional drop-in URL queue (1 URL per line)
├── data/
│   ├── auditor.db                          # SQLite WAL database (auto-created, gitignored)
│   ├── audit-index.json                    # Channel ID deduplication index (shared Stage 1 & 2)
│   └── elvebredd-cache.json                # 24-hour Shark value cache (shared Stage 1 & 2)
├── audits/                                 # Validated per-ticket JSON records (<channel_id>.json)
└── reports/                                # Rendered Markdown batch reports
```

---

## Quick Start (Stage 1 — Antigravity)

1. Open `c:\Projects\giveaway-ticket-auditor` as your workspace folder in Antigravity so `.agents/skills/audit-tickets/SKILL.md` is auto-discovered.
2. Provide Ticket Tool transcript URLs either:
   - Directly in chat (e.g., *"Audit these tickets: https://tickettool.xyz/transcript/v1/..."*), or
   - Added one per line to `queue.txt` (then say *"Audit `queue.txt`"*).
3. On the first Ticket Tool link in a session, complete **Login with Discord** in the browser pane if prompted.
4. Review the generated `reports/YYYY-MM-DD_batch-NNN.md` and per-ticket `audits/<channel_id>.json`.

### CLI Quick Reference (Windows `py` / Linux `python3`)

```powershell
# Run automated unit tests
py -m unittest discover -s tests -v

# Deduplicate URLs against data/audit-index.json
py scripts/audit_tools.py parse-queue --urls https://tickettool.xyz/transcript/v1/...

# Read / write 24h Elvebredd cache (single or batched via stdin)
py scripts/audit_tools.py cache-get --item "Wild Boar" --variant N --potions R
py scripts/audit_tools.py cache-set --item "Wild Boar" --variant N --potions R --value 8.5
'[{"item":"Frost Dragon","variant":"Normal","potions":"FR"}]' | py scripts/audit_tools.py cache-get-batch --input -
'[{"item":"Frost Dragon","variant":"Normal","potions":"FR","shark_value":130.0}]' | py scripts/audit_tools.py cache-set-batch --input -

# Deterministic math check for R3-R6/R9/R14-R18 (auto-resolves cache, supports stdin '-')
py scripts/audit_tools.py evaluate-math --input math_payload.json

# Assemble full audit record from compact facts, validate & update index in one step
py scripts/audit_tools.py build-and-record --input compact_audit.json

# Or validate a full hand-built audit record & update data/audit-index.json
py scripts/audit_tools.py validate-and-record --audit-file scratch_audit.json --autofill-verdict

# Render scannable batch Markdown report
py scripts/audit_tools.py render-report --ticket-ids 1583306609730519060
```

---

## Quick Start (Stage 2 — Discord Bot)

1. **Create `.venv` and install dependencies:**
   ```powershell
   py -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\playwright.exe install chromium
   ```
2. **Discord Developer Portal setup:**
   - Create an application -> **Bot** tab -> copy token (`DISCORD_BOT_TOKEN`) and enable **Message Content Intent**.
   - **Installation** tab -> enable both **Guild Install** and **User Install**.
   - Invite the bot to your **private server** (Administrator) AND authorize it as a **User App** on your Discord account so you can right-click transcript messages in any server (`Apps -> Audit Ticket`).
3. **Configure `.env`:**
   - Copy `.env.example` to `.env` and fill in `DISCORD_BOT_TOKEN`, `PRIVATE_GUILD_ID`, `AUDIT_LOG_CHANNEL_ID`, `QUEUE_CHANNEL_ID`, `ALLOWED_USER_IDS`, and your free Google AI Studio `GEMINI_API_KEY`.
4. **One-time Ticket Tool login (saves cookies to `secrets/tickettool-auth.json`):**
   ```powershell
   .\.venv\Scripts\python.exe -m bot.auth_login
   ```
5. **Run the bot:**
   ```powershell
   .\.venv\Scripts\python.exe -m bot
   ```

### Discord Bot Triggers
- **Right-click any Ticket Tool transcript message -> `Apps -> Audit Ticket`:** Extracts the transcript URL (from text, embed, or link button) or `.html` attachment, replies **ephemerally** (invisible to others), and posts the color-coded embed (+ auto-thread for `FAIL` / `MINOR_FAIL` / `UNCLEAR`) in `#audit-logs`.
- **`/audit <url> [force]`** & **`/audit-batch <urls|file> [force]`**: On-demand single or batch auditing with Markdown report generation.
- **`/auth-status`**: Check Ticket Tool cookie health & expiry countdown, daily backup status, queue status, and today's Gemini Free Tier request/token usage.
- **`#queue` channel watcher**: Paste one or more `tickettool.xyz` URLs (or `.html` files) in your private server's `#queue` channel for automatic deduplication, status reactions (`⏳` -> `✅`/`⚠️`/`❌`), and `#audit-logs` posting.

---

## 24/7 Linux VPS Hosting (Docker)

Ready to deploy 24/7 on a Linux VPS (`amd64` or `arm64`)? Follow **[DEPLOY.md](DEPLOY.md)** for the full step-by-step setup:
- Multi-arch `Dockerfile` + `docker-compose.yml` (`restart: unless-stopped`, `init: true`, `shm_size: 512mb`, `json-file` log rotation, local heartbeat `HEALTHCHECK`).
- Automatic idle Chromium shutdown (15 min) + crash recovery, graceful `SIGTERM` handling, smart slash-command sync hashing, and daily online SQLite backups (`backups/`, 7-day retention).
- One-command cookie refresh (`scripts/push-auth.ps1`) with automatic detection & resume of paused jobs inside the container.

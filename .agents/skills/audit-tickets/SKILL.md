---
name: audit-tickets
description: >-
  Audit closed Discord Adopt Me giveaway and drop support tickets hosted on
  tickettool.xyz against guidelines.md and live Elvebredd Shark/Frost values.
  Use when the user asks to audit ticket transcripts, check staff giveaway
  tickets, or run queue.txt.
---

# Audit Giveaway Tickets (`tickettool.xyz` + `elvebredd.com`)

Follow this exact runbook whenever auditing Ticket Tool giveaway/drop support tickets. Always run Python commands from `c:\Projects\giveaway-ticket-auditor` using `py` (Python 3.13 stdlib only).

---

## Step 1 — Pre-Flight Deduplication

1. Collect any `tickettool.xyz` transcript URLs pasted in chat and/or listed in `queue.txt`.
2. Run the deduplication CLI **before opening any browser**:
   ```powershell
   py scripts/audit_tools.py parse-queue --urls <url1> <url2>
   ```
   (Or omit `--urls` to read only `queue.txt`.)
3. Report any `skipped_already_audited` or `duplicate_in_batch` URLs to the user. If `pending` is empty, stop without opening the browser unless the user explicitly asked to re-audit (`--force`).

---

## Step 2 — Read `guidelines.md` & Respect Browser Safety

Before evaluating any ticket, read `guidelines.md` so all 18 rules (`R1`–`R18`) and the exact Discord channel IDs are loaded in context.

**Strict Browser Rules:**
- **Read-only only.** Never click edit, delete, close, button controls, Discord invite links, or external links.
- **Allowed domains only:** `tickettool.xyz` and `elvebredd.com` (plus Discord OAuth solely when the user manually signs in).
- **Never navigate directly to `api.tickettool.xyz`** — it returns HTTP 403 (`Access Denied`). Always load the `https://tickettool.xyz/transcript/v1/...` URL.

---

## Step 3 — Transcript Extraction (Cross-Origin Iframe Protocol)

Process tickets in small batches of **1–3 tickets per browser run** (with 2–3 seconds pause between navigations) to prevent context bloat and rate limits.

1. Launch the `browser` subagent (`Model: "flash"`) with a **wide viewport (`1600x1000`)** so inline Discord attachments render large and sharp.
2. **One-Time Login Handling:** If `tickettool.xyz` displays `"Login Required"` / `"Login with discord"`, pause immediately and ask the user to sign in via the browser pane. Once the user confirms, resume the **same** subagent via `send_message` in the open tab.
3. **Cross-Origin Iframe Scrolling:**
   - `tickettool.xyz` wraps the entire transcript inside a cross-origin `https://api.tickettool.xyz` `<iframe>`. Do **not** waste steps trying DOM queries or clicks inside the cross-origin iframe.
   - Scroll smoothly top-to-bottom using `mouse.move` over the center of the iframe + overlapping `mouse.wheel` steps until the end-of-transcript embeds (`Ticket Closed` / `Transcript Saving`) are visible.
4. **Transcribe & Extract Signals:**
   - Transcribe every message (`M1..Mn`) with author name, `[BOT]` badge, timestamp, reply target, `(edited)` indicator, embed contents, and attachment descriptions.
   - **Edited Form Rule:** Ticket Tool shows only the **post-edit** text of `(edited)` messages. Evaluate the **final agreed terms** (post-edit form + staff's final giveaway draft) and do not treat earlier staff corrections to pre-edit text as contradictions.
   - Capture exact quotes for: final giveaway form, the `?gform2` embed `Roles:` line (if present), staff's giveaway announcement draft, staff's launch link (`https://discord.com/channels/1128017896648491068/<channel_id>/<message_id>`), closeout proofs link matching the expected/requested category (`1131385166238072883` Regular `#gw-proofs`, `1287769842237313054` VIP `#vip-gw-proofs`, `1256697803925749860` Staff `#staff-gw-proofs`) + its timestamp + whether the host replied + `closed_at` timestamp (`R16`/`R17`), mid-ticket `staff_response_gaps` (post-claim, pre-launch: from host's triggering message until staff delivers the next substantive step — placeholder acknowledgments do NOT reset the 24h clock; record advance notice or scheduled-start requests as `excused: true`, whereas `"no rush"` / `"whenever ur free"` and post-hoc apologies are NOT excuses) (`R18`), any *Giveaway Boat* / level quote, and any `"proof of hold"` confirmation.
   - **Main Staff Attribution:** Record only the **MAIN staff** who reviewed, drafted, held, or launched the ticket (do not list staff who only dropped in briefly to post a winner's ticket ID).
5. **Visual Image Verification:**
   - Inspect every attached screenshot at full clarity (`1600x1000` viewport).
   - If an image shows a broken image placeholder or Discord CDN expiry message, mark `EXPIRED_IMAGE` — **never** guess pet modifiers (`Normal`/`N`/`M`, `NP`/`F`/`R`/`FR`) or consent dates from chat text alone.
   - For Adopt Me inventory/trade screenshots (`INVENTORY`, `TRADE_HOLD`), list every donated pet's exact species, variant (`Normal`, `N`, `M`), potions (`NP`, `F`, `R`, `FR`), and quantity. Cropped single-tile icons and scribbled backpacks are allowed for now as long as the donated item is clearly legible.
   - For ping consent screenshots (`PING_CONSENT`), skip if it is a **self-ping** (host asking participants to ping the host themselves). Otherwise confirm it is **on Discord** (not WhatsApp/Roblox), shows explicit agreement to be pinged for a giveaway, and shows **`Today`** or today's clock time relative to launch day (`Yesterday`, `2 days ago`, `a week ago`, or any prior date is `FAIL` unless refreshed same-day).

---

## Step 4 — Batched Elvebredd Valuation & Deterministic Math (Per Chunk)

1. Collect every unique Adopt Me item across the **current chunk (1–3 tickets)** plus the reference pet `Frost Dragon` (`Normal`, **`FR`**) and check the 24h local cache in **one batch command** (using stdin `--input -` to avoid temp files):
   ```powershell
   '[{"item":"Frost Dragon","variant":"Normal","potions":"FR"},{"item":"Wild Boar","variant":"N","potions":"R"}]' | py scripts/audit_tools.py cache-get-batch --input -
   ```
   *(Single-item `cache-get` / `cache-set` remain available when checking only one item.)*
2. If `misses` is non-empty, look up **all missing/expired items for the entire chunk in a single read-only visit** to `elvebredd.com` (confirm **Shark** value mode is active, toggle exact variant + potions, skip detail pages unless `needs_value_updates_check == true` later), then save them all in **one batch write**:
   ```powershell
   '[{"item":"Frost Dragon","variant":"Normal","potions":"FR","shark_value":130.0}]' | py scripts/audit_tools.py cache-set-batch --input -
   ```
   - **Elvebredd Search Tips & Known Aliases:**
     - **Always search by the full item name** (e.g., search `"Throwback Egg"`, never a broad generic word like `"Egg"` which returns many results and slows lookup).
     - **Ride Potion (`Ride Pot`):** search `"ride-a-pet-potion"` / `"Ride A Pet Potion"` (`Ride A Pet Potion Forever`).
     - **Fly Potion (`Fly Pot`):** search `"fly-a-pet-potion"` / `"Fly A Pet Potion"` (`Fly A Pet Potion Forever`).
3. Run deterministic math for each ticket in the chunk via stdin (`--input -`) — `evaluate-math` automatically resolves `Frost Dragon (Normal FR)` and any `ADOPT_ME` items from `data/elvebredd-cache.json` (when `unit_shark_value` is omitted), parses Ticket Tool human timestamps (e.g., `"Dec 18, 2026 4:15 AM"` in local machine timezone) directly for `R17`, `R18`, and `ticket_age_hours`, and checks `R3`–`R6`, `R9`, `R14`–`R18`:
   ```powershell
   py scripts/audit_tools.py evaluate-math --input -
   ```
   *(Include `donor_roles`, `is_robux_gift_card_or_pass`, `unit_usd` at `$1 = 100 Robux`, closeout fields `is_completed_payout`, `gw_proofs_link`, `gw_proofs_posted_at`, `closed_at`, `host_replied_after_proofs`, and timeliness fields `staff_response_gaps` + optional `ticket_cancelled_without_launch`.)*
4. **Value Fluctuation Check (`needs_value_updates_check == true`):**
   - If the ticket is `> 24h` old and `evaluate-math` flags `needs_value_updates_check: true`, visit the pet's **Value Updates** history on `elvebredd.com` and compare against the ticket's launch/closed date.
   - If historical value confirms staff's placement on that date → override `R3 = PASS` with historical notes.
   - If historical value confirms staff was wrong on that date → `R3 = FAIL`.
   - If history cannot be verified → override `R3 = UNCLEAR`.
   - **Never** use Value Updates to waive an exact threshold (`0.39` Shark on the ticket date is always `FAIL`).

---

## Step 5 — Evaluate All 18 Rules, Record Per Chunk & Render Report

1. Evaluate the qualitative/visual rules (`R1`, `R2`, `R7`, `R8`, `R10`, `R11`, `R12`, `R13`) and verify any `R6` hold proof / historical `rule_overrides` against `guidelines.md`:
   - If `?gform2` `Roles:` is present and clears `< Level 10`, giveaway-ban, and VIP/Staff access, and triggers `(a)–(c)` are false, `R6` evaluates to **`PASS`** (do not mark `NOT_VISIBLE_IN_TRANSCRIPT` for open-ticket count, which is manually checked). Only mark `NOT_VISIBLE_IN_TRANSCRIPT` when `?gform2` was not run and chat doesn't reveal the roles.
2. Persist **every ticket in the current chunk immediately** before moving to the next chunk using `build-and-record --input -` (which auto-assembles the full 18-rule schema JSON from compact extracted facts, auto-fills deterministic rules `R3`–`R6`/`R9`/`R14`–`R18`, applies any explicit `rule_overrides`, enforces verdict rollup, saves `audits/<channel_id>.json`, and updates `data/audit-index.json`):
   ```powershell
   py scripts/audit_tools.py build-and-record --input -
   ```
   *(If you ever write a full schema JSON manually to `<Artifact Directory Path>/scratch/`, `validate-and-record --audit-file <path> --autofill-verdict` also remains supported — never leave temp files in `audits/`.)*
3. Once all pending chunks are recorded, render the Markdown batch report:
   ```powershell
   py scripts/audit_tools.py render-report --ticket-ids <id1>,<id2>,...
   ```
4. Reply concisely with the batch `PASS` / `MINOR_FAIL` / `FAIL` / `UNCLEAR` counts, highlight any `FAIL`, `MINOR_FAIL`, or `UNCLEAR` items, and link the generated `reports/YYYY-MM-DD_batch-NNN.md` file.

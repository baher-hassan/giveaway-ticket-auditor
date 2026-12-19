# Future Optimizations Roadmap (Optional)

This file tracks the **5 optional optimizations** intentionally deferred so Stage 1 stays simple and 100% accuracy-first. Revisit any of these if daily ticket volume grows significantly or when migrating to Stage 2 (standalone Discord bot + Playwright + Gemini API).

---

## 1. Shorter Transcript Signal Summaries & Compact Rules Cheat Sheet

- **Idea:**
  - Ask the browser subagent to extract only audit-relevant signals (timestamps, `?gform2` `Roles:`, final post-edit form, final staff draft, launch link, `#gw-proofs` link + host reply status, hold proof, image checks, and staff corrections) instead of transcribing every message (`M1..Mn`) verbatim.
  - Add a ~4–5 KB Stage 1 quick-reference cheat sheet focusing on qualitative rules (`R1`, `R2`, `R7`, `R8`, `R10`–`R13`) so the full 30.5 KB `guidelines.md` doesn't need to be loaded on every routine run.
- **Expected Gain:** ~40–60% fewer browser tokens/time on long tickets and ~6,000 fewer input tokens per session.
- **Trade-offs & Guardrails:**
  - *Accuracy risk:* Skipping too much chat could miss a subtle staff note (e.g., confirming a hold or mentioning a donor's level/role). Shortening rules could drop a rare false-positive exception.
  - *Mitigation:* Only skip obvious small talk (`"ty"`, `"join me"`), always flag any staff correction/role/hold mention, and keep `guidelines.md` as the authoritative reference for edge cases.
- **When to Adopt:** When auditing long 50+ message tickets regularly or hitting context/quota limits.

---

## 2. Tiered / Longer Elvebredd Cache TTL (3–7 Days for Non-Boundary Items)

- **Idea:** Keep a strict `24h` TTL for pets/items near rule boundaries (`0.4`, `3.5`, `5.0` Shark; `0.1` or `0.3` Frost) and allow a longer `72h–168h` TTL for items comfortably away from thresholds.
- **Expected Gain:** 2–3x fewer `elvebredd.com` refreshes across multi-day auditing.
- **Trade-offs & Guardrails:**
  - *Accuracy risk:* Sudden Adopt Me update spikes/drops could leave a cached value stale for a few days.
  - *Mitigation:* Keep `ttl_hours: 24` by default until lookup time becomes noticeable; only enable tiered TTL for clearly non-boundary values.
- **When to Adopt:** When auditing dozens of tickets across multiple days with repeated common pets.

---

## 3. Bulk-Fetching Elvebredd's Price Catalog Directly

- **Idea:** Populate `data/elvebredd-cache.json` in bulk once every 24h (via a single read-only fetch of Elvebredd's public calculator dataset if available, or a scheduled Playwright scrape job) instead of looking up misses manually during audits.
- **Expected Gain:** Near-100% cache hit rate (~0s Elvebredd lookup time during audits).
- **Trade-offs & Guardrails:**
  - *Maintenance risk:* If `elvebredd.com` changes its frontend bundle or API structure, a direct fetcher can break until updated.
  - *Mitigation:* Always keep the browser lookup flow as an automatic fallback.
- **When to Adopt:** Ideal for Stage 2 scheduled cron/systemd jobs, or if Stage 1 Elvebredd misses become frequent.

---

## 4. Parallel Ticket Auditing & Chunk Pipelining

- **Idea:** Overlap browser extraction of Chunk $N+1$ with auditing/recording Chunk $N$ (or run 2–3 concurrent workers in Stage 2).
- **Expected Gain:** Cuts wall-clock time on large batches (10+ tickets) roughly in half.
- **Trade-offs & Prerequisites:**
  - *Concurrency hazard:* `atomic_write_text()` in `scripts/audit_tools.py` currently uses a fixed sibling temp filename (`.{name}.tmp`) and JSON read-modify-write for `data/audit-index.json` and `data/elvebredd-cache.json`. Parallel writes without locking **will** collide or drop updates.
  - *Rate-limit risk:* Hitting `tickettool.xyz` too aggressively could trigger temporary blocks.
  - *Prerequisites before enabling:* Switch `atomic_write_text()` to unique temp files (`tempfile.NamedTemporaryFile`) + file locking (or SQLite WAL below), and enforce a per-domain 2–3 second rate limiter (`asyncio.Semaphore`).
- **When to Adopt:** When routinely auditing 15+ tickets per session or running a multi-ticket Stage 2 bot queue.

---

## 5. SQLite WAL Storage + Stage 2 Playwright DOM & Gemini Context Caching

- **Idea:**
  - **Storage:** Replace `data/audit-index.json` and `data/elvebredd-cache.json` with a single stdlib `sqlite3` database (`data/auditor.db` in WAL mode) for safe concurrent $O(1)$ reads/writes (with an optional JSON export command for human inspection/git diffs).
  - **Transcript Extraction:** In Stage 2 Playwright, pierce the `api.tickettool.xyz` iframe DOM directly (no scrolling/text screenshots), check `img.complete && img.naturalWidth > 0` programmatically for instant `EXPIRED_IMAGE` detection, and block fonts/CSS/avatars/analytics via `page.route()` (cutting page load bandwidth by 60–80%). Also test whether authenticated HTTP with persisted cookies + `Referer: https://tickettool.xyz/` can fetch transcript HTML directly without Chromium.
  - **Gemini API:** Use Gemini Context Caching on `guidelines.md` + `schemas/audit-schema.json` (75–90% input token savings) and model tiering (Flash by default, escalating to Pro only on `FAIL` / `UNCLEAR` nuanced rules).
- **Expected Gain:** 10–50x faster throughput at minimal API cost.
- **Trade-offs:**
  - SQLite `.db` files aren't plain-text readable in a simple editor like JSON.
  - DOM parsers require minor updates if Ticket Tool changes its HTML structure.
- **When to Adopt:** When building Stage 2 (standalone Discord bot / headless Linux VPS).

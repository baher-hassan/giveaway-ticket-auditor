# Workspace Rules — Giveaway Ticket Auditor

## Auto-Push and Deploy After Every Feature or Fix

Whenever you finish implementing a new feature or fixing a bug in this repository:

1. Run the full unit test suite (`.\.venv\Scripts\python.exe -m unittest discover -s tests -v`) and verify all tests pass.
2. Stage only intended source/test/doc changes (`git status` first — never commit `.env`, `secrets/`, or runtime `data/`), commit with a clear message, and push to `origin main`.
3. Deploy automatically to the VPS over SSH (`ubuntu@79.72.15.228`, `~/giveaway-ticket-auditor`):
   ```bash
   cd ~/giveaway-ticket-auditor && git pull && docker compose up -d --build
   ```
4. Verify the container is running cleanly (`docker compose ps` and recent startup logs) before replying.

Skip auto-push/deploy only if the user explicitly says not to push or deploy yet, or if tests fail.

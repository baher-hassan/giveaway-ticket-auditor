"""Interactive one-time Ticket Tool Discord OAuth login helper.

Run:
    .venv\\Scripts\\python.exe -m bot.auth_login
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.config import load_config


def inspect_auth_state(
    auth_path: Path,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return lightweight status + expiry metadata for a persisted Playwright storageState JSON."""
    if not auth_path.exists():
        return {
            "exists": False,
            "path": str(auth_path),
            "cookie_count": 0,
            "tickettool_cookies": 0,
            "modified_at": None,
            "mtime": None,
            "earliest_expiry_at": None,
            "hours_until_expiry": None,
            "is_expired": False,
        }
    try:
        ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        data = json.loads(auth_path.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or []
        tt_cookies = [
            c for c in cookies if "tickettool.xyz" in str(c.get("domain") or "").lower()
        ]
        raw_mtime = auth_path.stat().st_mtime
        mtime_iso = datetime.fromtimestamp(raw_mtime, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        # Inspect persistent cookie expiry timestamps (ignore session cookies where expires <= 0)
        expiries: list[float] = []
        for cookie in tt_cookies:
            exp = cookie.get("expires")
            if isinstance(exp, (int, float)) and exp > 0:
                expiries.append(float(exp))

        earliest_expiry_at: str | None = None
        hours_until_expiry: float | None = None
        is_expired = False
        if expiries:
            earliest_ts = min(expiries)
            earliest_dt = datetime.fromtimestamp(earliest_ts, tz=timezone.utc)
            earliest_expiry_at = earliest_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            hours_until_expiry = round((earliest_dt - ref_now).total_seconds() / 3600.0, 2)
            is_expired = hours_until_expiry <= 0.0

        return {
            "exists": True,
            "path": str(auth_path),
            "cookie_count": len(cookies),
            "tickettool_cookies": len(tt_cookies),
            "modified_at": mtime_iso,
            "mtime": raw_mtime,
            "earliest_expiry_at": earliest_expiry_at,
            "hours_until_expiry": hours_until_expiry,
            "is_expired": is_expired,
        }
    except Exception as exc:
        return {
            "exists": True,
            "path": str(auth_path),
            "error": str(exc),
            "cookie_count": 0,
            "tickettool_cookies": 0,
            "modified_at": None,
            "mtime": None,
            "earliest_expiry_at": None,
            "hours_until_expiry": None,
            "is_expired": False,
        }


async def run_interactive_login(auth_path: Path) -> None:
    """Open Chromium to tickettool.xyz so the user can sign in with Discord OAuth once."""
    from playwright.async_api import async_playwright

    auth_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"Launching Chromium for Ticket Tool login -> will save session to: {auth_path}")
    print("1. Complete 'Login with Discord' inside the browser window.")
    print("2. Once you see your Ticket Tool dashboard/account, return here and press ENTER.")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=False)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()
        await page.goto("https://tickettool.xyz/dashboard", wait_until="domcontentloaded")

        await asyncio.to_thread(input, "\nPress ENTER after logging into tickettool.xyz... ")

        await context.storage_state(path=str(auth_path))
        await browser.close()

    info = inspect_auth_state(auth_path)
    print(
        f"Saved storageState ({info['cookie_count']} cookies, "
        f"{info['tickettool_cookies']} on tickettool.xyz) to {auth_path}"
    )


def main() -> int:
    cfg = load_config(require_discord=False, require_gemini=False)
    asyncio.run(run_interactive_login(cfg.tickettool_auth_state))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

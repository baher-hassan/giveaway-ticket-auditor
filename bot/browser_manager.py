"""Shared async Playwright lifecycle manager with per-domain rate limiting."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

from bot.config import BotConfig

logger = logging.getLogger(__name__)

_BLOCKED_RESOURCE_TYPES = {"font", "media"}
_BLOCKED_URL_SUBSTRINGS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "cloudflareinsights.com",
    "twemoji.maxcdn.com",
    "cdn.discordapp.com/avatars/",
    "cdn.discordapp.com/emojis/",
    "cdn.discordapp.com/icons/",
    "cdn.discordapp.com/role-icons/",
    "cdn.discordapp.com/embed/avatars/",
)


class BrowserManager:
    """Manages a single lazy-initialized Playwright Chromium instance across scrapes."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self._playwright: Any = None
        self._browser: Any = None
        self._tickettool_context: Any = None
        self._tickettool_auth_mtime: float | None = None
        self._elvebredd_context: Any = None

        self._init_lock = asyncio.Lock()
        # Single shared Playwright operation lock enforces strict concurrency=1 across all scrapes
        self._browser_op_lock = asyncio.Lock()
        self._tickettool_lock = self._browser_op_lock
        self._elvebredd_lock = self._browser_op_lock
        self._last_tickettool_ts: float = 0.0
        self._last_elvebredd_ts: float = 0.0
        self._last_activity_ts: float = 0.0

    def _browser_is_alive(self) -> bool:
        if self._browser is None:
            return False
        is_connected = getattr(self._browser, "is_connected", None)
        if callable(is_connected):
            try:
                return bool(is_connected())
            except Exception:
                return False
        return True

    async def _ensure_browser(self) -> Any:
        async with self._init_lock:
            if self._browser_is_alive():
                return self._browser
            if self._browser is not None or self._playwright is not None:
                logger.warning(
                    "Playwright Chromium disconnected or crashed; tearing down and relaunching."
                )
                await self._close_unlocked()

            from playwright.async_api import async_playwright

            logger.info("Starting headless=%s Playwright Chromium browser", self.config.playwright_headless)
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=self.config.playwright_headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-default-apps",
                    "--no-first-run",
                ],
            )
            self._last_activity_ts = time.monotonic()
            return self._browser

    async def _install_route_filter(
        self,
        context: Any,
        *,
        block_stylesheets: bool = False,
        block_images: bool = False,
    ) -> None:
        async def _handle_route(route: Any) -> None:
            req = route.request
            res_type = req.resource_type
            url = req.url.lower()
            if res_type in _BLOCKED_RESOURCE_TYPES:
                await route.abort()
                return
            if block_stylesheets and res_type == "stylesheet":
                await route.abort()
                return
            if block_images and res_type == "image":
                await route.abort()
                return
            if any(part in url for part in _BLOCKED_URL_SUBSTRINGS):
                await route.abort()
                return
            await route.continue_()

        await context.route("**/*", _handle_route)

    async def get_tickettool_context(self) -> Any:
        """Return an authenticated Playwright context for tickettool.xyz, reloading if auth file changed."""
        auth_path: Path = self.config.tickettool_auth_state
        if not auth_path.exists():
            raise FileNotFoundError(
                f"Ticket Tool auth state not found at {auth_path}. "
                "Refresh locally via `scripts/push-auth.ps1` or `python -m bot.auth_login`."
            )

        current_mtime = auth_path.stat().st_mtime
        browser = await self._ensure_browser()
        self._last_activity_ts = time.monotonic()

        if self._tickettool_context is not None and self._tickettool_auth_mtime == current_mtime:
            return self._tickettool_context

        if self._tickettool_context is not None:
            try:
                await self._tickettool_context.close()
            except Exception:
                pass
            self._tickettool_context = None

        ctx_kwargs: dict[str, Any] = {
            "storage_state": str(auth_path),
            "viewport": {"width": 1600, "height": 1000},
        }
        if self.config.playwright_timezone_id:
            ctx_kwargs["timezone_id"] = self.config.playwright_timezone_id

        self._tickettool_context = await browser.new_context(**ctx_kwargs)
        # Keep stylesheets enabled: Ticket Tool's Vite SPA uses __vitePreload CSS chunks
        # and aborts mounting the api.tickettool.xyz transcript iframe if CSS fails to load.
        await self._install_route_filter(
            self._tickettool_context,
            block_stylesheets=False,
            block_images=True,
        )
        self._tickettool_auth_mtime = current_mtime
        return self._tickettool_context

    async def get_elvebredd_context(self) -> Any:
        """Return a clean read-only Playwright context for elvebredd.com."""
        browser = await self._ensure_browser()
        self._last_activity_ts = time.monotonic()
        if self._elvebredd_context is not None:
            return self._elvebredd_context

        ctx_kwargs: dict[str, Any] = {
            "viewport": {"width": 1440, "height": 900},
        }
        if self.config.playwright_timezone_id:
            ctx_kwargs["timezone_id"] = self.config.playwright_timezone_id

        self._elvebredd_context = await browser.new_context(**ctx_kwargs)
        await self._install_route_filter(self._elvebredd_context, block_stylesheets=False)
        return self._elvebredd_context

    async def acquire_tickettool_slot(self) -> asyncio.Lock:
        return self._browser_op_lock

    async def wait_tickettool_cooldown(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_tickettool_ts
        wait_for = self.config.tickettool_cooldown_seconds - elapsed
        if wait_for > 0:
            await asyncio.sleep(wait_for)
        self._last_tickettool_ts = time.monotonic()

    async def acquire_elvebredd_slot(self) -> asyncio.Lock:
        return self._browser_op_lock

    async def wait_elvebredd_cooldown(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_elvebredd_ts
        wait_for = self.config.elvebredd_cooldown_seconds - elapsed
        if wait_for > 0:
            await asyncio.sleep(wait_for)
        self._last_elvebredd_ts = time.monotonic()

    async def close_if_idle(self, *, now: float | None = None) -> bool:
        """Close Playwright Chromium when idle longer than `browser_idle_timeout_seconds` to free RAM."""
        timeout = self.config.browser_idle_timeout_seconds
        if timeout <= 0 or self._browser is None:
            return False
        if self._browser_op_lock.locked():
            return False

        ref_now = time.monotonic() if now is None else now
        if self._last_activity_ts > 0 and (ref_now - self._last_activity_ts) < timeout:
            return False

        async with self._init_lock:
            if self._browser is None:
                return False
            if self._browser_op_lock.locked():
                return False
            ref_now = time.monotonic() if now is None else now
            if self._last_activity_ts > 0 and (ref_now - self._last_activity_ts) < timeout:
                return False
            await self._close_unlocked()
            logger.info("Closed idle Playwright Chromium browser to free memory.")
            return True

    async def _close_unlocked(self) -> None:
        for ctx in (self._tickettool_context, self._elvebredd_context):
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass
        self._tickettool_context = None
        self._elvebredd_context = None
        self._tickettool_auth_mtime = None

        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None

        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    async def close(self) -> None:
        """Cleanly shut down all browser contexts and Playwright."""
        async with self._init_lock:
            await self._close_unlocked()

"""Elvebredd Shark/Frost valuation resolver with SQLite/JSON cache + Playwright fallback."""

from __future__ import annotations

import logging
import re
from typing import Any

from bot.browser_manager import BrowserManager
from bot.storage import AuditStore
from scripts import audit_tools

logger = logging.getLogger(__name__)

_SEARCH_ALIASES: dict[str, str] = {
    "ride pot": "Ride A Pet Potion Forever",
    "ride potion": "Ride A Pet Potion Forever",
    "r pot": "Ride A Pet Potion Forever",
    "r potion": "Ride A Pet Potion Forever",
    "ride-a-pet-potion": "Ride A Pet Potion Forever",
    "ride a pet potion": "Ride A Pet Potion Forever",
    "fly pot": "Fly A Pet Potion Forever",
    "fly potion": "Fly A Pet Potion Forever",
    "f pot": "Fly A Pet Potion Forever",
    "f potion": "Fly A Pet Potion Forever",
    "fly-a-pet-potion": "Fly A Pet Potion Forever",
    "fly a pet potion": "Fly A Pet Potion Forever",
}

_NUMBER_RE = re.compile(r"\b(\d+(?:\.\d+)?)\b")


def canonical_search_name(item_name: str) -> str:
    """Resolve known shorthand Adopt Me item names to exact Elvebredd search terms."""
    cleaned = item_name.strip()
    alias = _SEARCH_ALIASES.get(cleaned.lower())
    return alias if alias else cleaned


class ElvebreddClient:
    """Resolves Adopt Me Shark values from local cache first, then headless Playwright."""

    def __init__(self, store: AuditStore, browser_manager: BrowserManager) -> None:
        self.store = store
        self.browser_manager = browser_manager

    async def resolve_items(
        self,
        items: list[dict[str, Any]],
        *,
        ttl_hours: int = 24,
        include_frost_baseline: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Ensure all requested Adopt Me items (+ FR Frost Dragon) are freshly cached."""
        requested: list[dict[str, str]] = []
        seen_keys: set[str] = set()

        def _add(name: str, variant: str, potions: str) -> None:
            canon_name = canonical_search_name(name)
            norm_var = audit_tools.canonicalize_variant(variant)
            norm_pot = audit_tools.canonicalize_potions(potions)
            key = audit_tools.normalize_item_key(canon_name, norm_var, norm_pot)
            if key not in seen_keys:
                seen_keys.add(key)
                requested.append(
                    {
                        "item": canon_name,
                        "original_name": name,
                        "variant": norm_var,
                        "potions": norm_pot,
                        "key": key,
                    }
                )

        if include_frost_baseline:
            _add("Frost Dragon", "Normal", "FR")

        for raw in items:
            name = str(raw.get("name") or raw.get("item") or "").strip()
            if not name:
                continue
            _add(
                name,
                str(raw.get("variant") or "Normal"),
                str(raw.get("potions") or "NP"),
            )

        resolved: dict[str, dict[str, Any]] = {}
        misses: list[dict[str, str]] = []

        for req in requested:
            lookup = self.store.get_cached_item(
                req["item"],
                req["variant"],
                req["potions"],
                ttl_hours=ttl_hours,
            )
            if lookup["status"] == "HIT" and lookup["entry"] is not None:
                hit_entry = {**lookup["entry"], "source": "cache"}
                resolved[req["key"]] = hit_entry
                resolved[lookup["key"]] = hit_entry
            else:
                misses.append(req)

        if not misses:
            return resolved

        logger.info("Elvebredd cache misses (%d): %s", len(misses), [m["key"] for m in misses])
        fetched_entries = await self._scrape_items_playwright(misses)
        if fetched_entries:
            self.store.upsert_cached_items(fetched_entries)
            for entry in fetched_entries:
                key = audit_tools.normalize_item_key(
                    entry["item"], entry["variant"], entry["potions"]
                )
                resolved[key] = {**entry, "source": "live"}

        return resolved

    async def _scrape_items_playwright(
        self, misses: list[dict[str, str]]
    ) -> list[dict[str, Any]]:
        """Look up all missing items in one read-only Playwright visit to elvebredd.com."""
        lock = await self.browser_manager.acquire_elvebredd_slot()
        results: list[dict[str, Any]] = []

        async with lock:
            await self.browser_manager.wait_elvebredd_cooldown()
            context = await self.browser_manager.get_elvebredd_context()
            page = await context.new_page()
            try:
                await page.goto(
                    "https://elvebredd.com/adopt-me-calculator",
                    wait_until="domcontentloaded",
                    timeout=35_000,
                )
                try:
                    await page.wait_for_load_state("networkidle", timeout=10_000)
                except Exception:
                    await page.wait_for_timeout(2_000)

                title_lower = (await page.title()).lower()
                body_preview = ""
                try:
                    body_preview = (await page.locator("body").inner_text(timeout=2_000))[:600].lower()
                except Exception:
                    pass
                if (
                    "attention required" in title_lower
                    or "sorry, you have been blocked" in body_preview
                    or "just a moment" in title_lower
                ):
                    logger.warning(
                        "elvebredd.com blocked automated headless access via Cloudflare. "
                        "Use `/price` in Discord to cache missing pets: %s",
                        [m["item"] for m in misses],
                    )
                    return []

                # Ensure Shark mode is selected
                await self._ensure_shark_mode(page)

                for req in misses:
                    try:
                        val = await self._lookup_single_on_page(
                            page,
                            item=req["item"],
                            variant=req["variant"],
                            potions=req["potions"],
                        )
                        if val is not None:
                            results.append(
                                {
                                    "item": req["item"],
                                    "variant": req["variant"],
                                    "potions": req["potions"],
                                    "shark_value": val,
                                    "notes": f"Elvebredd Shark mode {req['variant']} {req['potions']}",
                                }
                            )
                        else:
                            logger.warning(
                                "Could not extract Shark value for %s (%s %s)",
                                req["item"],
                                req["variant"],
                                req["potions"],
                            )
                    except Exception as exc:
                        logger.warning(
                            "Elvebredd lookup error for %s (%s %s): %s",
                            req["item"],
                            req["variant"],
                            req["potions"],
                            exc,
                        )
            finally:
                await page.close()

        return results

    async def _ensure_shark_mode(self, page: Any) -> None:
        """Click Shark toggle if Elvebredd is currently in Frost mode."""
        try:
            shark_btn = page.get_by_role("button", name=re.compile(r"^shark$", re.I)).first
            if await shark_btn.count() > 0:
                await shark_btn.click(timeout=2_500)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    async def _lookup_single_on_page(
        self,
        page: Any,
        *,
        item: str,
        variant: str,
        potions: str,
    ) -> float | None:
        """Search one item on the Elvebredd calculator, toggle variant/potions, and read its Shark value."""
        # Open the add-item modal if search input is not already visible
        search_input = page.locator(
            'input[placeholder*="Search" i], input[type="search"]'
        ).first
        if await search_input.count() == 0 or not await search_input.is_visible():
            add_slot = page.locator(
                'button:has-text("+"), [aria-label*="Add" i], .add-pet, .plus-button'
            ).first
            if await add_slot.count() > 0:
                await add_slot.click(timeout=3_000)
                await page.wait_for_timeout(400)

        search_input = page.locator(
            'input[placeholder*="Search" i], input[type="search"]'
        ).first
        if await search_input.count() == 0:
            return None

        await search_input.fill("")
        await search_input.fill(item)
        await page.wait_for_timeout(600)

        # Toggle Neon / Mega and Fly / Ride filters inside modal before selecting if buttons exist
        modal = page.locator('[role="dialog"], .modal, .search-modal').first
        scope = modal if await modal.count() > 0 else page

        if variant == "N":
            await self._click_badge_if_present(scope, r"^N$|^Neon$")
        elif variant == "M":
            await self._click_badge_if_present(scope, r"^M$|^Mega$")

        if potions in {"F", "FR"}:
            await self._click_badge_if_present(scope, r"^F$|^Fly$")
        if potions in {"R", "FR"}:
            await self._click_badge_if_present(scope, r"^R$|^Ride$")

        # Click the matching item tile (exact text match preferred)
        item_locator = scope.get_by_text(item, exact=True).first
        if await item_locator.count() == 0:
            item_locator = scope.get_by_text(re.compile(re.escape(item), re.I)).first
        if await item_locator.count() == 0:
            return None

        await item_locator.click(timeout=3_000)
        await page.wait_for_timeout(500)

        # Read left-side total value displayed on the calculator
        val = await self._read_calculator_value(page)

        # Clear/reset for the next item in the batch
        clear_btn = page.get_by_role("button", name=re.compile(r"clear|reset", re.I)).first
        if await clear_btn.count() > 0:
            try:
                await clear_btn.click(timeout=2_000)
                await page.wait_for_timeout(300)
            except Exception:
                pass
        else:
            await page.reload(wait_until="domcontentloaded", timeout=20_000)
            await self._ensure_shark_mode(page)

        return val

    async def _click_badge_if_present(self, scope: Any, pattern: str) -> None:
        try:
            btn = scope.get_by_role("button", name=re.compile(pattern, re.I)).first
            if await btn.count() > 0 and await btn.is_visible():
                await btn.click(timeout=1_500)
                await scope.page.wait_for_timeout(150)
        except Exception:
            pass

    async def _read_calculator_value(self, page: Any) -> float | None:
        """Extract the active left-side Shark numeric total from Elvebredd's DOM."""
        js = """
        () => {
          const selectors = [
            '[data-testid*="value"]',
            '[class*="offerValue"]',
            '[class*="totalValue"]',
            '[class*="sharkValue"]',
            '[class*="value-display"]',
            '[class*="your-offer"] [class*="value"]',
          ];
          for (const sel of selectors) {
            for (const el of document.querySelectorAll(sel)) {
              const txt = (el.textContent || '').trim();
              if (/^\\d+(?:\\.\\d+)?$/.test(txt) && Number(txt) > 0) {
                return Number(txt);
              }
            }
          }
          return null;
        }
        """
        try:
            direct = await page.evaluate(js)
            if isinstance(direct, (int, float)) and direct > 0:
                return float(direct)
        except Exception:
            pass

        # Fallback: scan visible numeric text near "Your Offer"
        try:
            offer_text = await page.locator("body").inner_text(timeout=3_000)
            match = re.search(r"(?:your offer|offer)\s*[:\n]?\s*(\d+(?:\.\d+)?)", offer_text, re.I)
            if match:
                val = float(match.group(1))
                if val > 0:
                    return val
        except Exception:
            pass
        return None

    async def check_value_updates_history(
        self,
        item_names: list[str],
    ) -> dict[str, Any]:
        """Check local value_updates table first, then scrape elvebredd.com/value-updates."""
        local_hits: list[dict[str, Any]] = []
        for name in item_names:
            key = audit_tools.normalize_item_key(canonical_search_name(name), "Normal", "NP")
            local_hits.extend(self.store.get_value_updates_for_item(key, limit=5))

        if local_hits:
            summary = "; ".join(
                f"{h['item_key']} ({h['effective_date']}): {h.get('old_value')} -> {h.get('new_value')}"
                for h in local_hits[:5]
            )
            return {"checked": True, "source": "local_db", "historical_notes": summary}

        # Lightweight live fallback on https://elvebredd.com/value-updates
        lock = await self.browser_manager.acquire_elvebredd_slot()
        async with lock:
            await self.browser_manager.wait_elvebredd_cooldown()
            context = await self.browser_manager.get_elvebredd_context()
            page = await context.new_page()
            try:
                await page.goto(
                    "https://elvebredd.com/value-updates",
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )
                try:
                    await page.wait_for_load_state("networkidle", timeout=8_000)
                except Exception:
                    await page.wait_for_timeout(1_500)
                body_text = await page.locator("body").inner_text(timeout=5_000)
            except Exception as exc:
                logger.warning("Failed to inspect elvebredd.com/value-updates: %s", exc)
                return {
                    "checked": False,
                    "source": "error",
                    "historical_notes": f"Could not load elvebredd.com/value-updates: {exc}",
                }
            finally:
                await page.close()

        snippets: list[str] = []
        lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
        for name in item_names:
            target = canonical_search_name(name).lower()
            for idx, ln in enumerate(lines):
                if target in ln.lower():
                    window = " | ".join(lines[max(0, idx - 1) : min(len(lines), idx + 3)])
                    snippets.append(f"{name}: {window[:220]}")
                    break

        if snippets:
            return {
                "checked": True,
                "source": "live_value_updates",
                "historical_notes": " ; ".join(snippets),
            }
        return {
            "checked": True,
            "source": "live_value_updates",
            "historical_notes": "No matching entry found on elvebredd.com/value-updates recent list; manual check recommended if value changed historically.",
        }

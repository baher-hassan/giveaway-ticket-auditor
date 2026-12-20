"""Elvebredd Shark/Frost valuation resolver with SQLite/JSON cache, Browser Bridge, and Playwright fallback."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from bot.browser_manager import BrowserManager
from bot.item_matcher import (
    CURATED_ITEM_ALIASES,
    evaluate_candidates,
    generate_fallback_prefix_queries,
    generate_search_queries,
    is_safe_to_learn_alias,
    resolve_curated_alias,
)
from bot.storage import AuditStore
from scripts import audit_tools

if TYPE_CHECKING:
    from bot.price_bridge import PriceBridgeServer

logger = logging.getLogger(__name__)


class ElvebreddPricePendingError(RuntimeError):
    """Raised when required Elvebredd prices are missing and awaiting browser-bridge resolution."""

    def __init__(
        self,
        missing_items: list[dict[str, str]],
        *,
        bridge_online: bool = False,
        bridge_connected: bool = False,
        message: str | None = None,
    ) -> None:
        self.missing_items = list(missing_items)
        self.bridge_online = bridge_online
        self.bridge_connected = bridge_connected
        labels = ", ".join(
            f"{m['item']} ({m['variant']} {m['potions']})" for m in self.missing_items
        )
        super().__init__(
            message
            or f"Awaiting Elvebredd Shark prices via browser bridge for: {labels}"
        )

_SEARCH_ALIASES: dict[str, str] = CURATED_ITEM_ALIASES

_NUMBER_RE = re.compile(r"\b(\d+(?:\.\d+)?)\b")


def canonical_search_name(item_name: str, *, store: AuditStore | None = None) -> str:
    """Resolve curated Adopt Me shorthand and learned SQLite aliases to exact Elvebredd names."""
    cleaned = item_name.strip()
    if not cleaned:
        return cleaned
    alias = resolve_curated_alias(cleaned)
    if alias:
        return alias
    if store is not None:
        learned = store.get_learned_alias(cleaned)
        if learned:
            return learned
    return cleaned


class ElvebreddClient:
    """Resolves Adopt Me Shark values from local cache, Browser Bridge, or headless Playwright."""

    def __init__(
        self,
        store: AuditStore,
        browser_manager: BrowserManager,
        *,
        price_bridge: PriceBridgeServer | None = None,
        bridge_wait_seconds: float = 45.0,
        boundary_ttl_hours: int = 24,
        stable_ttl_hours: int = 72,
    ) -> None:
        self.store = store
        self.browser_manager = browser_manager
        self.price_bridge = price_bridge
        self.bridge_wait_seconds = max(0.0, float(bridge_wait_seconds))
        self.boundary_ttl_hours = int(boundary_ttl_hours)
        self.stable_ttl_hours = int(stable_ttl_hours)

    async def resolve_items(
        self,
        items: list[dict[str, Any]],
        *,
        ttl_hours: int | None = None,
        stable_ttl_hours: int | None = None,
        include_frost_baseline: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Ensure all requested Adopt Me items (+ FR Frost Dragon) are freshly cached."""
        b_ttl = self.boundary_ttl_hours if ttl_hours is None else int(ttl_hours)
        s_ttl = self.stable_ttl_hours if stable_ttl_hours is None else int(stable_ttl_hours)
        requested: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        def _add(
            name: str,
            variant: str,
            potions: str,
            *,
            search_hints: list[str] | None = None,
            context_snippet: str | None = None,
            source_channel_id: str | None = None,
        ) -> None:
            canon_name = canonical_search_name(name, store=self.store)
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
                        "search_hints": [
                            str(h).strip()
                            for h in (search_hints or [])
                            if isinstance(h, str) and str(h).strip()
                        ][:5],
                        "context_snippet": (context_snippet or "").strip()[:500] or None,
                        "source_channel_id": (source_channel_id or "").strip() or None,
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
                search_hints=raw.get("search_hints") if isinstance(raw.get("search_hints"), list) else None,
                context_snippet=str(raw.get("context_snippet") or "") or None,
                source_channel_id=str(raw.get("source_channel_id") or "") or None,
            )

        resolved: dict[str, dict[str, Any]] = {}
        misses: list[dict[str, str]] = []

        # Resolve Frost Dragon (Normal FR) first at strict boundary TTL so its value informs Frost bands
        frost_shark_value: float | None = None
        frost_lookup = self.store.get_cached_item(
            "Frost Dragon", "Normal", "FR", ttl_hours=b_ttl
        )
        if frost_lookup["status"] == "HIT" and frost_lookup["entry"] is not None:
            frost_shark_value = float(frost_lookup["entry"]["shark_value"])

        for req in requested:
            lookup = self.store.get_cached_item(
                req["item"],
                req["variant"],
                req["potions"],
                ttl_hours=b_ttl,
                stable_ttl_hours=s_ttl,
                frost_shark_value=frost_shark_value,
            )
            if lookup["status"] == "HIT" and lookup["entry"] is not None:
                hit_entry = {**lookup["entry"], "source": "cache"}
                resolved[req["key"]] = hit_entry
                resolved[lookup["key"]] = hit_entry
                if req["key"] == "frost_dragon|Normal|FR":
                    frost_shark_value = float(hit_entry["shark_value"])
            else:
                fuzzy_lookup = self.store.lookup_cached_item_fuzzy(
                    req["item"],
                    req["variant"],
                    req["potions"],
                    search_hints=req.get("search_hints"),
                    ttl_hours=b_ttl,
                    stable_ttl_hours=s_ttl,
                    frost_shark_value=frost_shark_value,
                )
                if fuzzy_lookup["status"] == "HIT" and fuzzy_lookup["entry"] is not None:
                    matched_name = str(fuzzy_lookup.get("matched_name") or fuzzy_lookup["entry"]["item"])
                    match_mode = str(fuzzy_lookup.get("match_mode") or "")
                    hit_entry = {**fuzzy_lookup["entry"], "source": "cache"}
                    resolved[req["key"]] = hit_entry
                    resolved[fuzzy_lookup["key"]] = hit_entry
                    if is_safe_to_learn_alias(req["item"], matched_name, match_mode=match_mode):
                        self.store.save_learned_alias(req["item"], matched_name, source="catalog_fuzzy")
                    if req["key"] == "frost_dragon|Normal|FR":
                        frost_shark_value = float(hit_entry["shark_value"])
                else:
                    misses.append(req)

        if not misses:
            return resolved

        logger.info("Elvebredd cache misses (%d): %s", len(misses), [m["key"] for m in misses])

        if self.price_bridge is not None:
            self.store.enqueue_price_requests(misses)
            await self.price_bridge.push_pending_jobs(limit=max(8, len(misses)))
            if self.price_bridge.is_ready_for_lookups and self.bridge_wait_seconds > 0:
                wait_s = max(self.bridge_wait_seconds, 12.0 * len(misses))
                logger.info(
                    "Waiting up to %.0fs for connected Elvebredd Firefox extension to resolve %d item(s)...",
                    wait_s,
                    len(misses),
                )
                bridged, still_missing = await self.price_bridge.wait_for_items(
                    misses,
                    ttl_hours=b_ttl,
                    stable_ttl_hours=s_ttl,
                    frost_shark_value=frost_shark_value,
                    timeout_seconds=wait_s,
                )
                resolved.update(bridged)
                if not still_missing:
                    return resolved
                raise ElvebreddPricePendingError(
                    still_missing,
                    bridge_online=self.price_bridge.is_ready_for_lookups,
                    bridge_connected=self.price_bridge.is_connected,
                )

            raise ElvebreddPricePendingError(
                misses,
                bridge_online=self.price_bridge.is_ready_for_lookups,
                bridge_connected=self.price_bridge.is_connected,
            )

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
                        val, matched_name, match_mode = await self._lookup_single_on_page(
                            page,
                            item=req["item"],
                            variant=req["variant"],
                            potions=req["potions"],
                            search_hints=req.get("search_hints"),
                        )
                        if val is not None:
                            eff_matched = matched_name or req["item"]
                            notes = (
                                f"Elvebredd Shark mode {req['variant']} {req['potions']} "
                                f"(matched: {eff_matched})"
                            )
                            results.append(
                                {
                                    "item": req["item"],
                                    "variant": req["variant"],
                                    "potions": req["potions"],
                                    "shark_value": val,
                                    "notes": notes,
                                }
                            )
                            if eff_matched != req["item"]:
                                results.append(
                                    {
                                        "item": eff_matched,
                                        "variant": req["variant"],
                                        "potions": req["potions"],
                                        "shark_value": val,
                                        "notes": notes,
                                    }
                                )
                                if is_safe_to_learn_alias(req["item"], eff_matched, match_mode=match_mode):
                                    self.store.save_learned_alias(req["item"], eff_matched, source="playwright")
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
            shark_btn = page.locator('button[data-option-index="0"]').first
            if await shark_btn.count() == 0:
                shark_btn = page.get_by_role("button", name=re.compile(r"^shark$", re.I)).first
            if await shark_btn.count() > 0:
                pressed = await shark_btn.get_attribute("aria-pressed")
                if pressed != "true":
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
        search_hints: list[str] | None = None,
    ) -> tuple[float | None, str | None, str]:
        """Search one item on Elvebredd using multi-query fuzzy matching, then read its Shark value."""
        search_input = page.locator('input[type="search"][name="pets-menu-search"]').first
        if await search_input.count() == 0 or not await search_input.is_visible():
            add_slot = page.get_by_role("button", name="Add Pets Button").first
            if await add_slot.count() > 0:
                await add_slot.click(timeout=3_000)
                await page.wait_for_timeout(400)

        search_input = page.locator('input[type="search"][name="pets-menu-search"]').first
        if await search_input.count() == 0:
            return None, None, "no_match"

        # Set desired variant (D/N/M) and potion (F/R) toggles inside the picker modal
        target_variant_attr = "D" if variant == "Normal" else variant
        await self._set_data_attribute_toggle(page, target_variant_attr, desired=True)
        await self._set_data_attribute_toggle(page, "F", desired=potions in {"F", "FR"})
        await self._set_data_attribute_toggle(page, "R", desired=potions in {"R", "FR"})

        queries = generate_search_queries(item, search_hints=search_hints, max_queries=6)
        collected: list[dict[str, Any]] = []
        decision = None
        last_query = ""

        tile_js = """
        () => {
          const grid = document.querySelector('div[role="grid"]') || document;
          const tiles = Array.from(grid.querySelectorAll('div.pet'));
          const out = [];
          for (const t of tiles) {
            const st = window.getComputedStyle(t);
            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
            const r = t.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            const img = t.querySelector('img[alt]');
            if (!img) continue;
            const alt = (img.getAttribute('alt') || '').trim();
            if (!alt) continue;
            out.push({ alt, data_type: (t.getAttribute('data-type') || '').trim().toLowerCase() });
          }
          return out;
        }
        """

        for q in queries:
            await search_input.fill(q)
            await page.wait_for_timeout(550)
            last_query = q
            try:
                tiles = await page.evaluate(tile_js)
            except Exception:
                tiles = []
            for t in tiles or []:
                collected.append({"alt": t["alt"], "data_type": t["data_type"], "query_used": q})
            decision = evaluate_candidates(item, collected, search_hints=search_hints)
            if decision.mode in {"exact", "high_fuzzy"} and decision.winner is not None:
                break

        has_plausible = bool(decision and any(c.score >= 0.42 for c in decision.candidates))
        if (decision is None or decision.winner is None) and not has_plausible:
            fallback_queries = generate_fallback_prefix_queries(
                item,
                already_tried={q.lower() for q in queries},
                max_queries=4,
            )
            for fq in fallback_queries:
                await search_input.fill(fq)
                await page.wait_for_timeout(550)
                last_query = fq
                try:
                    tiles = await page.evaluate(tile_js)
                except Exception:
                    tiles = []
                for t in tiles or []:
                    collected.append({"alt": t["alt"], "data_type": t["data_type"], "query_used": fq})
                decision = evaluate_candidates(item, collected, search_hints=search_hints)
                if decision.mode in {"exact", "high_fuzzy"} and decision.winner is not None:
                    break
                if any(c.score >= 0.60 for c in decision.candidates):
                    break

        if decision is None or decision.winner is None:
            return None, None, decision.mode if decision else "no_match"

        winner = decision.winner
        if winner.query_used and winner.query_used != last_query:
            await search_input.fill(winner.query_used)
            await page.wait_for_timeout(500)

        escaped = winner.name.replace('"', '\\"')
        if winner.data_type:
            item_locator = page.locator(
                f'div[role="grid"] div.pet[data-type="{winner.data_type}"]:has(img[alt="{escaped}"])'
            ).first
            if await item_locator.count() == 0:
                item_locator = page.locator(f'div[role="grid"] div.pet:has(img[alt="{escaped}"])').first
        else:
            item_locator = page.locator(f'div[role="grid"] div.pet:has(img[alt="{escaped}"])').first
        if await item_locator.count() == 0:
            return None, None, "no_match"

        await item_locator.click(timeout=3_000)
        await page.wait_for_timeout(500)

        val = await self._read_calculator_value(page)

        # Close picker modal and click the added offer button to reset back to 0
        close_btn = page.locator('[aria-label="Close PetsMenu"]').first
        if await close_btn.count() > 0:
            try:
                await close_btn.click(timeout=2_000)
                await page.wait_for_timeout(250)
            except Exception:
                pass

        added_btn = page.locator(f'button[data-value][data-name="{escaped}"]').last
        if await added_btn.count() > 0:
            try:
                await added_btn.click(timeout=2_000)
                await page.wait_for_timeout(250)
            except Exception:
                pass
        else:
            await page.reload(wait_until="domcontentloaded", timeout=20_000)
            await self._ensure_shark_mode(page)

        return val, winner.name, decision.mode

    async def _set_data_attribute_toggle(self, page: Any, attr: str, *, desired: bool) -> None:
        try:
            toggle = page.locator(f'div[data-attribute="{attr}"]').first
            if await toggle.count() > 0 and await toggle.is_visible():
                selected = (await toggle.get_attribute("data-selected")) == "true"
                if selected != desired:
                    await toggle.click(timeout=1_500)
                    await page.wait_for_timeout(150)
        except Exception:
            pass

    async def _read_calculator_value(self, page: Any) -> float | None:
        """Extract the active left-side Shark numeric total from Elvebredd's DOM."""
        js = """
        () => {
          const el = document.querySelector('#calculatorYourOfferValue');
          if (el) {
            const txt = (el.textContent || '').trim().replace(/,/g, '');
            if (/^\\d+(?:\\.\\d+)?$/.test(txt) && Number(txt) >= 0) {
              return Number(txt);
            }
          }
          const added = document.querySelectorAll('button[data-value][data-name]');
          if (added.length > 0) {
            const raw = added[added.length - 1].getAttribute('data-value');
            if (raw !== null && /^\\d+(?:\\.\\d+)?$/.test(raw.trim())) {
              return Number(raw.trim());
            }
          }
          return null;
        }
        """
        try:
            direct = await page.evaluate(js)
            if isinstance(direct, (int, float)) and direct >= 0:
                return float(direct)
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

        # Skip Cloudflare-blocked headless VPS scrape when Firefox Price Bridge is active
        if self.price_bridge is not None:
            return {
                "checked": False,
                "source": "skipped_price_bridge_mode",
                "historical_notes": "Skipped headless elvebredd.com/value-updates scrape (blocked on VPS; local history empty).",
            }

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

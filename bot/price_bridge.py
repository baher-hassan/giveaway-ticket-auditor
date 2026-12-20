"""Authenticated WebSocket + HTTP bridge for the local Elvebredd Firefox extension."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import WSMsgType, web

from bot.item_matcher import is_safe_to_learn_alias
from bot.storage import AuditStore
from scripts import audit_tools

logger = logging.getLogger(__name__)

_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
}


class PriceBridgeServer:
    """Lightweight aiohttp WebSocket + HTTP server for instant Elvebredd lookups in Firefox."""

    def __init__(
        self,
        *,
        store: AuditStore,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str,
        on_prices_updated: Callable[[list[dict[str, Any]], list[dict[str, Any]]], Awaitable[None]] | None = None,
        on_price_permanently_failed: Callable[[list[dict[str, Any]]], Awaitable[None]] | None = None,
        on_disambiguate_item: Callable[..., Awaitable[Any]] | None = None,
        online_ttl_seconds: float = 30.0,
        boundary_ttl_hours: int = 24,
        stable_ttl_hours: int = 72,
    ) -> None:
        self.store = store
        self.host = host
        self.port = int(port)
        self.token = token.strip()
        self.on_prices_updated = on_prices_updated
        self.on_price_permanently_failed = on_price_permanently_failed
        self.on_disambiguate_item = on_disambiguate_item
        self.online_ttl_seconds = float(online_ttl_seconds)
        self.boundary_ttl_hours = int(boundary_ttl_hours)
        self.stable_ttl_hours = int(stable_ttl_hours)

        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._bound_port: int | None = None

        self._last_seen_mono: float = 0.0
        self._last_seen_iso: str | None = None
        self._last_client_id: str | None = None
        self._last_tab_ready: bool = False
        self._last_paused: bool = False
        self._last_version: str | None = None
        self._update_event = asyncio.Event()
        self._generic_shorthand_keys: set[str] = set()

        # Active WebSocket clients (Firefox instant push)
        self._ws_clients: dict[web.WebSocketResponse, dict[str, Any]] = {}

    @staticmethod
    def _serialize_job_row(row: dict[str, Any]) -> dict[str, Any]:
        hints: list[str] = []
        raw_hints = row.get("search_hints_json")
        if raw_hints:
            try:
                parsed = json.loads(str(raw_hints))
                if isinstance(parsed, list):
                    hints = [str(h).strip() for h in parsed if isinstance(h, str) and str(h).strip()][:5]
            except Exception:
                hints = []
        exact_target = str(row.get("resolved_name") or "").strip() or None
        return {
            "item_key": row["item_key"],
            "item": row["item"],
            "variant": row["variant"],
            "potions": row["potions"],
            "attempts": int(row["attempts"]),
            "search_hints": hints,
            "exact_target": exact_target,
        }

    # --- Connection state helpers ---

    @property
    def bound_port(self) -> int:
        return self._bound_port if self._bound_port is not None else self.port

    @property
    def ws_connected(self) -> bool:
        return any(not ws.closed for ws in self._ws_clients)

    @property
    def seconds_since_last_seen(self) -> float | None:
        if self.ws_connected:
            return 0.0
        if self._last_seen_mono <= 0:
            return None
        return max(0.0, time.monotonic() - self._last_seen_mono)

    @property
    def is_connected(self) -> bool:
        """True if a Firefox WebSocket is open or an HTTP heartbeat arrived recently."""
        if self.ws_connected:
            return True
        age = self.seconds_since_last_seen
        return age is not None and age <= self.online_ttl_seconds

    @property
    def is_ready_for_lookups(self) -> bool:
        """True if Firefox is ready to accept lookups (active WS opens calculator tab on demand)."""
        for ws, meta in self._ws_clients.items():
            if not ws.closed and not meta.get("paused", False):
                return True
        return self.is_connected and self._last_tab_ready and not self._last_paused

    def get_status_dict(self) -> dict[str, Any]:
        pending_prices = self.store.list_pending_price_requests()
        failed_prices = self.store.list_failed_price_requests()
        price_pending_jobs = self.store.get_price_pending_jobs()
        catalog_meta = self.store.get_catalog_meta()
        age = self.seconds_since_last_seen
        ws_live = self.ws_connected
        ws_paused = (
            all(bool(m.get("paused", False)) for ws, m in self._ws_clients.items() if not ws.closed)
            if ws_live
            else self._last_paused
        )
        ws_tab_open = (
            any(bool(m.get("tab_open", False)) for ws, m in self._ws_clients.items() if not ws.closed)
            if ws_live
            else self._last_tab_ready
        )
        return {
            "enabled": True,
            "connected": self.is_connected,
            "transport": "websocket" if ws_live else ("http" if self.is_connected else "none"),
            "ws_clients": sum(1 for ws in self._ws_clients if not ws.closed),
            "ready_for_lookups": self.is_ready_for_lookups,
            "tab_ready": ws_tab_open if self.is_connected else False,
            "paused": ws_paused if self.is_connected else False,
            "client_id": self._last_client_id,
            "extension_version": self._last_version,
            "last_seen_at": self._last_seen_iso,
            "last_seen_seconds_ago": round(age, 1) if age is not None else None,
            "pending_price_count": len(pending_prices),
            "pending_prices": [
                {
                    "item_key": p["item_key"],
                    "item": p["item"],
                    "variant": p["variant"],
                    "potions": p["potions"],
                    "status": p["status"],
                }
                for p in pending_prices[:25]
            ],
            "failed_price_count": len(failed_prices),
            "price_pending_jobs": len(price_pending_jobs),
            "catalog_version": catalog_meta["version"],
            "catalog_key": catalog_meta["catalog_key"],
            "catalog_count": catalog_meta["count"],
            "catalog_entries": catalog_meta["entries"],
            "catalog_synced_at": catalog_meta["synced_at"],
            "catalog_verified_at": catalog_meta["verified_at"],
            "server_time": audit_tools.utc_now_iso(),
        }

    def notify_cache_updated(self) -> None:
        """Wake any live `wait_for_items()` waiters (called after extension result or Discord `/price`)."""
        self._update_event.set()

    async def push_pending_jobs(self, *, limit: int = 8) -> int:
        """Immediately push pending price lookups over WebSocket to an unpaused Firefox client."""
        target_ws: web.WebSocketResponse | None = None
        target_meta: dict[str, Any] = {}
        for ws, meta in list(self._ws_clients.items()):
            if ws.closed:
                self._ws_clients.pop(ws, None)
                continue
            if not meta.get("paused", False):
                target_ws = ws
                target_meta = meta
                break

        if target_ws is None:
            return 0

        client_id = str(target_meta.get("client_id") or "firefox-extension")[:120]
        claimed = self.store.claim_pending_price_requests(client_id=client_id, limit=limit)
        if not claimed:
            return 0

        jobs = [self._serialize_job_row(r) for r in claimed]
        try:
            await target_ws.send_json({"type": "jobs", "jobs": jobs})
            logger.info(
                "WS pushed %d price job(s) to %s: %s",
                len(jobs),
                client_id,
                [j["item_key"] for j in jobs],
            )
            return len(jobs)
        except Exception as exc:
            logger.warning("Failed WS push to %s: %s", client_id, exc)
            # Release claimed items back to pending immediately
            for r in claimed:
                self.store.fail_price_request(r["item_key"], "WebSocket send failed", max_attempts=99)
            self._ws_clients.pop(target_ws, None)
            return 0

    async def wait_for_items(
        self,
        requested: list[dict[str, str]],
        *,
        ttl_hours: int | None = None,
        stable_ttl_hours: int | None = None,
        frost_shark_value: float | None = None,
        timeout_seconds: float = 45.0,
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
        """Wait up to `timeout_seconds` for requested items to appear in SQLite cache."""
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        b_ttl = self.boundary_ttl_hours if ttl_hours is None else int(ttl_hours)
        s_ttl = self.stable_ttl_hours if stable_ttl_hours is None else int(stable_ttl_hours)

        while True:
            resolved: dict[str, dict[str, Any]] = {}
            missing: list[dict[str, str]] = []
            current_frost = frost_shark_value
            if current_frost is None:
                f_lookup = self.store.get_cached_item(
                    "Frost Dragon", "Normal", "FR", ttl_hours=b_ttl
                )
                if f_lookup["status"] == "HIT" and f_lookup["entry"] is not None:
                    current_frost = float(f_lookup["entry"]["shark_value"])

            for req in requested:
                lookup = self.store.get_cached_item(
                    req["item"],
                    req["variant"],
                    req["potions"],
                    ttl_hours=b_ttl,
                    stable_ttl_hours=s_ttl,
                    frost_shark_value=current_frost,
                )
                if lookup["status"] == "HIT" and lookup["entry"] is not None:
                    entry = {**lookup["entry"], "source": "browser_bridge"}
                    resolved[req["key"]] = entry
                    resolved[lookup["key"]] = entry
                    if req["key"] == "frost_dragon|Normal|FR":
                        current_frost = float(entry["shark_value"])
                else:
                    missing.append(req)

            if not missing:
                return resolved, []

            failed_keys = {r["item_key"] for r in self.store.list_failed_price_requests()}
            if all(req["key"] in failed_keys for req in missing):
                return resolved, missing

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return resolved, missing

            self._update_event.clear()
            try:
                await asyncio.wait_for(self._update_event.wait(), timeout=min(remaining, 1.0))
            except asyncio.TimeoutError:
                pass

    # --- Auth & State Helpers ---

    def _check_token_value(self, provided: str | None) -> bool:
        if not self.token or not provided:
            return False
        return hmac.compare_digest(provided.strip(), self.token)

    def _is_authorized(self, request: web.Request) -> bool:
        auth = (request.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return self._check_token_value(auth[7:])
        return False

    def _is_ws_authorized(self, request: web.Request) -> bool:
        if self._is_authorized(request):
            return True
        # Browser WebSocket API cannot set custom Authorization headers; accept query token safely
        return self._check_token_value(request.query.get("token"))

    def _record_heartbeat(
        self,
        *,
        client_id: str | None = None,
        tab_ready: bool | None = None,
        paused: bool | None = None,
        version: str | None = None,
    ) -> None:
        self._last_seen_mono = time.monotonic()
        self._last_seen_iso = audit_tools.utc_now_iso()
        if client_id:
            self._last_client_id = str(client_id)[:120]
        if tab_ready is not None:
            self._last_tab_ready = bool(tab_ready)
        if paused is not None:
            self._last_paused = bool(paused)
        if version is not None:
            self._last_version = str(version)[:40]

    # --- Shared Result Processing ---

    async def _process_results(self, client_id: str, results: list[Any]) -> dict[str, Any]:
        self._record_heartbeat(client_id=client_id)

        resolved_items: list[dict[str, Any]] = []
        permanently_failed: list[dict[str, Any]] = []
        disambiguated_requeued = 0
        retried_failures = 0

        for entry in results:
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status") or "ok").strip().lower()
            item_key = str(entry.get("item_key") or "").strip()

            if status == "ok":
                item_name = str(entry.get("item") or "").strip()
                variant = str(entry.get("variant") or "Normal").strip()
                potions = str(entry.get("potions") or "NP").strip()
                raw_val = entry.get("shark_value")
                try:
                    shark_val = float(raw_val)
                except (TypeError, ValueError):
                    if item_key:
                        fail_row = self.store.fail_price_request(
                            item_key, f"Non-numeric shark_value returned: {raw_val!r}"
                        )
                        if fail_row and fail_row["status"] == "failed":
                            permanently_failed.append(fail_row)
                        else:
                            retried_failures += 1
                    continue

                if (
                    not item_name
                    or not math.isfinite(shark_val)
                    or shark_val < 0
                    or shark_val > 1_000_000
                ):
                    if item_key:
                        fail_row = self.store.fail_price_request(
                            item_key, f"Invalid item/value returned: {item_name!r}={shark_val!r}"
                        )
                        if fail_row and fail_row["status"] == "failed":
                            permanently_failed.append(fail_row)
                        else:
                            retried_failures += 1
                    continue

                matched_name = str(entry.get("matched_name") or item_name).strip()
                match_mode = str(entry.get("match_mode") or "").strip().lower()
                is_generic = item_key in self._generic_shorthand_keys
                self._generic_shorthand_keys.discard(item_key)
                learn = is_safe_to_learn_alias(
                    item_name,
                    matched_name,
                    match_mode=match_mode or ("gemini_high" if not is_generic else ""),
                    is_generic_shorthand=is_generic,
                )
                notes = f"Resolved via Elvebredd Firefox Bridge (matched: {matched_name})"
                canon_key = self.store.resolve_price_request(
                    item_key=item_key or None,
                    item=item_name,
                    variant=variant,
                    potions=potions,
                    shark_value=shark_val,
                    matched_name=matched_name,
                    learn_alias=learn,
                    notes=notes,
                )
                resolved_items.append(
                    {
                        "item_key": canon_key,
                        "item": item_name,
                        "matched_name": matched_name,
                        "variant": audit_tools.canonicalize_variant(variant),
                        "potions": audit_tools.canonicalize_potions(potions),
                        "shark_value": shark_val,
                    }
                )
            elif status == "ambiguous":
                raw_cands = entry.get("candidates")
                candidates = [c for c in (raw_cands if isinstance(raw_cands, list) else []) if isinstance(c, dict)][:12]
                req_row = self.store.get_price_request(item_key) if item_key else None
                already_tried = bool(req_row and int(req_row.get("disambiguation_attempted") or 0) > 0)
                req_item = str((req_row or {}).get("item") or entry.get("item") or "").strip()
                req_var = str((req_row or {}).get("variant") or entry.get("variant") or "Normal").strip()
                req_pot = str((req_row or {}).get("potions") or entry.get("potions") or "NP").strip()
                ctx_snippet = str((req_row or {}).get("context_snippet") or "").strip()
                source_channel_id = str((req_row or {}).get("source_channel_id") or "").strip() or None

                picked_name: str | None = None
                pick_reason = ""
                pick_generic = False
                if self.on_disambiguate_item is not None and not already_tried and candidates:
                    try:
                        disamb_kwargs: dict[str, Any] = {
                            "raw_item": req_item,
                            "variant": req_var,
                            "potions": req_pot,
                            "candidates": candidates,
                            "context_snippet": ctx_snippet,
                        }
                        try:
                            sig = inspect.signature(self.on_disambiguate_item)
                            accepts_var_kw = any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in sig.parameters.values()
                            )
                            if accepts_var_kw or "item_key" in sig.parameters:
                                disamb_kwargs["item_key"] = item_key
                            if accepts_var_kw or "source_channel_id" in sig.parameters:
                                disamb_kwargs["source_channel_id"] = source_channel_id
                        except (TypeError, ValueError):
                            pass
                        disamb = await self.on_disambiguate_item(**disamb_kwargs)
                        if isinstance(disamb, dict):
                            picked_name = str(disamb.get("selected_name") or "").strip() or None
                            pick_reason = str(disamb.get("reason") or "").strip()
                            pick_generic = bool(disamb.get("is_generic_shorthand", False))
                        elif disamb is not None:
                            picked_name = str(getattr(disamb, "selected_name", None) or "").strip() or None
                            pick_reason = str(getattr(disamb, "reason", "") or "").strip()
                            pick_generic = bool(getattr(disamb, "is_generic_shorthand", False))
                    except Exception as exc:
                        logger.warning("Layer-2 Gemini disambiguation failed for %s: %s", item_key, exc)
                        pick_reason = f"Disambiguation error: {exc}"

                if item_key:
                    if picked_name:
                        if pick_generic:
                            self._generic_shorthand_keys.add(item_key)
                        self.store.update_price_request_disambiguation(
                            item_key,
                            resolved_name=picked_name,
                            candidates=candidates,
                            mark_failed=False,
                            error=None,
                        )
                        disambiguated_requeued += 1
                        logger.info(
                            "Layer-2 Gemini disambiguated %r -> %r (generic=%s); re-pushing to Firefox.",
                            req_item,
                            picked_name,
                            pick_generic,
                        )
                    else:
                        cand_names = [
                            str(c.get("name") or c.get("alt") or "").strip()
                            for c in candidates
                            if c.get("name") or c.get("alt")
                        ]
                        err_msg = pick_reason or (
                            f"Ambiguous item '{req_item}' — could not confidently pick from Elvebredd candidates"
                            if cand_names
                            else f"Item '{req_item}' not found in Elvebredd search results"
                        )
                        fail_row = self.store.update_price_request_disambiguation(
                            item_key,
                            resolved_name=None,
                            candidates=candidates,
                            mark_failed=True,
                            error=err_msg,
                        )
                        if fail_row:
                            permanently_failed.append(fail_row)
            else:
                err_msg = str(entry.get("error") or "Browser lookup failed").strip()
                if item_key:
                    fail_row = self.store.fail_price_request(item_key, err_msg)
                    if fail_row and fail_row["status"] == "failed":
                        permanently_failed.append(fail_row)
                    else:
                        retried_failures += 1

        requeued_jobs: list[dict[str, Any]] = []
        if resolved_items:
            requeued_jobs = self.store.requeue_ready_price_pending_jobs(
                ttl_hours=self.boundary_ttl_hours,
                stable_ttl_hours=self.stable_ttl_hours,
            )
            self.store.requeue_expired_price_pending_dependencies(
                ttl_hours=self.boundary_ttl_hours,
                stable_ttl_hours=self.stable_ttl_hours,
            )
            self.notify_cache_updated()
            if self.on_prices_updated is not None:
                try:
                    await self.on_prices_updated(resolved_items, requeued_jobs)
                except Exception as exc:
                    logger.warning("on_prices_updated callback error: %s", exc)

        if permanently_failed:
            self.notify_cache_updated()
            if self.on_price_permanently_failed is not None:
                try:
                    await self.on_price_permanently_failed(permanently_failed)
                except Exception as exc:
                    logger.warning("on_price_permanently_failed callback error: %s", exc)

        return {
            "ok": True,
            "resolved": len(resolved_items),
            "disambiguated_requeued": disambiguated_requeued,
            "retried_failures": retried_failures,
            "permanently_failed": len(permanently_failed),
            "requeued_jobs": len(requeued_jobs),
        }

    # --- Middleware & Route Handlers ---

    @web.middleware
    async def _cors_and_auth_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=_CORS_HEADERS)

        if request.path == "/api/ws":
            if not self._is_ws_authorized(request):
                return web.json_response(
                    {"ok": False, "error": "Unauthorized — invalid or missing token."},
                    status=401,
                    headers=_CORS_HEADERS,
                )
            return await handler(request)

        if request.path.startswith("/api/") and not self._is_authorized(request):
            return web.json_response(
                {"ok": False, "error": "Unauthorized — invalid or missing Bearer token."},
                status=401,
                headers=_CORS_HEADERS,
            )

        resp = await handler(request)
        if not isinstance(resp, web.WebSocketResponse):
            for k, v in _CORS_HEADERS.items():
                resp.headers[k] = v
        return resp

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "service": "giveaway-auditor-price-bridge"})

    async def _handle_status(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, **self.get_status_dict()})

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)

        client_id = str(request.query.get("client_id") or "firefox-extension")[:120]
        paused = str(request.query.get("paused") or "").lower() in {"1", "true", "yes"}
        version = str(request.query.get("version") or "")[:40] or None

        self._ws_clients[ws] = {
            "client_id": client_id,
            "paused": paused,
            "tab_open": False,
            "version": version,
        }
        self._record_heartbeat(client_id=client_id, paused=paused, version=version)
        logger.info("Firefox price bridge WebSocket connected (%s, paused=%s).", client_id, paused)

        try:
            catalog_meta = self.store.get_catalog_meta()
            await ws.send_json(
                {
                    "type": "hello",
                    "pending_count": len(self.store.list_pending_price_requests()),
                    "price_pending_jobs": len(self.store.get_price_pending_jobs()),
                    "catalog_version": catalog_meta["version"],
                    "catalog_key": catalog_meta["catalog_key"],
                    "catalog_count": catalog_meta["count"],
                    "server_time": audit_tools.utc_now_iso(),
                }
            )
            if not paused:
                self.store.requeue_expired_price_pending_dependencies(
                    ttl_hours=self.boundary_ttl_hours,
                    stable_ttl_hours=self.stable_ttl_hours,
                )
                await self.push_pending_jobs()

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except Exception:
                        continue
                    if not isinstance(payload, dict):
                        continue

                    mtype = str(payload.get("type") or "").lower()
                    if mtype == "state":
                        meta = self._ws_clients.get(ws, {})
                        if "client_id" in payload and payload["client_id"]:
                            meta["client_id"] = str(payload["client_id"])[:120]
                        if "paused" in payload:
                            meta["paused"] = bool(payload["paused"])
                        if "tab_open" in payload:
                            meta["tab_open"] = bool(payload["tab_open"])
                        if "version" in payload and payload["version"]:
                            meta["version"] = str(payload["version"])[:40]
                        self._ws_clients[ws] = meta
                        self._record_heartbeat(
                            client_id=meta.get("client_id"),
                            tab_ready=meta.get("tab_open"),
                            paused=meta.get("paused"),
                            version=meta.get("version"),
                        )
                        if not meta.get("paused", False):
                            await self.push_pending_jobs()
                    elif mtype == "results" and isinstance(payload.get("results"), list):
                        ack = await self._process_results(
                            str(payload.get("client_id") or client_id)[:120],
                            payload["results"],
                        )
                        await ws.send_json({"type": "ack", **ack})
                        # Immediately push any remaining queued items after finishing a batch
                        meta = self._ws_clients.get(ws, {})
                        if not meta.get("paused", False):
                            await self.push_pending_jobs()
                    elif mtype == "progress":
                        prog_client = str(payload.get("client_id") or client_id)[:120]
                        self._record_heartbeat(client_id=prog_client)
                        raw_keys = payload.get("item_keys")
                        if isinstance(raw_keys, list) and raw_keys:
                            self.store.extend_price_request_leases(
                                [str(k) for k in raw_keys if k],
                                client_id=prog_client,
                            )
                    elif mtype == "catalog_verified":
                        ver_val = str(payload.get("version") or "").strip()
                        ver_client = str(payload.get("client_id") or client_id)[:120]
                        self._record_heartbeat(client_id=ver_client)
                        if ver_val and self.store.touch_catalog_verified(ver_val):
                            requeued_jobs = self.store.requeue_ready_price_pending_jobs(
                                ttl_hours=self.boundary_ttl_hours,
                                stable_ttl_hours=self.stable_ttl_hours,
                            )
                            if requeued_jobs:
                                self.notify_cache_updated()
                                if self.on_prices_updated is not None:
                                    try:
                                        await self.on_prices_updated([], requeued_jobs)
                                    except Exception as exc:
                                        logger.warning(
                                            "on_prices_updated callback error after catalog_verified: %s",
                                            exc,
                                        )
                    elif mtype == "ping":
                        self._record_heartbeat(client_id=client_id)
                        catalog_meta = self.store.get_catalog_meta()
                        await ws.send_json(
                            {
                                "type": "pong",
                                "pending_count": len(self.store.list_pending_price_requests()),
                                "price_pending_jobs": len(self.store.get_price_pending_jobs()),
                                "catalog_version": catalog_meta["version"],
                                "catalog_key": catalog_meta["catalog_key"],
                                "catalog_count": catalog_meta["count"],
                                "server_time": audit_tools.utc_now_iso(),
                            }
                        )
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("WS error from %s: %s", client_id, ws.exception())
                    break
        finally:
            self._ws_clients.pop(ws, None)
            logger.info("Firefox price bridge WebSocket disconnected (%s).", client_id)

        return ws

    async def _handle_heartbeat(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}

        self._record_heartbeat(
            client_id=body.get("client_id") or "firefox-extension",
            tab_ready=body.get("tab_ready"),
            paused=body.get("paused"),
            version=body.get("version"),
        )
        pending = self.store.list_pending_price_requests()
        price_pending_jobs = self.store.get_price_pending_jobs()
        return web.json_response(
            {
                "ok": True,
                "pending_count": len(pending),
                "price_pending_jobs": len(price_pending_jobs),
                "server_time": audit_tools.utc_now_iso(),
            }
        )

    async def _handle_claim_jobs(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}

        client_id = str(body.get("client_id") or "firefox-extension")[:120]
        limit = int(body.get("limit") or 8)
        self._record_heartbeat(
            client_id=client_id,
            tab_ready=True,
            paused=bool(body.get("paused", False)),
            version=body.get("version"),
        )

        if self._last_paused:
            return web.json_response({"ok": True, "jobs": []})

        claimed = self.store.claim_pending_price_requests(client_id=client_id, limit=limit)
        jobs = [self._serialize_job_row(r) for r in claimed]
        if jobs:
            logger.info(
                "Price bridge claimed %d job(s) for client %s: %s",
                len(jobs),
                client_id,
                [j["item_key"] for j in jobs],
            )
        return web.json_response({"ok": True, "jobs": jobs})

    async def _handle_submit_results(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            return web.json_response(
                {"ok": False, "error": "Expected JSON object with 'results' list."},
                status=400,
            )

        client_id = str(body.get("client_id") or "firefox-extension")[:120]
        self._record_heartbeat(client_id=client_id, tab_ready=True)
        resp_body = await self._process_results(client_id, body["results"])
        return web.json_response(resp_body)

    async def _handle_catalog_sync(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "Expected JSON object."}, status=400)

        raw_items = body.get("items") if isinstance(body.get("items"), list) else body.get("pets")
        if not isinstance(raw_items, list) or len(raw_items) == 0:
            return web.json_response(
                {"ok": False, "error": "Expected non-empty 'items' or 'pets' list."},
                status=400,
            )
        if len(raw_items) > 25_000:
            return web.json_response(
                {"ok": False, "error": f"Catalog too large ({len(raw_items)} items; max 25000)."},
                status=400,
            )

        client_id = str(body.get("client_id") or "firefox-extension")[:120]
        self._record_heartbeat(client_id=client_id, version=body.get("extension_version"))

        version = body.get("version")
        catalog_key = body.get("key") or body.get("catalog_key")
        raw_count = body.get("count")
        count = int(raw_count) if isinstance(raw_count, int) and raw_count >= 0 else None

        stats = self.store.bulk_upsert_catalog(
            raw_items,
            version=version,
            catalog_key=str(catalog_key) if catalog_key is not None else None,
            count=count,
        )
        requeued_jobs: list[dict[str, Any]] = []
        if stats["entries_upserted"] > 0:
            requeued_jobs = self.store.requeue_ready_price_pending_jobs(
                ttl_hours=self.boundary_ttl_hours,
                stable_ttl_hours=self.stable_ttl_hours,
            )
            self.store.requeue_expired_price_pending_dependencies(
                ttl_hours=self.boundary_ttl_hours,
                stable_ttl_hours=self.stable_ttl_hours,
            )
            self.notify_cache_updated()
            if (stats["resolved_items"] or requeued_jobs) and self.on_prices_updated is not None:
                try:
                    await self.on_prices_updated(stats["resolved_items"], requeued_jobs)
                except Exception as exc:
                    logger.warning("on_prices_updated callback error after catalog sync: %s", exc)

        logger.info(
            "Catalog sync from %s: v%s (%s) — %d items, %d cache entries, %d pending resolved, %d jobs requeued.",
            client_id,
            stats["version"] or "?",
            stats["catalog_key"] or "no-key",
            stats["items_received"],
            stats["entries_upserted"],
            stats["resolved_requests"],
            len(requeued_jobs),
        )
        return web.json_response(
            {
                "ok": True,
                "version": stats["version"],
                "catalog_key": stats["catalog_key"],
                "items_received": stats["items_received"],
                "entries_upserted": stats["entries_upserted"],
                "resolved_requests": stats["resolved_requests"],
                "requeued_jobs": len(requeued_jobs),
                "synced_at": stats["synced_at"],
            }
        )

    def build_app(self) -> web.Application:
        app = web.Application(
            middlewares=[self._cors_and_auth_middleware],
            client_max_size=16 * 1024 * 1024,
        )
        app.router.add_get("/health", self._handle_health)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_get("/api/ws", self._handle_ws)
        app.router.add_post("/api/heartbeat", self._handle_heartbeat)
        app.router.add_post("/api/jobs/claim", self._handle_claim_jobs)
        app.router.add_post("/api/jobs/result", self._handle_submit_results)
        app.router.add_post("/api/catalog/sync", self._handle_catalog_sync)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = self.build_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=self.host, port=self.port)
        await self._site.start()
        if self._site._server and getattr(self._site._server, "sockets", None):
            sock = self._site._server.sockets[0]
            self._bound_port = int(sock.getsockname()[1])
        else:
            self._bound_port = self.port
        logger.info(
            "PriceBridgeServer listening on http://%s:%d (WebSocket /api/ws)",
            self.host,
            self.bound_port,
        )

    async def stop(self) -> None:
        for ws in list(self._ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()

        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception as exc:
                logger.warning("Error stopping PriceBridgeServer: %s", exc)
            self._runner = None
            self._site = None
            self._bound_port = None

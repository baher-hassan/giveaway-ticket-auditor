"""End-to-end Stage 2 audit pipeline: Fetch -> Parse -> 1-Call Gemini -> Elvebredd -> Deterministic Math."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot.config import BotConfig
from bot.elvebredd_client import (
    ElvebreddClient,
    ElvebreddPricePendingError,
    canonical_search_name,
)
from bot.llm_auditor import GeminiAuditor, LLMCallResult, TicketAIExtraction
from bot.storage import AuditStore
from bot.ticket_fetcher import FetchedTranscript, TicketFetcher
from bot.transcript_parser import ParsedTranscript, parse_transcript
from scripts import audit_tools

logger = logging.getLogger(__name__)

_QUALITATIVE_IDS = ("R1", "R2", "R7", "R8", "R10", "R11", "R12", "R13")

_CUSTOM_EMOJI_RE = re.compile(r"<a?:[^:\s]+:\d+>")
_MARKDOWN_STRIP_RE = re.compile(r"[*_~`]+")
_CLAIM_TIME_LINE_RE = re.compile(
    r"^[^\w]*claim\s*time\s*[:\-–—]\s*"
    r"(\d+(?:\.\d+)?)\s*"
    r"(days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m)\b\s*\.?\s*$",
    re.IGNORECASE,
)
_POST_DRAFT_CLAIM_CHANGE_RE = re.compile(
    r"\bclaim\s*time\b|\bclaim\b.{0,25}\b\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|hr|h|minutes?|mins?|min|m)\b",
    re.IGNORECASE,
)
_DRAFT_TEMPLATE_MARKERS = (
    "reminder:",
    "requirements:",
    "level/message",
    "bypassers:",
    "if you win",
    "giveaway!",
    "drop!",
    "don't forget to thank",
)


def _parse_standalone_claim_time_minutes(text: str) -> float | None:
    """Extract a standalone 'Claim time: <number> <unit>' value in minutes from message text."""
    found: float | None = None
    for raw_line in (text or "").splitlines():
        if "claim" not in raw_line.lower():
            continue
        cleaned = _CUSTOM_EMOJI_RE.sub("", raw_line)
        cleaned = _MARKDOWN_STRIP_RE.sub("", cleaned).strip()
        if not cleaned:
            continue
        match = _CLAIM_TIME_LINE_RE.match(cleaned)
        if not match:
            continue
        amount = float(match.group(1))
        unit = match.group(2).lower()
        if unit.startswith("d"):
            found = amount * 1440.0
        elif unit.startswith("h"):
            found = amount * 60.0
        else:
            found = amount
    return found


def _reconcile_claim_time_with_staff_draft(
    parsed: ParsedTranscript,
    extraction: TicketAIExtraction,
    claim_time_minutes: float | None,
) -> float | None:
    """Prefer staff's final giveaway draft claim time if the LLM copied a superseded earlier form value."""
    staff_authors = {s.strip().lstrip("@").lower() for s in extraction.main_staff if s and s.strip()}
    if not staff_authors:
        return claim_time_minutes

    last_staff_draft: tuple[int, str, float] | None = None
    earlier_claim_times: list[tuple[int, float]] = []

    for idx, msg in enumerate(parsed.messages):
        if msg.is_bot:
            continue
        combined = "\n".join([msg.text, *msg.embeds]).strip()
        if not combined:
            continue
        parsed_mins = _parse_standalone_claim_time_minutes(combined)
        if parsed_mins is None:
            continue
        author_key = (msg.author or "").strip().lstrip("@").lower()
        low = combined.lower()
        is_draft = sum(1 for marker in _DRAFT_TEMPLATE_MARKERS if marker in low) >= 2
        if author_key in staff_authors and is_draft:
            last_staff_draft = (idx, msg.ref, parsed_mins)
        else:
            earlier_claim_times.append((idx, parsed_mins))

    if last_staff_draft is None:
        return claim_time_minutes

    draft_idx, draft_ref, draft_mins = last_staff_draft
    if claim_time_minutes is not None and abs(claim_time_minutes - draft_mins) < 1e-6:
        return claim_time_minutes

    # Do not override if any later non-bot message negotiated a post-draft claim time change
    for later_msg in parsed.messages[draft_idx + 1 :]:
        if later_msg.is_bot:
            continue
        later_text = "\n".join([later_msg.text, *later_msg.embeds]).strip()
        if later_text and _POST_DRAFT_CLAIM_CHANGE_RE.search(later_text):
            return claim_time_minutes

    matches_superseded_earlier = any(
        earlier_idx < draft_idx and abs(earlier_mins - claim_time_minutes) < 1e-6
        for earlier_idx, earlier_mins in earlier_claim_times
    ) if claim_time_minutes is not None else True

    if matches_superseded_earlier:
        logger.info(
            "Reconciled claim_time_minutes for ticket %s: %s -> %s (from final staff draft %s)",
            parsed.channel_id,
            claim_time_minutes,
            draft_mins,
            draft_ref,
        )
        return draft_mins
    return claim_time_minutes


@dataclass
class AuditRunResult:
    """Complete output of a single ticket audit run."""

    channel_id: str
    record: dict[str, Any]
    json_path: Path
    tokens_in: int
    tokens_out: int
    latency_ms: int
    model_used: str
    escalated: bool
    math_result: dict[str, Any]


def _build_item_context_snippet(
    parsed: ParsedTranscript,
    extraction: TicketAIExtraction,
    *,
    max_chars: int = 420,
) -> str:
    """Build a short ticket-context snippet for Layer-2 Gemini item disambiguation."""
    snippets: list[str] = []
    for msg in parsed.messages:
        if msg.is_bot:
            continue
        txt = (msg.text or "").strip()
        if not txt:
            continue
        low = txt.lower()
        if any(k in low for k in ("prize", "giveaway", "drop", "stand", "potion", "egg", "pet", "proof")):
            compact_line = " ".join(txt.splitlines())[:180]
            snippets.append(f"{msg.ref} ({msg.author}): {compact_line}")
        if len(snippets) >= 3:
            break
    for ic in extraction.image_checks[:2]:
        if ic.observed_items:
            obs = ", ".join(
                f"{oi.quantity}x {oi.name} ({oi.variant} {oi.potions})"
                for oi in ic.observed_items[:4]
            )
            snippets.append(f"Image {ic.message_ref}: {obs}")
        elif ic.notes:
            snippets.append(f"Image {ic.message_ref}: {ic.notes[:100]}")
    combined = " | ".join(snippets).strip()
    return combined[:max_chars]


def _normalize_payouts(
    extraction: TicketAIExtraction,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    store: AuditStore | None = None,
) -> list[dict[str, Any]]:
    cache_map = resolved_cache or {}
    payouts: list[dict[str, Any]] = []
    for wp in extraction.per_winner_payouts:
        items_out: list[dict[str, Any]] = []
        for item in wp.items:
            canon_name = (
                canonical_search_name(item.name, store=store)
                if extraction.form_details.item_category in {"ADOPT_ME", "MIXED"}
                else item.name.strip()
            )
            matched_cached: dict[str, Any] | None = None
            if extraction.form_details.item_category in {"ADOPT_ME", "MIXED"}:
                norm_var = audit_tools.canonicalize_variant(item.variant)
                norm_pot = audit_tools.canonicalize_potions(item.potions)
                for candidate_name in (canon_name, item.name.strip()):
                    if not candidate_name:
                        continue
                    lookup_key = audit_tools.normalize_item_key(candidate_name, norm_var, norm_pot)
                    cached = cache_map.get(lookup_key)
                    if cached:
                        matched_cached = cached
                        if cached.get("matched_name"):
                            canon_name = str(cached["matched_name"])
                        elif cached.get("item"):
                            canon_name = str(cached["item"])
                        break
            entry: dict[str, Any] = {
                "name": canon_name,
                "variant": item.variant,
                "potions": item.potions,
                "quantity": item.quantity,
            }
            if matched_cached and matched_cached.get("shark_value") is not None:
                entry["unit_shark_value"] = float(matched_cached["shark_value"])
            if item.unit_robux is not None:
                entry["unit_robux"] = item.unit_robux
            if item.unit_usd is not None:
                entry["unit_usd"] = item.unit_usd
            if item.house_item_count is not None:
                entry["house_item_count"] = item.house_item_count
            items_out.append(entry)
        payouts.append({"winner_index": wp.winner_index, "items": items_out})
    return payouts


def _merge_image_checks(
    parsed: ParsedTranscript, extraction: TicketAIExtraction
) -> list[dict[str, Any]]:
    """Ensure every deterministically detected expired/unreadable attachment appears in image_checks."""
    checks: list[dict[str, Any]] = [
        {
            "message_ref": ic.message_ref,
            "status": ic.status,
            "proof_type": ic.proof_type,
            "observed_items": [oi.model_dump() for oi in ic.observed_items],
            "notes": ic.notes,
        }
        for ic in extraction.image_checks
    ]
    seen_refs = {c["message_ref"].strip().lower() for c in checks}
    for pimg in parsed.processed_images:
        if pimg.message_ref.strip().lower() not in seen_refs and pimg.status != "VERIFIED":
            checks.append(
                {
                    "message_ref": pimg.message_ref,
                    "status": pimg.status,
                    "proof_type": "OTHER",
                    "observed_items": [],
                    "notes": pimg.notes or "Attachment failed to load / expired.",
                }
            )
    return checks


def _build_compact_payload(
    *,
    parsed: ParsedTranscript,
    extraction: TicketAIExtraction,
    config: BotConfig,
    resolved_cache: dict[str, dict[str, Any]] | None = None,
    value_updates_check: dict[str, Any] | None = None,
    store: AuditStore | None = None,
) -> dict[str, Any]:
    """Combine deterministic parser signals with Gemini extraction for audit_tools.build_and_record()."""
    # Prefer deterministic ?gform2 Roles if parsed from HTML
    donor_roles = parsed.gform2_roles
    donor_dict: dict[str, Any] = {
        "username": extraction.donor.username,
        "display_hint": extraction.donor.display_hint,
        "level_evidence": extraction.donor.level_evidence,
        "level_quote": extraction.donor.level_quote,
    }
    if donor_roles is not None:
        donor_dict["roles"] = donor_roles

    # Prefer AI-selected posted_link, falling back to deterministic launch link from parser
    posted_link = extraction.posted_link
    if not posted_link and parsed.launch_links:
        posted_link = parsed.launch_links[-1].url

    # Closeout fields: combine AI + deterministic proofs link / host reply check
    closeout_ext = extraction.closeout
    gw_proofs_link = closeout_ext.gw_proofs_link
    gw_proofs_posted_at = closeout_ext.gw_proofs_posted_at
    host_replied = closeout_ext.host_replied_after_proofs
    proofs_evidence: list[dict[str, str]] = []

    if parsed.proofs_links:
        last_proof = parsed.proofs_links[-1]
        if not gw_proofs_link:
            gw_proofs_link = last_proof.url
        if not gw_proofs_posted_at and last_proof.timestamp:
            gw_proofs_posted_at = last_proof.timestamp
        if host_replied is None:
            staff_set = set(extraction.main_staff)
            staff_set.add(last_proof.author)
            host_replied = parsed.has_non_bot_message_after(
                last_proof.message_ref, exclude_authors=staff_set
            )
        proofs_evidence.append(
            {
                "message_ref": last_proof.message_ref,
                "author": last_proof.author,
                "quote": last_proof.url,
            }
        )

    is_completed_payout = closeout_ext.is_completed_payout
    if is_completed_payout is None and gw_proofs_link:
        is_completed_payout = True

    # Ensure all 8 qualitative rules are populated with non-empty reasons
    qual_map: dict[str, dict[str, Any]] = {}
    for qr in extraction.qualitative_rules:
        qual_map[qr.rule_id] = {
            "status": qr.status,
            "evidence": [ev.model_dump() for ev in qr.evidence],
            "reason": qr.reason.strip() or f"Evaluated as {qr.status}.",
        }
    for rid in _QUALITATIVE_IDS:
        if rid not in qual_map:
            qual_map[rid] = {
                "status": "NOT_APPLICABLE" if rid in {"R7", "R8", "R10", "R11", "R12", "R13"} else "UNCLEAR",
                "evidence": [],
                "reason": "Rule not triggered or not returned explicitly by extractor.",
            }

    rule_evidence: dict[str, list[dict[str, str]]] = {}
    if parsed.launch_links:
        lnk = parsed.launch_links[-1]
        rule_evidence["R15"] = [
            {"message_ref": lnk.message_ref, "author": lnk.author, "quote": lnk.url}
        ]
    if proofs_evidence:
        rule_evidence["R16"] = proofs_evidence
        rule_evidence["R17"] = proofs_evidence

    hold_proof_payload = {
        "provided": extraction.hold_proof.hold_proof_present,
        "expired": extraction.hold_proof.hold_proof_expired,
        "notes": extraction.hold_proof.hold_proof_note,
        "evidence": [ev.model_dump() for ev in extraction.hold_proof.evidence],
    }

    # Deterministically map staff_response_gaps to audit_tools keys (`started_at`, `responded_at`, `label`, `excuse_reason`)
    # and resolve authoritative Ticket Tool timestamps directly from parsed.messages via M# refs.
    ref_to_ts = {m.ref.upper(): m.timestamp for m in parsed.messages if m.timestamp}
    formatted_gaps: list[dict[str, Any]] = []
    for g in extraction.staff_response_gaps:
        s_ref = g.start_ref.strip().upper()
        e_ref = g.end_ref.strip().upper()
        started_at = ref_to_ts.get(s_ref) or g.start_timestamp
        responded_at = ref_to_ts.get(e_ref) or g.end_timestamp
        label = f"{s_ref} -> {e_ref}"
        if g.note:
            label = f"{label} ({g.note.strip()})"
        formatted_gaps.append(
            {
                "label": label,
                "started_at": started_at,
                "responded_at": responded_at,
                "excused": bool(g.excused),
                "excuse_reason": g.excuse_note,
            }
        )

    form_details_dict = extraction.form_details.model_dump()
    form_details_dict["claim_time_minutes"] = _reconcile_claim_time_with_staff_draft(
        parsed, extraction, form_details_dict.get("claim_time_minutes")
    )

    payload: dict[str, Any] = {
        "url": parsed.url,
        "channel_id": parsed.channel_id,
        "bucket_id": parsed.bucket_id,
        "slug": parsed.slug,
        "opened_at": parsed.opened_at,
        "closed_at": parsed.closed_at,
        "donor": donor_dict,
        "staff": extraction.main_staff,
        "requested_type": extraction.requested_type,
        "posted_link": posted_link,
        "is_robux_gift_card_or_pass": extraction.is_robux_gift_card_or_pass,
        "form_details": form_details_dict,
        "per_winner_payouts": _normalize_payouts(extraction, resolved_cache=resolved_cache, store=store),
        "image_checks": _merge_image_checks(parsed, extraction),
        "hold_proof": hold_proof_payload,
        "closeout": {
            "is_completed_payout": is_completed_payout,
            "gw_proofs_link": gw_proofs_link,
            "gw_proofs_posted_at": gw_proofs_posted_at,
            "host_replied_after_proofs": host_replied,
            "evidence": proofs_evidence,
        },
        "ticket_cancelled_without_launch": closeout_ext.ticket_cancelled_without_launch,
        "staff_response_gaps": formatted_gaps,
        "qualitative_rules": qual_map,
        "rule_evidence": rule_evidence,
        "value_updates_check": value_updates_check or {"checked": False, "historical_notes": None},
        "timezone_offset_hours": config.local_timezone_offset_hours,
        "auditor_stage": "stage2-discord-bot",
    }
    frost_entry = (resolved_cache or {}).get("frost_dragon|Normal|FR")
    if frost_entry and frost_entry.get("shark_value") is not None:
        payload["frost_dragon_shark_value"] = float(frost_entry["shark_value"])
    return payload


class AuditPipeline:
    """Orchestrates ticket fetching, parsing, 1-call Gemini analysis, valuation, and recording."""

    def __init__(
        self,
        *,
        config: BotConfig,
        store: AuditStore,
        fetcher: TicketFetcher,
        elvebredd: ElvebreddClient,
        llm: GeminiAuditor,
    ) -> None:
        self.config = config
        self.store = store
        self.fetcher = fetcher
        self.elvebredd = elvebredd
        self.llm = llm
        self._record_lock = asyncio.Lock()
        # In-memory staged extractions for `price_pending` tickets so resuming skips repeat Playwright + Gemini calls
        self._staged_extractions: dict[str, tuple[ParsedTranscript, LLMCallResult]] = {}
        self._item_key_to_channel: dict[str, str] = {}

    def _prune_item_keys_for_channel(self, channel_id: str) -> None:
        stale = [k for k, cid in self._item_key_to_channel.items() if cid == channel_id]
        for k in stale:
            self._item_key_to_channel.pop(k, None)

    def _stage_extraction(
        self, channel_id: str, parsed: ParsedTranscript, llm_res: LLMCallResult
    ) -> None:
        if len(self._staged_extractions) >= 50 and channel_id not in self._staged_extractions:
            oldest_key = next(iter(self._staged_extractions))
            self._staged_extractions.pop(oldest_key, None)
            self._prune_item_keys_for_channel(oldest_key)
        self._staged_extractions[channel_id] = (parsed, llm_res)

    def register_item_keys_for_channel(
        self, channel_id: str, adopt_items: list[dict[str, Any]]
    ) -> None:
        """Map raw and canonical item keys back to their source ticket channel_id for proof-image lookup."""
        for raw in adopt_items:
            name = str(raw.get("name") or raw.get("item") or "").strip()
            if not name:
                continue
            norm_var = audit_tools.canonicalize_variant(str(raw.get("variant") or "Normal"))
            norm_pot = audit_tools.canonicalize_potions(str(raw.get("potions") or "NP"))
            for candidate_name in (name, canonical_search_name(name, store=self.store)):
                if not candidate_name:
                    continue
                key = audit_tools.normalize_item_key(candidate_name, norm_var, norm_pot)
                self._item_key_to_channel[key] = channel_id

    def get_staged_proof_images(
        self,
        item_key: str,
        *,
        channel_id: str | None = None,
        max_images: int = 3,
    ) -> list[Any]:
        """Return up to `max_images` verified resized proof images for Layer-2 Gemini disambiguation."""
        cid = (channel_id or "").strip() or self._item_key_to_channel.get(item_key)
        if not cid:
            return []
        staged = self._staged_extractions.get(cid)
        if staged is None:
            return []
        parsed, llm_res = staged
        verified = [
            img
            for img in getattr(parsed, "processed_images", []) or []
            if getattr(img, "status", None) == "VERIFIED" and getattr(img, "image_bytes", None)
        ]
        if not verified:
            return []

        preferred_refs = {
            ic.message_ref.strip().lower()
            for ic in (getattr(llm_res.extraction, "image_checks", []) or [])
            if getattr(ic, "proof_type", "") in {"INVENTORY", "TRADE_HOLD"}
        }
        primary = [
            img for img in verified if str(getattr(img, "message_ref", "")).strip().lower() in preferred_refs
        ]
        secondary = [
            img for img in verified if str(getattr(img, "message_ref", "")).strip().lower() not in preferred_refs
        ]
        return (primary + secondary)[: max(1, int(max_images))]

    async def run_ticket(
        self,
        *,
        url: str,
        html_path: Path | None = None,
    ) -> AuditRunResult:
        """Execute a complete audit for one ticket URL or local HTML transcript."""
        t0 = time.monotonic()
        channel_id = audit_tools.parse_ticket_url(url)["channel_id"]

        try:
            staged = self._staged_extractions.get(channel_id)
            if staged is not None:
                parsed, llm_res = staged
                logger.info(
                    "Resuming staged extraction for %s (skipping repeat Playwright & Gemini call).",
                    channel_id,
                )
            else:
                # 1. Fetch HTML + proof images (0 AI tokens)
                fetched: FetchedTranscript
                if html_path is not None and html_path.exists():
                    fetched = await self.fetcher.fetch_from_html_file(html_path, url)
                else:
                    fetched = await self.fetcher.fetch_from_tickettool(url)

                # 2. Parse HTML deterministically + resize proof images off the event loop (0 AI tokens)
                parsed = await asyncio.to_thread(parse_transcript, fetched)
                if not parsed.messages:
                    raise ValueError(
                        f"Parsed 0 messages from transcript {parsed.channel_id}. "
                        "Ticket Tool HTML layout may have changed or page did not finish rendering."
                    )

                # 3. Single compact multimodal Gemini Flash call
                llm_res = await self.llm.analyze_transcript(parsed)

            extraction = llm_res.extraction

            # 4. Resolve Adopt Me Shark values + FR Frost Dragon baseline via cache / Browser Bridge / Playwright
            resolved_cache: dict[str, dict[str, Any]] = {}
            if extraction.form_details.item_category in {"ADOPT_ME", "MIXED"}:
                ctx_snippet = _build_item_context_snippet(parsed, extraction)
                adopt_items = [
                    {
                        "name": item.name,
                        "variant": item.variant,
                        "potions": item.potions,
                        "search_hints": list(item.search_hints or []),
                        "context_snippet": ctx_snippet,
                        "source_channel_id": channel_id,
                    }
                    for wp in extraction.per_winner_payouts
                    for item in wp.items
                    if item.name.strip()
                ]
                # Stage BEFORE resolve_items() so live Layer-2 disambiguation can inspect proof images
                self._stage_extraction(channel_id, parsed, llm_res)
                self.register_item_keys_for_channel(channel_id, adopt_items)
                try:
                    resolved_cache = await self.elvebredd.resolve_items(
                        adopt_items, include_frost_baseline=True
                    )
                except ElvebreddPricePendingError:
                    raise

            # Prices resolved; clear any in-memory staging for this ticket
            self._staged_extractions.pop(channel_id, None)
            self._prune_item_keys_for_channel(channel_id)

            # 5. Assemble deterministic audit record via scripts/audit_tools.py (locked + off event loop)
            compact_payload = _build_compact_payload(
                parsed=parsed,
                extraction=extraction,
                config=self.config,
                resolved_cache=resolved_cache,
                store=self.store,
            )
            async with self._record_lock:
                build_res = await asyncio.to_thread(
                    audit_tools.build_and_record,
                    compact_payload,
                    audits_dir=self.config.audits_dir,
                    index_file=self.config.audit_index_path,
                    cache_file=self.config.elvebredd_cache_path,
                )

            # 6. If >24h ticket triggers Value Updates fluctuation check, inspect & re-record note
            if build_res.get("needs_value_updates_check"):
                item_names = list(
                    dict.fromkeys(
                        item.name
                        for wp in extraction.per_winner_payouts
                        for item in wp.items
                        if item.name.strip()
                    )
                )
                vu_info = await self.elvebredd.check_value_updates_history(item_names)
                compact_payload["value_updates_check"] = {
                    "checked": bool(vu_info.get("checked")),
                    "historical_notes": vu_info.get("historical_notes"),
                }
                async with self._record_lock:
                    build_res = await asyncio.to_thread(
                        audit_tools.build_and_record,
                        compact_payload,
                        audits_dir=self.config.audits_dir,
                        index_file=self.config.audit_index_path,
                        cache_file=self.config.elvebredd_cache_path,
                    )

            json_path = Path(build_res["audit_file"])
            record = json.loads(json_path.read_text(encoding="utf-8"))
            latency_ms = int((time.monotonic() - t0) * 1000)

            # 7. Persist metrics & index row into SQLite WAL
            self.store.record_audit_result(
                record=record,
                json_path=json_path,
                tokens_in=llm_res.tokens_in,
                tokens_out=llm_res.tokens_out,
                latency_ms=latency_ms,
                model_used=llm_res.model_used,
            )

            return AuditRunResult(
                channel_id=str(record["ticket"]["channel_id"]),
                record=record,
                json_path=json_path,
                tokens_in=llm_res.tokens_in,
                tokens_out=llm_res.tokens_out,
                latency_ms=latency_ms,
                model_used=llm_res.model_used,
                escalated=llm_res.escalated,
                math_result=build_res,
            )
        finally:
            if self.config.browser_close_after_audit:
                bm = getattr(self.fetcher, "browser_manager", None)
                if bm is not None:
                    await bm.close()

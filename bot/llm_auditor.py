"""Single-call Gemini Flash multimodal auditor with Free-Tier rate limiting."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from bot.config import BotConfig
from bot.storage import AuditStore
from bot.transcript_parser import ParsedTranscript

logger = logging.getLogger(__name__)


class DailyQuotaExceededError(RuntimeError):
    """Raised when the configured Gemini Free-Tier daily request budget (RPD) is reached."""


# --- Strict Pydantic Structured Output Schema ---


class EvidenceQuote(BaseModel):
    message_ref: str = Field(description="Transcript message reference such as 'M4' or 'M4 (Attachment 1)'.")
    author: str = Field(description="Username of message author.")
    quote: str = Field(description="Short verbatim quote or concise image description.")


class ObservedItemExtract(BaseModel):
    name: str
    variant: Literal["Normal", "N", "M", "NA"] = "Normal"
    potions: Literal["NP", "F", "R", "FR", "NA"] = "NP"
    quantity: int = Field(default=1, ge=1)


class ImageCheckExtract(BaseModel):
    message_ref: str
    status: Literal["VERIFIED", "EXPIRED_IMAGE", "UNREADABLE", "MISSING"]
    proof_type: Literal["INVENTORY", "TRADE_HOLD", "PING_CONSENT", "HOUSE", "OTHER"]
    observed_items: list[ObservedItemExtract] = Field(default_factory=list)
    notes: str


class PayoutItemExtract(BaseModel):
    name: str
    variant: Literal["Normal", "N", "M", "NA"] = "Normal"
    potions: Literal["NP", "F", "R", "FR", "NA"] = "NP"
    quantity: int = Field(default=1, ge=1)
    search_hints: list[str] = Field(
        default_factory=list,
        description="Optional 1-3 alternate canonical Elvebredd item names when the host used informal wording, typos, or shorthand (e.g. ['Classic Trade Stand'] for 'Classic Trading Stand').",
    )
    unit_robux: float | None = None
    unit_usd: float | None = None
    house_item_count: int | None = None


class ItemDisambiguationResult(BaseModel):
    """Structured Layer-2 Gemini disambiguation output for ambiguous Elvebredd search results."""

    selected_name: str | None = Field(
        default=None,
        description="Exact candidate name from the provided Elvebredd list, or null if uncertain/no candidate matches.",
    )
    confidence: Literal["HIGH", "MEDIUM", "LOW"] = "LOW"
    is_generic_shorthand: bool = Field(
        default=False,
        description="True if raw_item is context-dependent shorthand (e.g. 'stand', 'bat', 'dragon') that must NOT be saved as a global alias.",
    )
    reason: str = ""


class WinnerPayoutExtract(BaseModel):
    winner_index: int = Field(ge=1)
    items: list[PayoutItemExtract] = Field(default_factory=list)


class DonorExtract(BaseModel):
    username: str
    display_hint: str | None = None
    level_evidence: Literal["not_visible", "<10", ">=10"] = "not_visible"
    level_quote: str | None = None


class FormDetailsExtract(BaseModel):
    item_category: Literal[
        "ADOPT_ME", "ROBUX", "HOUSE", "NITRO_OR_DISCORD_SHOP", "MIXED", "OTHER"
    ] = "ADOPT_ME"
    duration_minutes: float | None = Field(
        default=None,
        description="FINAL agreed/launched giveaway or drop duration in minutes (prefer staff's final confirmed draft or agreed chat update over donor's superseded initial form).",
    )
    claim_time_minutes: float | None = Field(
        default=None,
        description="FINAL agreed/launched winner claim time in minutes (ALWAYS prefer staff's final confirmed giveaway draft, e.g. 'Claim time: 24 hours' -> 1440, over donor's superseded unedited initial request such as '36h').",
    )
    winner_count: int | None = Field(
        default=None,
        description="FINAL agreed number of winners from staff's confirmed draft or final form.",
    )
    bypasser_count: int | None = Field(
        default=None,
        description="FINAL count of bypassers listed in staff's confirmed giveaway draft (prefer final draft over initial form if staff added or removed bypassers).",
    )
    total_item_count: int | None = Field(
        default=None,
        description="Total quantity of items/pets across all winners in the FINAL agreed prize.",
    )
    is_drawing: bool = Field(
        default=False,
        description="True if the FINAL approved giveaway requirements include drawing/art.",
    )
    requirements_summary: str | None = Field(
        default=None,
        description="Concise summary of the FINAL approved requirements from staff's confirmed giveaway draft (or null if none).",
    )


class CloseoutExtract(BaseModel):
    is_completed_payout: bool | None = None
    gw_proofs_link: str | None = None
    gw_proofs_posted_at: str | None = None
    host_replied_after_proofs: bool | None = None
    ticket_cancelled_without_launch: bool = False


class StaffResponseGapExtract(BaseModel):
    start_ref: str
    end_ref: str
    start_timestamp: str
    end_timestamp: str
    excused: bool = False
    excuse_note: str | None = None
    note: str | None = None


class HoldProofExtract(BaseModel):
    hold_proof_present: bool = False
    hold_proof_expired: bool = False
    hold_proof_note: str | None = None
    evidence: list[EvidenceQuote] = Field(default_factory=list)


class QualitativeRuleResult(BaseModel):
    rule_id: Literal["R1", "R2", "R7", "R8", "R10", "R11", "R12", "R13"]
    status: Literal["PASS", "FAIL", "UNCLEAR", "NOT_APPLICABLE", "NOT_VISIBLE_IN_TRANSCRIPT"]
    evidence: list[EvidenceQuote] = Field(default_factory=list)
    reason: str


class TicketAIExtraction(BaseModel):
    """Compact single-pass structured output from Gemini Flash."""

    donor: DonorExtract
    main_staff: list[str] = Field(
        default_factory=list,
        description="Main staff username(s) who reviewed, drafted, held, or launched the ticket.",
    )
    requested_type: Literal[
        "DROP", "GIVEAWAY", "VIP_DROP", "VIP_GIVEAWAY", "STAFF_DROP", "STAFF_GIVEAWAY", "UNKNOWN"
    ] = "UNKNOWN"
    posted_link: str | None = None
    is_robux_gift_card_or_pass: bool = False
    form_details: FormDetailsExtract = Field(
        description="FINAL agreed/launched giveaway/drop terms (always prefer staff's final confirmed draft or later agreed change over the donor's superseded initial form)."
    )
    per_winner_payouts: list[WinnerPayoutExtract] = Field(default_factory=list)
    image_checks: list[ImageCheckExtract] = Field(default_factory=list)
    hold_proof: HoldProofExtract = Field(default_factory=HoldProofExtract)
    closeout: CloseoutExtract = Field(default_factory=CloseoutExtract)
    staff_response_gaps: list[StaffResponseGapExtract] = Field(default_factory=list)
    qualitative_rules: list[QualitativeRuleResult] = Field(default_factory=list)
    short_summary_hint: str | None = None


@dataclass
class LLMCallResult:
    extraction: TicketAIExtraction
    tokens_in: int
    tokens_out: int
    model_used: str
    escalated: bool = False


class GeminiRateLimiter:
    """Sliding-window RPM + SQLite RPD pacer to stay safely inside Gemini Free Tier."""

    def __init__(self, store: AuditStore, *, rpm_limit: int, rpd_limit: int) -> None:
        self.store = store
        self.rpm_limit = max(1, rpm_limit)
        self.rpd_limit = max(1, rpd_limit)
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            daily = self.store.get_daily_api_usage()
            if daily["requests_count"] >= self.rpd_limit:
                raise DailyQuotaExceededError(
                    f"Daily Gemini Free Tier limit reached ({daily['requests_count']}/{self.rpd_limit} requests today UTC)."
                )

            now = time.monotonic()
            while self._timestamps and (now - self._timestamps[0]) >= 60.0:
                self._timestamps.popleft()

            if len(self._timestamps) >= self.rpm_limit:
                sleep_for = 60.5 - (now - self._timestamps[0])
                if sleep_for > 0:
                    logger.info("Gemini RPM limit (%d/min) reached; pacing %.1fs", self.rpm_limit, sleep_for)
                    await asyncio.sleep(sleep_for)
                now = time.monotonic()
                while self._timestamps and (now - self._timestamps[0]) >= 60.0:
                    self._timestamps.popleft()

            self._timestamps.append(time.monotonic())


class GeminiAuditor:
    """Runs a single compact multimodal Gemini call per ticket with optional Paid-Tier upgrades."""

    def __init__(self, config: BotConfig, store: AuditStore) -> None:
        self.config = config
        self.store = store
        self.rate_limiter = GeminiRateLimiter(
            store,
            rpm_limit=config.gemini_rpm_limit,
            rpd_limit=config.gemini_rpd_limit,
        )
        self._client = None
        self._rubric_text: str | None = None
        self._cached_content_name: str | None = None

    def _get_rubric(self) -> str:
        if self._rubric_text is None:
            self._rubric_text = self.config.rubric_path.read_text(encoding="utf-8")
        return self._rubric_text

    def _get_client(self):
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.config.gemini_api_key)
        return self._client

    def _build_contents(self, parsed: ParsedTranscript) -> list[object]:
        from google.genai import types

        parts: list[object] = [
            "Audit the following Ticket Tool transcript and attached proof images strictly per the rubric.\n\n"
            + parsed.compact_text
        ]
        for img in parsed.processed_images:
            if img.status == "VERIFIED" and img.image_bytes:
                parts.append(
                    f"\n[Image attachment {img.message_ref} by {img.author} ({img.filename})]:"
                )
                parts.append(
                    types.Part.from_bytes(
                        data=img.image_bytes,
                        mime_type=img.mime_type,
                    )
                )
        return parts

    async def _ensure_context_cache(self, model: str) -> str | None:
        """Optional Paid-Tier Context Caching hook (disabled by default on Free Tier)."""
        if not self.config.enable_context_cache:
            return None
        if self._cached_content_name:
            return self._cached_content_name
        try:
            from google.genai import types

            client = self._get_client()
            cache = await client.aio.caches.create(
                model=model,
                config=types.CreateCachedContentConfig(
                    system_instruction=self._get_rubric(),
                    ttl="3600s",
                ),
            )
            self._cached_content_name = cache.name
            logger.info("Created Gemini Context Cache: %s", cache.name)
            return self._cached_content_name
        except Exception as exc:
            logger.warning("Context caching unavailable (falling back to standard prompt): %s", exc)
            return None

    async def _call_model(
        self,
        model: str,
        contents: list[object],
    ) -> tuple[TicketAIExtraction, int, int]:
        from google.genai import types

        client = self._get_client()
        cache_name = await self._ensure_context_cache(model)

        thinking_cfg = None
        if self.config.gemini_thinking_budget >= 0 and hasattr(types, "ThinkingConfig"):
            thinking_cfg = types.ThinkingConfig(
                thinking_budget=int(self.config.gemini_thinking_budget)
            )

        gen_config_kwargs: dict[str, object] = {
            "system_instruction": None if cache_name else self._get_rubric(),
            "cached_content": cache_name,
            "response_mime_type": "application/json",
            "response_schema": TicketAIExtraction,
            "temperature": 0.1,
        }
        if thinking_cfg is not None:
            gen_config_kwargs["thinking_config"] = thinking_cfg
        gen_config = types.GenerateContentConfig(**gen_config_kwargs)

        last_err: Exception | None = None
        for attempt in range(1, 4):
            await self.rate_limiter.acquire()
            try:
                response = await client.aio.models.generate_content(
                    model=model,
                    contents=contents,
                    config=gen_config,
                )
                usage = getattr(response, "usage_metadata", None)
                tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
                tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)
                self.store.record_api_usage(tokens_in=tokens_in, tokens_out=tokens_out, requests=1)

                parsed_obj = getattr(response, "parsed", None)
                if isinstance(parsed_obj, TicketAIExtraction):
                    return parsed_obj, tokens_in, tokens_out

                raw_text = (getattr(response, "text", None) or "").strip()
                if not raw_text:
                    raise ValueError("Gemini returned empty response text.")
                return TicketAIExtraction.model_validate_json(raw_text), tokens_in, tokens_out

            except DailyQuotaExceededError:
                raise
            except Exception as exc:
                last_err = exc
                msg = str(exc).lower()
                is_transient = any(
                    tok in msg for tok in ("429", "resource_exhausted", "503", "unavailable", "timeout")
                )
                if attempt < 3 and is_transient:
                    delay = 4.0 * (2 ** (attempt - 1))
                    logger.warning(
                        "Transient Gemini error (attempt %d/3, retrying in %.1fs): %s",
                        attempt,
                        delay,
                        exc,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        raise RuntimeError(f"Gemini call failed after retries: {last_err}")

    async def analyze_transcript(self, parsed: ParsedTranscript) -> LLMCallResult:
        """Run single-pass Gemini Flash analysis (plus optional escalation if configured)."""
        contents = self._build_contents(parsed)
        model = self.config.gemini_model
        extraction, tin, tout = await self._call_model(model, contents)

        escalated = False
        esc_model = self.config.gemini_escalation_model
        if esc_model and esc_model != model:
            needs_escalation = any(
                r.status in {"FAIL", "UNCLEAR"} for r in extraction.qualitative_rules
            )
            if needs_escalation:
                logger.info(
                    "Escalating ticket %s from %s -> %s for qualitative verification",
                    parsed.channel_id,
                    model,
                    esc_model,
                )
                ext2, tin2, tout2 = await self._call_model(esc_model, contents)
                extraction = ext2
                tin += tin2
                tout += tout2
                model = esc_model
                escalated = True

        return LLMCallResult(
            extraction=extraction,
            tokens_in=tin,
            tokens_out=tout,
            model_used=model,
            escalated=escalated,
        )

    async def disambiguate_item(
        self,
        *,
        raw_item: str,
        variant: str = "Normal",
        potions: str = "NP",
        candidates: list[dict[str, object]],
        context_snippet: str = "",
        proof_images: list[object] | None = None,
    ) -> ItemDisambiguationResult:
        """Pick the exact Elvebredd catalog item from ambiguous candidates using ticket context and proof images."""
        from google.genai import types

        exact_lookup: dict[str, str] = {}
        cand_lines: list[str] = []
        for idx, c in enumerate(candidates[:12], start=1):
            cname = str(c.get("name") or c.get("alt") or "").strip()
            if not cname:
                continue
            exact_lookup[cname.lower()] = cname
            ctype = str(c.get("type") or c.get("data_type") or "").strip()
            cscore = c.get("score")
            meta_parts = [p for p in (ctype, f"score={cscore}" if cscore is not None else "") if p]
            meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
            cand_lines.append(f"{idx}. {cname}{meta}")

        if not cand_lines:
            return ItemDisambiguationResult(selected_name=None, confidence="LOW", reason="No candidates provided.")

        prompt = (
            "You are matching a Roblox Adopt Me giveaway item mentioned by a Discord host/donor "
            "to the EXACT item name on elvebredd.com.\n"
            "Rules:\n"
            "- Pick ONLY from the numbered candidate list below, returning the EXACT spelling.\n"
            "- If proof screenshot(s) are attached, visually inspect the pet/item tile(s) to identify the exact Adopt Me item "
            "when the host's text has typos, autocorrects, or shorthand.\n"
            "- Do NOT silently swap to a different species if the host's text clearly names one valid Adopt Me pet and the "
            "screenshot shows a completely different pet (that is an R2 ownership proof mismatch, not a spelling typo).\n"
            "- If none of the candidates match, or if the ticket context and images do not distinguish between "
            "multiple plausible candidates (e.g., 'dragon' with no hint whether it is Dragon vs Frost Dragon), "
            "return selected_name=null and confidence='LOW'.\n"
            "- Set is_generic_shorthand=true if raw_item is ambiguous standalone slang ('stand', 'bat', 'dragon', 'egg', 'pot') "
            "that could refer to different items in other tickets.\n\n"
            f"raw_item: {raw_item}\n"
            f"variant: {variant} | potions: {potions}\n"
            f"ticket_context: {context_snippet or '(none)'}\n\n"
            "Elvebredd candidates:\n" + "\n".join(cand_lines)
        )

        contents: list[object] = [prompt]
        for img in (proof_images or [])[:3]:
            img_bytes = getattr(img, "image_bytes", None)
            mime_type = getattr(img, "mime_type", None)
            if not img_bytes or not mime_type:
                continue
            ref = getattr(img, "message_ref", "proof")
            fname = getattr(img, "filename", "image")
            contents.append(f"\n[Ticket proof screenshot {ref} ({fname})]:")
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime_type))

        thinking_cfg = None
        if hasattr(types, "ThinkingConfig"):
            budget = min(128, max(0, int(self.config.gemini_thinking_budget)))
            thinking_cfg = types.ThinkingConfig(thinking_budget=budget)

        gen_kwargs: dict[str, object] = {
            "response_mime_type": "application/json",
            "response_schema": ItemDisambiguationResult,
            "temperature": 0.0,
        }
        if thinking_cfg is not None:
            gen_kwargs["thinking_config"] = thinking_cfg
        gen_config = types.GenerateContentConfig(**gen_kwargs)

        client = self._get_client()
        await self.rate_limiter.acquire()
        response = await client.aio.models.generate_content(
            model=self.config.gemini_model,
            contents=contents,
            config=gen_config,
        )
        usage = getattr(response, "usage_metadata", None)
        tokens_in = int(getattr(usage, "prompt_token_count", 0) or 0)
        tokens_out = int(getattr(usage, "candidates_token_count", 0) or 0)
        self.store.record_api_usage(tokens_in=tokens_in, tokens_out=tokens_out, requests=1)

        parsed_obj = getattr(response, "parsed", None)
        if not isinstance(parsed_obj, ItemDisambiguationResult):
            raw_text = (getattr(response, "text", None) or "").strip()
            if not raw_text:
                return ItemDisambiguationResult(selected_name=None, confidence="LOW", reason="Empty model response.")
            parsed_obj = ItemDisambiguationResult.model_validate_json(raw_text)

        # Strictly validate returned selection against exact provided candidates
        if parsed_obj.selected_name:
            matched_exact = exact_lookup.get(parsed_obj.selected_name.strip().lower())
            if matched_exact and parsed_obj.confidence in {"HIGH", "MEDIUM"}:
                parsed_obj.selected_name = matched_exact
            else:
                parsed_obj.selected_name = None
                parsed_obj.confidence = "LOW"
        return parsed_obj

    async def polish_feedback_comments(
        self,
        *,
        staff_name: str,
        ticket_count: int,
        mistake_bullets: list[str],
        existing_note: str | None = None,
    ) -> str:
        """Rewrite raw mistake bullets into polite, natural feedback prose while preserving every URL."""
        import re as _re
        from google.genai import types

        bullets_text = "\n".join(mistake_bullets).strip() or "(no mistakes logged)"
        extra_text = (existing_note or "").strip()

        url_matches = list(dict.fromkeys(_re.findall(r"https?://[^\s)>\]\"']+", bullets_text + "\n" + extra_text)))
        prompt = (
            "Rewrite the staff feedback notes below into a warm, direct, constructive Discord comment "
            "(2 to 4 concise sentences, plain text with markdown links only, no headings, no outer quotes).\n"
            "Rules:\n"
            "- Address the staff member naturally in second person ('you').\n"
            "- Keep every exact markdown giveaway/ticket link like [Giveaway](https://...) VERBATIM — do not drop or modify any URL.\n"
            "- Do not invent mistakes, scores, or promises not present in the input.\n\n"
            f"Staff display name: {staff_name}\n"
            f"Tickets handled this week: {ticket_count}\n"
            f"Mistakes:\n{bullets_text}\n"
            f"Additional note:\n{extra_text or '(none)'}"
        )

        thinking_cfg = None
        if hasattr(types, "ThinkingConfig"):
            budget = min(128, max(0, int(self.config.gemini_thinking_budget)))
            thinking_cfg = types.ThinkingConfig(thinking_budget=budget)
        gen_kwargs: dict[str, object] = {"temperature": 0.3}
        if thinking_cfg is not None:
            gen_kwargs["thinking_config"] = thinking_cfg

        client = self._get_client()
        await self.rate_limiter.acquire()
        response = await client.aio.models.generate_content(
            model=self.config.gemini_model,
            contents=[prompt],
            config=types.GenerateContentConfig(**gen_kwargs),
        )
        usage = getattr(response, "usage_metadata", None)
        self.store.record_api_usage(
            tokens_in=int(getattr(usage, "prompt_token_count", 0) or 0),
            tokens_out=int(getattr(usage, "candidates_token_count", 0) or 0),
            requests=1,
        )

        text = (getattr(response, "text", None) or "").strip()
        if not text:
            return "\n".join(mistake_bullets) if mistake_bullets else (extra_text or "Good job!")

        # Guarantee every source URL stays present.
        missing_urls = [u for u in url_matches if u not in text]
        if missing_urls:
            suffix_links = " ".join(f"[Giveaway]({u})" for u in missing_urls)
            text = f"{text}\nLinks: {suffix_links}"
        return text

    async def templatize_feedback_example(self, raw_message: str) -> str:
        """AI fallback to convert an unusual pasted feedback example into `{placeholder}` format."""
        from google.genai import types

        prompt = (
            "Convert this example Discord staff feedback message into a reusable template.\n"
            "Rules:\n"
            "- Replace ONLY the variable values with these exact placeholders: "
            "{name}, {mention}, {date_range}, {weekly_giveaway}, {messages}, {messages_score}, "
            "{tickets}, {tickets_score}, {handling_score}, {participation_score}, {comments}, {next_feedback}.\n"
            "- Preserve ALL custom Discord emojis (<:name:id>, <a:name:id>), Unicode emojis, markdown headings (#), "
            "bold (**), arrows (▸, ➡), punctuation, and line breaks VERBATIM.\n"
            "- Keep '/10' after score placeholders (e.g. {messages_score}/10, {tickets_score}/10, {handling_score}/10, {participation_score}/10).\n"
            "- Return ONLY the template text, with no code fences or explanation.\n\n"
            f"Example message:\n{raw_message}"
        )

        thinking_cfg = None
        if hasattr(types, "ThinkingConfig"):
            budget = min(128, max(0, int(self.config.gemini_thinking_budget)))
            thinking_cfg = types.ThinkingConfig(thinking_budget=budget)
        gen_kwargs: dict[str, object] = {"temperature": 0.0}
        if thinking_cfg is not None:
            gen_kwargs["thinking_config"] = thinking_cfg

        client = self._get_client()
        await self.rate_limiter.acquire()
        response = await client.aio.models.generate_content(
            model=self.config.gemini_model,
            contents=[prompt],
            config=types.GenerateContentConfig(**gen_kwargs),
        )
        usage = getattr(response, "usage_metadata", None)
        self.store.record_api_usage(
            tokens_in=int(getattr(usage, "prompt_token_count", 0) or 0),
            tokens_out=int(getattr(usage, "candidates_token_count", 0) or 0),
            requests=1,
        )

        text = (getattr(response, "text", None) or "").strip()
        if text.startswith("```") and text.endswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2:
                text = "\n".join(lines[1:-1]).strip()
        return text or raw_message

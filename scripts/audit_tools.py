#!/usr/bin/env python3
"""Deterministic CLI & reusable library for Discord Adopt Me giveaway ticket auditing.

Pure Python 3.13 standard library only (no third-party dependencies).
Designed for Stage 1 (Antigravity local CLI) and Stage 2 (Discord bot / VPS import).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone, tzinfo
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0.0"
GUILD_ID = "1128017896648491068"
GW_PROOFS_CHANNEL_ID = "1131385166238072883"
VIP_GW_PROOFS_CHANNEL_ID = "1287769842237313054"
STAFF_GW_PROOFS_CHANNEL_ID = "1256697803925749860"
STAFF_DELAY_THRESHOLD_HOURS = 24.0

PROOFS_CHANNELS: dict[str, str] = {
    "DROP": GW_PROOFS_CHANNEL_ID,
    "GIVEAWAY": GW_PROOFS_CHANNEL_ID,
    "VIP_DROP": VIP_GW_PROOFS_CHANNEL_ID,
    "VIP_GIVEAWAY": VIP_GW_PROOFS_CHANNEL_ID,
    "STAFF_DROP": STAFF_GW_PROOFS_CHANNEL_ID,
    "STAFF_GIVEAWAY": STAFF_GW_PROOFS_CHANNEL_ID,
}
PROOFS_CHANNEL_LABELS: dict[str, str] = {
    GW_PROOFS_CHANNEL_ID: "#gw-proofs",
    VIP_GW_PROOFS_CHANNEL_ID: "#vip-gw-proofs",
    STAFF_GW_PROOFS_CHANNEL_ID: "#staff-gw-proofs",
}

CHANNELS: dict[str, str] = {
    "DROP": "1171493032902787183",
    "GIVEAWAY": "1131276440839659580",
    "VIP_GIVEAWAY": "1270526322434769087",
    "STAFF_GIVEAWAY": "1169399065637818378",
}
CHANNEL_ID_TO_CATEGORY: dict[str, str] = {v: k for k, v in CHANNELS.items()}

RULE_SEVERITIES: dict[str, str] = {
    "R1": "CRITICAL",
    "R2": "CRITICAL",
    "R3": "CRITICAL",
    "R4": "CRITICAL",
    "R5": "CRITICAL",
    "R6": "CRITICAL",
    "R7": "CRITICAL",
    "R8": "CRITICAL",
    "R9": "CRITICAL",
    "R10": "CRITICAL",
    "R11": "CRITICAL",
    "R12": "MINOR",
    "R13": "MINOR",
    "R14": "CRITICAL",
    "R15": "CRITICAL",
    "R16": "CRITICAL",
    "R17": "MINOR",
    "R18": "MINOR",
}

VALID_RULE_STATUSES = {
    "PASS",
    "FAIL",
    "UNCLEAR",
    "NOT_APPLICABLE",
    "NOT_VISIBLE_IN_TRANSCRIPT",
}
VALID_REQUESTED_TYPES = {
    "DROP",
    "GIVEAWAY",
    "VIP_DROP",
    "VIP_GIVEAWAY",
    "STAFF_DROP",
    "STAFF_GIVEAWAY",
    "UNKNOWN",
}
VALID_POSTED_CATEGORIES = {
    "DROP",
    "GIVEAWAY",
    "VIP_GIVEAWAY",
    "STAFF_GIVEAWAY",
    "UNKNOWN",
    "MISSING",
}
VALID_ITEM_CATEGORIES = {
    "ADOPT_ME",
    "ROBUX",
    "HOUSE",
    "NITRO_OR_DISCORD_SHOP",
    "MIXED",
    "OTHER",
}
VALID_IMAGE_STATUSES = {"VERIFIED", "EXPIRED_IMAGE", "UNREADABLE", "MISSING"}
VALID_PROOF_TYPES = {"INVENTORY", "TRADE_HOLD", "PING_CONSENT", "HOUSE", "OTHER"}
VALID_VARIANTS = {"Normal", "N", "M", "NA"}
VALID_POTIONS = {"NP", "F", "R", "FR", "NA"}
VALID_SOURCES = {"cache", "live", "form", "na"}
VALID_COMPUTED_CATEGORIES = {
    "DROP",
    "GIVEAWAY",
    "VIP_DROP",
    "VIP_GIVEAWAY",
    "STAFF_DROP",
    "STAFF_GIVEAWAY",
    "DISQUALIFIED",
    "UNCLEAR",
}
VALID_OVERALL_VERDICTS = {"PASS", "MINOR_FAIL", "FAIL", "UNCLEAR"}
VALID_LEVEL_EVIDENCE = {"not_visible", "<10", ">=10"}

MODERATOR_PLUS_ROLES = {
    "moderator",
    "senior moderator",
    "junior admin",
    "admin",
    "senior admin",
    "manager",
    "associate director",
    "server director",
}
ROBUX_GC_ALLOWED_ROLES = {"stocker", "senior stocker"} | MODERATOR_PLUS_ROLES
VIP_ACCESS_ROLES = {
    "staff",
    "ex-staff",
    "ex staff",
    "honoured",
    "honored",
    "booster",
    "server booster",
} | MODERATOR_PLUS_ROLES
STAFF_ACCESS_ROLES = {"staff"} | MODERATOR_PLUS_ROLES

ITEM_ALIASES: dict[str, str] = {
    "ride_pot": "ride_a_pet_potion_forever",
    "ride_potion": "ride_a_pet_potion_forever",
    "ride_a_pet_potion": "ride_a_pet_potion_forever",
    "fly_pot": "fly_a_pet_potion_forever",
    "fly_potion": "fly_a_pet_potion_forever",
    "fly_a_pet_potion": "fly_a_pet_potion_forever",
    "classic_trading_stand": "classic_trade_stand",
    "trading_stand": "classic_trade_stand",
    "trade_stand": "classic_trade_stand",
}

TICKET_URL_RE = re.compile(r"/transcript/v1/(\d+)/(\d+)/([^/?#]+)")
DISCORD_LINK_RE = re.compile(r"https?://(?:ptb\.|canary\.)?discord\.com/channels/(\d+)/(\d+)/(\d+)")
_WS_RE = re.compile(r"\s+")
_ITEM_SEP_RE = re.compile(r"[\s-]+")
_LEVEL_ROLE_RE = re.compile(r"^(?:level|lvl)\s*(\d+)$")
_BATCH_NUM_RE = re.compile(r"_batch-(\d+)\.md$")

HUMAN_TIMESTAMP_FORMATS = (
    "%b %d, %Y %I:%M %p",
    "%b %d, %Y, %I:%M %p",
    "%B %d, %Y %I:%M %p",
    "%B %d, %Y, %I:%M %p",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y, %I:%M %p",
)

RULE_ORDER: tuple[str, ...] = tuple(f"R{i}" for i in range(1, 19))
QUALITATIVE_RULE_IDS: tuple[str, ...] = ("R1", "R2", "R7", "R8", "R10", "R11", "R12", "R13")
DETERMINISTIC_RULE_IDS: tuple[str, ...] = (
    "R3",
    "R4",
    "R5",
    "R6",
    "R9",
    "R14",
    "R15",
    "R16",
    "R17",
    "R18",
)


class ValidationError(ValueError):
    """Raised when an audit record fails schema or verdict validation."""


def utc_now_iso(now: datetime | None = None) -> str:
    """Return current UTC time as ISO-8601 string with Z suffix."""
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _local_tz() -> tzinfo:
    """Return the local machine timezone (falling back to UTC)."""
    return datetime.now().astimezone().tzinfo or timezone.utc


def parse_timestamp(value: str, default_tz: tzinfo | None = None) -> datetime:
    """Parse ISO-8601 or Ticket Tool human timestamps into a UTC datetime.

    ISO-8601 strings with explicit timezone/Z honor their offset; naive ISO defaults to
    default_tz or UTC. Human Ticket Tool timestamps (e.g. 'Dec 18, 2026 4:15 AM')
    default to default_tz or the local machine timezone before converting to UTC.
    """
    cleaned = _WS_RE.sub(" ", value.strip())
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        dt = None
        for fmt in HUMAN_TIMESTAMP_FORMATS:
            try:
                dt = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError(f"Unsupported timestamp format: {value!r}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz or _local_tz())
        return dt.astimezone(timezone.utc)

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz or timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_dt(value: str) -> datetime:
    """Parse an ISO-8601 timestamp (or Ticket Tool timestamp with UTC default) into UTC datetime."""
    return parse_timestamp(value, default_tz=timezone.utc)


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically via a unique sibling temporary file (concurrency-safe)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
            tmp_path = Path(fh.name)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write formatted JSON atomically."""
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def load_json_or_default(path: Path, default: Any) -> Any:
    """Load JSON file if it exists, otherwise return a fresh copy of default."""
    if not path.exists():
        return json.loads(json.dumps(default))
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def parse_ticket_url(url: str) -> dict[str, Any]:
    """Extract bucket_id, channel_id, and slug from a Ticket Tool transcript URL."""
    cleaned = url.strip()
    match = TICKET_URL_RE.search(cleaned)
    if match:
        return {
            "url": cleaned,
            "bucket_id": match.group(1),
            "channel_id": match.group(2),
            "slug": match.group(3),
        }
    fallback_id = "sha256-" + hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
    return {
        "url": cleaned,
        "bucket_id": None,
        "channel_id": fallback_id,
        "slug": None,
    }


def parse_queue(
    urls: list[str] | None = None,
    queue_file: Path | None = None,
    index_file: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Collect URLs from arguments + queue file, deduplicate, and skip audited IDs."""
    raw_urls: list[str] = []
    if urls:
        for item in urls:
            stripped = item.strip()
            if stripped and not stripped.startswith("#"):
                raw_urls.append(stripped)

    if queue_file and queue_file.exists():
        for line in queue_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                raw_urls.append(stripped)

    index_data = (
        load_json_or_default(index_file, {"schema_version": SCHEMA_VERSION, "tickets": {}})
        if index_file
        else {"schema_version": SCHEMA_VERSION, "tickets": {}}
    )
    audited_tickets = index_data.get("tickets", {})

    seen_in_batch: set[str] = set()
    pending: list[dict[str, Any]] = []
    skipped_already_audited: list[dict[str, Any]] = []
    duplicate_in_batch: list[dict[str, Any]] = []

    for url in raw_urls:
        parsed = parse_ticket_url(url)
        cid = parsed["channel_id"]
        if cid in seen_in_batch:
            duplicate_in_batch.append(parsed)
            continue
        seen_in_batch.add(cid)

        if not force and cid in audited_tickets:
            skipped_already_audited.append(
                {
                    **parsed,
                    "verdict": audited_tickets[cid].get("verdict"),
                    "audited_at": audited_tickets[cid].get("audited_at"),
                }
            )
            continue
        pending.append(parsed)

    return {
        "pending": pending,
        "skipped_already_audited": skipped_already_audited,
        "duplicate_in_batch": duplicate_in_batch,
    }


def canonicalize_variant(variant: str | None) -> str:
    """Normalize Adopt Me variant strings to Normal, N, M, or NA."""
    raw = (variant or "Normal").strip().lower()
    mapping = {
        "": "Normal",
        "normal": "Normal",
        "norm": "Normal",
        "reg": "Normal",
        "regular": "Normal",
        "n": "N",
        "neon": "N",
        "m": "M",
        "mega": "M",
        "mega neon": "M",
        "na": "NA",
        "n/a": "NA",
        "none": "NA",
    }
    if raw not in mapping:
        raise ValueError(f"Unsupported variant '{variant}'. Expected one of Normal, N, M, NA.")
    return mapping[raw]


def canonicalize_potions(potions: str | None) -> str:
    """Normalize Adopt Me potion modifiers to NP, F, R, FR, or NA."""
    raw = (potions or "NP").strip().lower()
    mapping = {
        "": "NP",
        "np": "NP",
        "no pot": "NP",
        "no potion": "NP",
        "none": "NP",
        "f": "F",
        "fly": "F",
        "r": "R",
        "ride": "R",
        "fr": "FR",
        "rf": "FR",
        "fly ride": "FR",
        "fly/ride": "FR",
        "na": "NA",
        "n/a": "NA",
    }
    if raw not in mapping:
        raise ValueError(f"Unsupported potions '{potions}'. Expected one of NP, F, R, FR, NA.")
    return mapping[raw]


def normalize_item_key(item: str, variant: str = "Normal", potions: str = "NP") -> str:
    """Build deterministic cache key: '<snake_case_name>|<Variant>|<Potions>'."""
    cleaned_name = _ITEM_SEP_RE.sub(" ", item.strip().lower()).strip().replace(" ", "_")
    if not cleaned_name:
        raise ValueError("Item name cannot be empty.")
    cleaned_name = ITEM_ALIASES.get(cleaned_name, cleaned_name)
    norm_variant = canonicalize_variant(variant)
    norm_potions = canonicalize_potions(potions)
    return f"{cleaned_name}|{norm_variant}|{norm_potions}"


def parse_donor_roles(roles: list[str] | None) -> dict[str, Any]:
    """Parse ?gform2 Roles list for level, giveaway-ban, VIP/Staff, and Robux GC eligibility."""
    if not roles:
        return {
            "roles_visible": False,
            "highest_level": None,
            "is_below_level_10": None,
            "is_giveaway_banned": None,
            "has_vip_access": None,
            "has_staff_access": None,
            "is_moderator_plus": None,
            "can_host_robux_gc": None,
            "normalized_roles": [],
        }
    norm_roles = [_WS_RE.sub(" ", r.strip().lstrip("@").lower()) for r in roles if r.strip()]
    levels: list[int] = []
    for role in norm_roles:
        m = _LEVEL_ROLE_RE.match(role)
        if m:
            levels.append(int(m.group(1)))
    highest_level = max(levels) if levels else None
    is_below_level_10 = (highest_level < 10) if highest_level is not None else True
    is_giveaway_banned = any("giveaway ban" in r or "gw ban" in r for r in norm_roles)
    has_vip_access = any(r in VIP_ACCESS_ROLES for r in norm_roles)
    has_staff_access = any(r in STAFF_ACCESS_ROLES for r in norm_roles)
    is_moderator_plus = any(r in MODERATOR_PLUS_ROLES for r in norm_roles)
    can_host_robux_gc = any(r in ROBUX_GC_ALLOWED_ROLES for r in norm_roles)
    return {
        "roles_visible": True,
        "highest_level": highest_level,
        "is_below_level_10": is_below_level_10,
        "is_giveaway_banned": is_giveaway_banned,
        "has_vip_access": has_vip_access,
        "has_staff_access": has_staff_access,
        "is_moderator_plus": is_moderator_plus,
        "can_host_robux_gc": can_host_robux_gc,
        "normalized_roles": norm_roles,
    }


def _lookup_cache_entry(
    cache_data: dict[str, Any],
    item: str,
    variant: str = "Normal",
    potions: str = "NP",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Lookup a single item inside an already-loaded cache_data dict."""
    key = normalize_item_key(item, variant, potions)
    ttl_hours = float(cache_data.get("ttl_hours", 24))
    entry = cache_data.get("entries", {}).get(key)
    if entry is None:
        return {"status": "MISS", "key": key, "entry": None}

    updated_at = parse_iso_dt(entry["updated_at"])
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = ref_now - updated_at
    if age > timedelta(hours=ttl_hours) or age < timedelta(seconds=0):
        return {
            "status": "EXPIRED",
            "key": key,
            "age_hours": round(age.total_seconds() / 3600.0, 2),
            "entry": entry,
        }
    return {
        "status": "HIT",
        "key": key,
        "age_hours": round(age.total_seconds() / 3600.0, 2),
        "entry": entry,
    }


def cache_get(
    cache_file: Path,
    item: str,
    variant: str = "Normal",
    potions: str = "NP",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read an item from the 24h Elvebredd cache, returning HIT, EXPIRED, or MISS."""
    cache_data = load_json_or_default(
        cache_file, {"schema_version": SCHEMA_VERSION, "ttl_hours": 24, "entries": {}}
    )
    return _lookup_cache_entry(cache_data, item, variant, potions, now=now)


def cache_get_batch(
    cache_file: Path,
    items: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read multiple items from the 24h Elvebredd cache in a single disk read."""
    cache_data = load_json_or_default(
        cache_file, {"schema_version": SCHEMA_VERSION, "ttl_hours": 24, "entries": {}}
    )
    results: list[dict[str, Any]] = []
    hits: list[dict[str, Any]] = []
    misses: list[dict[str, Any]] = []
    for raw in items:
        item_name = raw.get("item") or raw.get("name") or ""
        variant = raw.get("variant", "Normal")
        potions = raw.get("potions", "NP")
        res = _lookup_cache_entry(cache_data, item_name, variant, potions, now=now)
        rec = {
            "item": _WS_RE.sub(" ", item_name.strip()),
            "variant": canonicalize_variant(variant),
            "potions": canonicalize_potions(potions),
            **res,
        }
        results.append(rec)
        if res["status"] == "HIT":
            hits.append(rec)
        else:
            misses.append(rec)
    return {"results": results, "hits": hits, "misses": misses}


def cache_set(
    cache_file: Path,
    item: str,
    variant: str = "Normal",
    potions: str = "NP",
    shark_value: float = 0.0,
    frost_value: float | None = None,
    notes: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Upsert an item's Shark (and optional Frost) value in the Elvebredd cache."""
    if shark_value < 0:
        raise ValueError("shark_value cannot be negative.")
    key = normalize_item_key(item, variant, potions)
    cache_data = load_json_or_default(
        cache_file, {"schema_version": SCHEMA_VERSION, "ttl_hours": 24, "entries": {}}
    )
    entry = {
        "item": _WS_RE.sub(" ", item.strip()),
        "variant": canonicalize_variant(variant),
        "potions": canonicalize_potions(potions),
        "shark_value": float(shark_value),
        "frost_value": float(frost_value) if frost_value is not None else None,
        "updated_at": utc_now_iso(now),
        "notes": notes,
    }
    cache_data.setdefault("entries", {})[key] = entry
    atomic_write_json(cache_file, cache_data)
    return {"status": "SAVED", "key": key, "entry": entry}


def cache_set_batch(
    cache_file: Path,
    items: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    """Upsert multiple Elvebredd cache entries in a single read and single atomic write."""
    cache_data = load_json_or_default(
        cache_file, {"schema_version": SCHEMA_VERSION, "ttl_hours": 24, "entries": {}}
    )
    entries = cache_data.setdefault("entries", {})
    ts = utc_now_iso(now)
    saved: list[dict[str, Any]] = []
    for raw in items:
        item_name = raw.get("item") or raw.get("name") or ""
        variant = raw.get("variant", "Normal")
        potions = raw.get("potions", "NP")
        raw_val = raw["shark_value"] if "shark_value" in raw else raw.get("value")
        if raw_val is None:
            raise ValueError(f"Missing shark_value/value for item '{item_name}'.")
        shark_val = float(raw_val)
        if shark_val < 0:
            raise ValueError(f"shark_value cannot be negative for item '{item_name}'.")
        frost_val = raw.get("frost_value")
        key = normalize_item_key(item_name, variant, potions)
        entry = {
            "item": _WS_RE.sub(" ", item_name.strip()),
            "variant": canonicalize_variant(variant),
            "potions": canonicalize_potions(potions),
            "shark_value": shark_val,
            "frost_value": float(frost_val) if frost_val is not None else None,
            "updated_at": ts,
            "notes": raw.get("notes"),
        }
        entries[key] = entry
        saved.append({"key": key, "entry": entry})
    atomic_write_json(cache_file, cache_data)
    return {"status": "SAVED", "count": len(saved), "saved": saved}


def parse_discord_channel_link(link: str | None) -> dict[str, Any]:
    """Extract guild_id, channel_id, message_id, and mapped category from a Discord URL."""
    if not link or not link.strip():
        return {
            "present": False,
            "valid_url": False,
            "guild_id": None,
            "channel_id": None,
            "message_id": None,
            "category": "MISSING",
        }
    match = DISCORD_LINK_RE.search(link.strip())
    if not match:
        return {
            "present": True,
            "valid_url": False,
            "guild_id": None,
            "channel_id": None,
            "message_id": None,
            "category": "UNKNOWN",
        }
    guild_id, channel_id, message_id = match.group(1), match.group(2), match.group(3)
    if guild_id != GUILD_ID:
        category = "UNKNOWN"
    else:
        category = CHANNEL_ID_TO_CATEGORY.get(channel_id, "UNKNOWN")
    return {
        "present": True,
        "valid_url": True,
        "guild_id": guild_id,
        "channel_id": channel_id,
        "message_id": message_id,
        "category": category,
    }


def _round_num(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def elvebredd_frost_round(value: float | None) -> float | None:
    """Round an exact Frost value to 2 decimal places (half-up), matching Elvebredd's Frost tab."""
    if value is None:
        return None
    dec = Decimal(f"{float(value):.10f}").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return float(dec)


def format_frost_display(exact_frost: float | None) -> str | None:
    """Format Frost as Elvebredd 2-decimal primary, with 4-decimal exact in parentheses when different."""
    if exact_frost is None:
        return None
    elve = elvebredd_frost_round(exact_frost)
    assert elve is not None
    if abs(elve - float(exact_frost)) >= 0.00005:
        return f"{elve:.2f} Frost ({float(exact_frost):.4f} exact)"
    return f"{elve:.2f} Frost"


def _resolve_track(requested_type: str, posted_category: str) -> str:
    """Resolve whether ticket is on VIP, STAFF, or REGULAR track."""
    if requested_type in {"VIP_DROP", "VIP_GIVEAWAY"}:
        return "VIP"
    if requested_type in {"STAFF_DROP", "STAFF_GIVEAWAY"}:
        return "STAFF"
    if requested_type in {"UNKNOWN", "MISSING", ""}:
        if posted_category == "VIP_GIVEAWAY":
            return "VIP"
        if posted_category == "STAFF_GIVEAWAY":
            return "STAFF"
    return "REGULAR"


def _evaluate_adopt_me_category(
    min_shark: float, requested_type: str, posted_category: str
) -> tuple[str, str, str]:
    """Return (computed_category, r3_status, r3_reason) for Adopt Me per-winner Shark."""
    track = _resolve_track(requested_type, posted_category)
    if track == "VIP":
        if min_shark < 3.5:
            return (
                "DISQUALIFIED",
                "FAIL",
                f"Min winner payout {min_shark} Shark is strictly below the 3.5 Shark VIP floor.",
            )
        computed = "VIP_DROP" if min_shark < 5.0 else "VIP_GIVEAWAY"
        return (
            computed,
            "PASS",
            f"Min winner payout {min_shark} Shark qualifies for {computed} in #vip-giveaways.",
        )

    if track == "STAFF":
        if min_shark < 0.4:
            return (
                "DISQUALIFIED",
                "FAIL",
                f"Min winner payout {min_shark} Shark is strictly below the 0.4 Shark floor.",
            )
        computed = "STAFF_DROP" if min_shark < 5.0 else "STAFF_GIVEAWAY"
        return (
            computed,
            "PASS",
            f"Min winner payout {min_shark} Shark qualifies for {computed} in #staff-giveaways.",
        )

    if min_shark < 0.4:
        return (
            "DISQUALIFIED",
            "FAIL",
            f"Min winner payout {min_shark} Shark is strictly below the 0.4 Shark floor.",
        )

    computed = "DROP" if min_shark < 5.0 else "GIVEAWAY"
    if posted_category in {"DROP", "GIVEAWAY"}:
        if posted_category == computed:
            return (
                computed,
                "PASS",
                f"Min winner payout {min_shark} Shark matches {computed}.",
            )
        return (
            computed,
            "FAIL",
            f"Min winner payout {min_shark} Shark qualifies for {computed}, not {posted_category}.",
        )
    if posted_category in {"VIP_GIVEAWAY", "STAFF_GIVEAWAY"}:
        return (
            computed,
            "FAIL",
            f"Regular {computed} ({min_shark} Shark) cannot be posted in {posted_category}.",
        )
    if requested_type in {"DROP", "GIVEAWAY"} and requested_type != computed:
        return (
            computed,
            "FAIL",
            f"Min winner payout {min_shark} Shark qualifies for {computed}, not {requested_type}.",
        )
    return (
        computed,
        "PASS",
        f"Min winner payout is {min_shark} Shark (computed category: {computed}).",
    )


def _evaluate_robux_category(
    min_robux: float,
    requested_type: str,
    posted_category: str,
    is_gift_card_or_pass: bool = False,
    role_info: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Return (computed_category, r3_status, r3_reason) for Robux per-winner payouts."""
    if min_robux < 100:
        return (
            "DISQUALIFIED",
            "FAIL",
            f"Min winner payout {min_robux} Robux is strictly below the 100 Robux floor.",
        )

    track = _resolve_track(requested_type, posted_category)
    is_drop_tier = min_robux <= 499
    if track == "VIP":
        computed = "VIP_DROP" if is_drop_tier else "VIP_GIVEAWAY"
    elif track == "STAFF":
        computed = "STAFF_DROP" if is_drop_tier else "STAFF_GIVEAWAY"
    else:
        computed = "DROP" if is_drop_tier else "GIVEAWAY"

    if is_gift_card_or_pass and role_info and role_info["roles_visible"]:
        if not role_info["can_host_robux_gc"]:
            return (
                computed,
                "FAIL",
                "Robux Gift Cards / Passes are allowed only for Stocker, Senior Stocker, or Moderator+.",
            )

    if track == "REGULAR" and posted_category in {"DROP", "GIVEAWAY"} and posted_category != computed:
        return (
            computed,
            "FAIL",
            f"Min winner payout {min_robux} Robux qualifies for {computed}, not {posted_category}.",
        )
    return (computed, "PASS", f"Min winner payout {min_robux} Robux qualifies for {computed}.")


def _evaluate_house_category(
    payouts: list[dict[str, Any]], requested_type: str, posted_category: str
) -> tuple[str, str, str]:
    """Return (computed_category, r3_status, r3_reason) for House giveaways/drops."""
    counts: list[int] = []
    for payout in payouts:
        for item in payout.get("items", []):
            cnt = item.get("house_item_count")
            if cnt is None:
                return ("UNCLEAR", "UNCLEAR", "House item count missing; cannot classify Drop vs Giveaway.")
            counts.append(int(cnt))
    if not counts:
        return ("UNCLEAR", "UNCLEAR", "No house items provided.")
    if any(c == 0 for c in counts):
        return ("DISQUALIFIED", "FAIL", "Empty houses (0 items) cannot be given away.")
    if any(c < 100 for c in counts):
        return ("UNCLEAR", "UNCLEAR", f"House item count {min(counts)} is below the 100-item Small House range.")

    min_count = min(counts)
    track = _resolve_track(requested_type, posted_category)
    is_drop_tier = min_count <= 2000
    if track == "VIP":
        computed = "VIP_DROP" if is_drop_tier else "VIP_GIVEAWAY"
    elif track == "STAFF":
        computed = "STAFF_DROP" if is_drop_tier else "STAFF_GIVEAWAY"
    else:
        computed = "DROP" if is_drop_tier else "GIVEAWAY"

    if track == "REGULAR" and posted_category in {"DROP", "GIVEAWAY"} and posted_category != computed:
        return (
            computed,
            "FAIL",
            f"House item count ({min_count}) qualifies for {computed}, not {posted_category}.",
        )
    return (computed, "PASS", f"House item count ({min_count}) maps to {computed}.")


def _expected_proofs_channel(computed_category: str, requested_type: str) -> tuple[str, str]:
    """Return (channel_id, label) strictly matching expected/requested category."""
    channel_id = (
        PROOFS_CHANNELS.get(computed_category)
        or PROOFS_CHANNELS.get(requested_type)
        or GW_PROOFS_CHANNEL_ID
    )
    return channel_id, PROOFS_CHANNEL_LABELS[channel_id]


def _evaluate_staff_timeliness(
    gaps: Any,
    *,
    cancelled_without_launch: bool,
    default_tz: tzinfo | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Deterministically evaluate R18 (mid-ticket staff response gaps < 24h)."""
    if gaps is None:
        if cancelled_without_launch:
            return (
                "NOT_APPLICABLE",
                "Ticket cancelled/closed without launching and no mid-ticket staff stall recorded.",
                [],
            )
        return (
            "UNCLEAR",
            "Mid-ticket staff response gaps not provided to verify < 24h timeliness threshold.",
            [],
        )

    if not isinstance(gaps, list):
        return (
            "UNCLEAR",
            "staff_response_gaps must be a list of gap objects.",
            [],
        )

    gap_summaries: list[dict[str, Any]] = []
    unexcused_over: list[tuple[str, float]] = []
    unexcused_under: list[float] = []
    excused_over: list[tuple[str, float]] = []
    has_unreadable = False

    for idx, item in enumerate(gaps):
        if not isinstance(item, dict):
            has_unreadable = True
            gap_summaries.append(
                {
                    "label": f"Gap #{idx + 1}",
                    "elapsed_hours": None,
                    "excused": False,
                    "excuse_reason": None,
                    "exceeds_threshold": False,
                }
            )
            continue

        label = str(item.get("label") or f"Gap #{idx + 1}").strip()
        excused = bool(item.get("excused", False))
        excuse_reason = item.get("excuse_reason")
        raw_hours: float | None = None

        if item.get("elapsed_hours") is not None:
            try:
                raw_hours = float(item["elapsed_hours"])
            except (TypeError, ValueError):
                raw_hours = None
        elif item.get("started_at") and item.get("responded_at"):
            try:
                start_dt = parse_timestamp(str(item["started_at"]), default_tz=default_tz)
                end_dt = parse_timestamp(str(item["responded_at"]), default_tz=default_tz)
                raw_hours = (end_dt - start_dt).total_seconds() / 3600.0
            except ValueError:
                raw_hours = None

        if raw_hours is None or raw_hours < 0.0:
            has_unreadable = True
            raw_hours = None

        exceeds = raw_hours is not None and raw_hours >= STAFF_DELAY_THRESHOLD_HOURS
        gap_summaries.append(
            {
                "label": label,
                "elapsed_hours": round(raw_hours, 2) if raw_hours is not None else None,
                "excused": excused,
                "excuse_reason": excuse_reason,
                "exceeds_threshold": exceeds,
            }
        )

        if raw_hours is not None:
            if exceeds and not excused:
                unexcused_over.append((label, raw_hours))
            elif exceeds and excused:
                excused_over.append((label, raw_hours))
            elif not excused:
                unexcused_under.append(raw_hours)

    if unexcused_over:
        details = ", ".join(f"{lbl} ({hrs:.2f}h)" for lbl, hrs in unexcused_over)
        return (
            "FAIL",
            f"Unexcused mid-ticket staff delay >= 24h: {details} (MINOR).",
            gap_summaries,
        )
    if cancelled_without_launch:
        return (
            "NOT_APPLICABLE",
            "Ticket cancelled/closed without launching and no unexcused mid-ticket staff delay >= 24h.",
            gap_summaries,
        )
    if has_unreadable:
        return (
            "UNCLEAR",
            "One or more mid-ticket staff response timestamps were missing or invalid.",
            gap_summaries,
        )
    if not gaps:
        return (
            "PASS",
            "No mid-ticket staff response delays >= 24h (0 multi-step waits after initial staff reply).",
            gap_summaries,
        )

    if unexcused_under:
        max_h = max(unexcused_under)
        base_msg = f"All unexcused mid-ticket staff response gaps are < 24h (max {max_h:.2f}h)."
    else:
        base_msg = "All mid-ticket staff response gaps >= 24h are validly excused."
    if excused_over:
        exc_desc = ", ".join(f"{lbl} ({hrs:.2f}h)" for lbl, hrs in excused_over)
        base_msg += f" Excused gap(s): {exc_desc}."
    return ("PASS", base_msg, gap_summaries)


def evaluate_math(
    payload: dict[str, Any],
    cache_file: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate R3, R4, R5, R6, R9, R14, R15, optional R16/R17, and R18."""
    item_category = payload.get("item_category", "ADOPT_ME")
    requested_type = payload.get("requested_type", "UNKNOWN")
    duration_minutes = payload.get("duration_minutes")
    claim_time_minutes = payload.get("claim_time_minutes")
    bypasser_count = payload.get("bypasser_count")
    is_drawing = bool(payload.get("is_drawing", False))
    is_robux_gc = bool(payload.get("is_robux_gift_card_or_pass", False))
    payouts_in = payload.get("per_winner_payouts") or []
    winner_count = payload.get("winner_count") or (len(payouts_in) if payouts_in else None)
    role_info = parse_donor_roles(payload.get("donor_roles"))

    tz_offset_hours = payload.get("timezone_offset_hours")
    default_tz = (
        timezone(timedelta(hours=float(tz_offset_hours)))
        if tz_offset_hours is not None
        else None
    )
    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    cache_data = (
        load_json_or_default(
            cache_file, {"schema_version": SCHEMA_VERSION, "ttl_hours": 24, "entries": {}}
        )
        if cache_file is not None
        else None
    )
    missing_cache_items: list[dict[str, Any]] = []
    seen_missing_keys: set[str] = set()

    def _record_missing(item_name: str, variant: str, potions: str, status: str, key: str) -> None:
        if key not in seen_missing_keys:
            seen_missing_keys.add(key)
            missing_cache_items.append(
                {
                    "item": item_name,
                    "variant": variant,
                    "potions": potions,
                    "key": key,
                    "status": status,
                }
            )

    frost_dragon_shark = payload.get("frost_dragon_shark_value")
    if frost_dragon_shark is None and cache_data is not None:
        frost_lookup = _lookup_cache_entry(cache_data, "Frost Dragon", "Normal", "FR", now=ref_now)
        if frost_lookup["status"] == "HIT":
            frost_dragon_shark = frost_lookup["entry"]["shark_value"]
        elif item_category == "ADOPT_ME":
            _record_missing("Frost Dragon", "Normal", "FR", frost_lookup["status"], frost_lookup["key"])

    link_info = parse_discord_channel_link(payload.get("posted_link"))
    posted_category = link_info["category"]

    # Aggregate per-winner payouts
    per_winner_summary: list[dict[str, Any]] = []
    resolved_per_winner_payouts: list[dict[str, Any]] = []
    raw_frost_totals: list[float] = []
    missing_shark = False
    missing_robux = False
    summed_item_count = 0

    for idx, payout in enumerate(payouts_in, start=1):
        w_index = payout.get("winner_index", idx)
        items = payout.get("items") or []
        w_shark = 0.0
        w_robux = 0.0
        w_has_shark = False
        w_has_robux = False
        resolved_items: list[dict[str, Any]] = []
        for item in items:
            qty = int(item.get("quantity", 1))
            summed_item_count += qty
            u_shark = item.get("unit_shark_value")
            u_robux = item.get("unit_robux")
            resolved_source = item.get("source")
            resolved_looked_up_at = item.get("looked_up_at")
            if u_robux is None and item.get("unit_usd") is not None:
                u_robux = float(item["unit_usd"]) * 100.0

            if u_shark is None and item_category == "ADOPT_ME" and cache_data is not None and item.get("name"):
                raw_var = item.get("variant", "Normal")
                raw_pot = item.get("potions", "NP")
                norm_var = canonicalize_variant(raw_var)
                norm_pot = canonicalize_potions(raw_pot)
                lookup = _lookup_cache_entry(cache_data, item["name"], norm_var, norm_pot, now=ref_now)
                if lookup["status"] != "HIT" and (norm_var == "NA" or norm_pot == "NA"):
                    fb_var = "Normal" if norm_var == "NA" else norm_var
                    fb_pot = "NP" if norm_pot == "NA" else norm_pot
                    fb_lookup = _lookup_cache_entry(cache_data, item["name"], fb_var, fb_pot, now=ref_now)
                    if fb_lookup["status"] == "HIT":
                        lookup = fb_lookup
                if lookup["status"] == "HIT":
                    u_shark = lookup["entry"]["shark_value"]
                    resolved_source = "cache"
                    resolved_looked_up_at = lookup["entry"]["updated_at"]
                else:
                    miss_var = "Normal" if norm_var == "NA" else norm_var
                    miss_pot = "NP" if norm_pot == "NA" else norm_pot
                    _record_missing(
                        item["name"],
                        miss_var,
                        miss_pot,
                        lookup["status"],
                        normalize_item_key(item["name"], miss_var, miss_pot),
                    )

            if u_shark is not None:
                w_shark += float(u_shark) * qty
                w_has_shark = True
            elif item_category == "ADOPT_ME":
                missing_shark = True
            if u_robux is not None:
                w_robux += float(u_robux) * qty
                w_has_robux = True
            elif item_category == "ROBUX":
                missing_robux = True

            default_var = "Normal" if item_category == "ADOPT_ME" else "NA"
            default_pot = "NP" if item_category == "ADOPT_ME" else "NA"
            item_var = canonicalize_variant(item.get("variant", default_var))
            item_pot = canonicalize_potions(item.get("potions", default_pot))
            if resolved_source is None:
                if u_shark is not None:
                    resolved_source = "live"
                elif u_robux is not None or item.get("house_item_count") is not None:
                    resolved_source = "form"
                else:
                    resolved_source = "na"
            resolved_items.append(
                {
                    "name": item.get("name") or "Item",
                    "variant": item_var,
                    "potions": item_pot,
                    "quantity": qty,
                    "unit_shark_value": float(u_shark) if u_shark is not None else None,
                    "unit_robux": float(u_robux) if u_robux is not None else None,
                    "house_item_count": (
                        int(item["house_item_count"])
                        if item.get("house_item_count") is not None
                        else None
                    ),
                    "source": resolved_source,
                    "looked_up_at": resolved_looked_up_at,
                }
            )

        w_frost = (
            (w_shark / float(frost_dragon_shark))
            if (w_has_shark and frost_dragon_shark and frost_dragon_shark > 0)
            else None
        )
        if w_frost is not None:
            raw_frost_totals.append(w_frost)
        w_shark_out = _round_num(w_shark) if w_has_shark else None
        w_frost_out = _round_num(w_frost, 6)
        w_robux_out = _round_num(w_robux, 2) if w_has_robux else None
        per_winner_summary.append(
            {
                "winner_index": w_index,
                "total_shark_value": w_shark_out,
                "total_frost_value": w_frost_out,
                "total_robux": w_robux_out,
            }
        )
        resolved_per_winner_payouts.append(
            {
                "winner_index": w_index,
                "items": resolved_items,
                "total_shark_value": w_shark_out,
                "total_frost_value": w_frost_out,
                "total_robux": w_robux_out,
            }
        )

    total_item_count = payload.get("total_item_count")
    if total_item_count is None and payouts_in:
        total_item_count = summed_item_count

    shark_totals = [p["total_shark_value"] for p in per_winner_summary if p["total_shark_value"] is not None]
    robux_totals = [p["total_robux"] for p in per_winner_summary if p["total_robux"] is not None]

    min_winner_shark = min(shark_totals) if (shark_totals and not missing_shark) else None
    total_shark = _round_num(sum(shark_totals)) if (shark_totals and not missing_shark) else None
    raw_min_frost = min(raw_frost_totals) if (raw_frost_totals and not missing_shark) else None
    raw_total_frost = sum(raw_frost_totals) if (raw_frost_totals and not missing_shark) else None
    min_winner_frost = _round_num(raw_min_frost, 6)
    total_frost = _round_num(raw_total_frost, 6)
    elve_min_frost = elvebredd_frost_round(raw_min_frost)
    elve_total_frost = elvebredd_frost_round(raw_total_frost)
    min_winner_robux = min(robux_totals) if (robux_totals and not missing_robux) else None
    total_robux = _round_num(sum(robux_totals), 2) if (robux_totals and not missing_robux) else None

    track = _resolve_track(requested_type, posted_category)

    # R3: Eligible Item Types & Exact Placement
    if item_category == "ADOPT_ME":
        if min_winner_shark is None:
            computed_category, r3_status, r3_reason = (
                "UNCLEAR",
                "UNCLEAR",
                "Missing Elvebredd Shark value for one or more Adopt Me items.",
            )
        else:
            computed_category, r3_status, r3_reason = _evaluate_adopt_me_category(
                min_winner_shark, requested_type, posted_category
            )
    elif item_category == "ROBUX":
        if min_winner_robux is None:
            computed_category, r3_status, r3_reason = (
                "UNCLEAR",
                "UNCLEAR",
                "Missing Robux payout value for one or more winners.",
            )
        else:
            computed_category, r3_status, r3_reason = _evaluate_robux_category(
                min_winner_robux,
                requested_type,
                posted_category,
                is_gift_card_or_pass=is_robux_gc,
                role_info=role_info,
            )
    elif item_category == "HOUSE":
        computed_category, r3_status, r3_reason = _evaluate_house_category(
            payouts_in, requested_type, posted_category
        )
    elif item_category == "NITRO_OR_DISCORD_SHOP":
        if track == "VIP":
            computed_category = "VIP_GIVEAWAY"
        elif track == "STAFF":
            computed_category = "STAFF_GIVEAWAY"
        else:
            computed_category = "GIVEAWAY"
        if track == "REGULAR" and posted_category not in {"GIVEAWAY", "UNKNOWN", "MISSING"}:
            r3_status = "FAIL"
            r3_reason = f"Discord Nitro / Shop items must go in GIVEAWAY (#giveaways), not {posted_category}."
        else:
            r3_status = "PASS"
            r3_reason = f"Discord Nitro / Shop item qualifies for {computed_category}."
    else:
        computed_category = "UNCLEAR"
        r3_status = "UNCLEAR"
        r3_reason = f"Item category '{item_category}' requires manual eligibility verification."

    # Determine category used for duration/claim/bypasser rules
    if computed_category in {
        "DROP",
        "GIVEAWAY",
        "VIP_DROP",
        "VIP_GIVEAWAY",
        "STAFF_DROP",
        "STAFF_GIVEAWAY",
    }:
        rule_category = computed_category
    elif posted_category in {"DROP", "GIVEAWAY", "VIP_GIVEAWAY", "STAFF_GIVEAWAY"}:
        rule_category = posted_category
    else:
        rule_category = requested_type

    is_drop = rule_category in {"DROP", "VIP_DROP", "STAFF_DROP"}
    is_giveaway = rule_category in {"GIVEAWAY", "VIP_GIVEAWAY", "STAFF_GIVEAWAY"}

    # R4: Duration & Max Winners
    if duration_minutes is None or winner_count is None:
        r4_status = "UNCLEAR"
        r4_reason = "Missing duration_minutes or winner_count."
    elif is_drop:
        if 10 <= duration_minutes <= 1440 and winner_count <= 5:
            r4_status = "PASS"
            r4_reason = f"Drop duration {duration_minutes}m (10m-1440m) and {winner_count} winner(s) (<=5) pass."
        else:
            r4_status = "FAIL"
            r4_reason = (
                f"Drop bounds violated (duration={duration_minutes}m must be 10-1440m; "
                f"winners={winner_count} must be <=5)."
            )
    elif is_giveaway:
        if winner_count > 10:
            r4_status = "FAIL"
            r4_reason = f"Giveaway has {winner_count} winners (maximum is 10)."
        elif duration_minutes < 30:
            r4_status = "FAIL"
            r4_reason = f"Giveaway duration {duration_minutes}m is below the 30m minimum."
        elif item_category == "ROBUX":
            if min_winner_robux is None:
                r4_status = "UNCLEAR"
                r4_reason = "Missing per-winner Robux to determine 3d vs 7d max duration."
            else:
                max_dur = 4320 if min_winner_robux <= 5000 else 10080
                if duration_minutes <= max_dur:
                    r4_status = "PASS"
                    r4_reason = (
                        f"Robux giveaway duration {duration_minutes}m <= {max_dur}m max "
                        f"for {min_winner_robux} Robux/winner, {winner_count} winner(s)."
                    )
                else:
                    r4_status = "FAIL"
                    r4_reason = (
                        f"Robux giveaway duration {duration_minutes}m exceeds {max_dur}m max "
                        f"for {min_winner_robux} Robux/winner."
                    )
        else:
            if elve_total_frost is not None and raw_total_frost is not None:
                max_dur = 7200 if elve_total_frost < 0.3 else 10080
                frost_disp = format_frost_display(raw_total_frost)
                if duration_minutes <= max_dur:
                    r4_status = "PASS"
                    r4_reason = (
                        f"Giveaway duration {duration_minutes}m <= {max_dur}m max "
                        f"({frost_disp}), {winner_count} winner(s)."
                    )
                else:
                    r4_status = "FAIL"
                    r4_reason = (
                        f"Giveaway duration {duration_minutes}m exceeds {max_dur}m max "
                        f"({frost_disp})."
                    )
            else:
                if duration_minutes <= 7200:
                    r4_status = "PASS"
                    r4_reason = f"Giveaway duration {duration_minutes}m <= 5d (7200m) and {winner_count} winner(s)."
                elif duration_minutes <= 10080:
                    r4_status = "UNCLEAR"
                    r4_reason = (
                        f"Duration {duration_minutes}m is between 5d and 7d, which requires total_frost >= 0.3 "
                        "(Frost conversion unavailable)."
                    )
                else:
                    r4_status = "FAIL"
                    r4_reason = f"Giveaway duration {duration_minutes}m exceeds the 7d (10080m) absolute maximum."
    else:
        r4_status = "UNCLEAR"
        r4_reason = f"Cannot evaluate R4 without a Drop/Giveaway category (got {rule_category})."

    # R5: Claim Time Formula
    if duration_minutes is None or claim_time_minutes is None:
        r5_status = "UNCLEAR"
        r5_reason = "Missing duration_minutes or claim_time_minutes."
    elif is_drop:
        min_claim = 10.0 if duration_minutes <= 20 else (duration_minutes / 2.0)
        max_claim = 720.0
        if min_claim <= claim_time_minutes <= max_claim:
            r5_status = "PASS"
            r5_reason = f"Drop claim time {claim_time_minutes}m is within [{min_claim}m, {max_claim}m]."
        else:
            r5_status = "FAIL"
            r5_reason = f"Drop claim time {claim_time_minutes}m is outside allowed [{min_claim}m, {max_claim}m]."
    elif is_giveaway:
        min_claim = (duration_minutes / 2.0) if duration_minutes <= 1440 else 720.0
        max_claim = 1440.0
        if min_claim <= claim_time_minutes <= max_claim:
            r5_status = "PASS"
            r5_reason = f"Giveaway claim time {claim_time_minutes}m is within [{min_claim}m, {max_claim}m]."
        else:
            r5_status = "FAIL"
            r5_reason = f"Giveaway claim time {claim_time_minutes}m is outside allowed [{min_claim}m, {max_claim}m]."
    else:
        r5_status = "UNCLEAR"
        r5_reason = f"Cannot evaluate R5 without a Drop/Giveaway category (got {rule_category})."

    # R6: Computable & Role-Based Always Hold Triggers
    hold_triggers: list[str] = []
    if elve_total_frost is not None and raw_total_frost is not None and elve_total_frost >= 0.1:
        hold_triggers.append(f"total_frost_ge_0.1 ({format_frost_display(raw_total_frost)} >= 0.1)")
    if total_item_count is not None and total_item_count > 18:
        hold_triggers.append(f"over_18_items ({total_item_count} > 18)")
    if item_category == "NITRO_OR_DISCORD_SHOP":
        hold_triggers.append("nitro_or_discord_shop")
    if role_info["roles_visible"]:
        if role_info["is_below_level_10"]:
            hold_triggers.append(f"host_below_level_10 (highest_level={role_info['highest_level']})")
        if role_info["is_giveaway_banned"]:
            hold_triggers.append("host_giveaway_banned")
        if track == "VIP" and not role_info["has_vip_access"]:
            hold_triggers.append("no_vip_access")
        if track == "STAFF" and not role_info["has_staff_access"]:
            hold_triggers.append("no_staff_access")

    # R9: Drawing Giveaway Eligibility (>= 0.1 Frost per winner using Elvebredd 2-decimal rounding)
    if not is_drawing:
        r9_status = "NOT_APPLICABLE"
        r9_reason = "Not a drawing giveaway."
    elif elve_min_frost is None or raw_min_frost is None:
        r9_status = "UNCLEAR"
        r9_reason = "Drawing giveaway requires per-winner >= 0.1 Frost Value, but Frost conversion is missing."
    elif elve_min_frost >= 0.1:
        r9_status = "PASS"
        r9_reason = f"Drawing giveaway per-winner value {format_frost_display(raw_min_frost)} >= 0.1 Frost."
    else:
        r9_status = "FAIL"
        r9_reason = f"Drawing giveaway per-winner value {format_frost_display(raw_min_frost)} must be >= 0.1 Frost."

    # Check if Value Updates history lookup is warranted on older Adopt Me tickets
    ticket_age_hours = payload.get("ticket_age_hours")
    if ticket_age_hours is None:
        ts_ref = payload.get("closed_at") or payload.get("opened_at")
        if ts_ref:
            try:
                ref_dt = parse_timestamp(str(ts_ref), default_tz=default_tz)
                ticket_age_hours = max(0.0, (ref_now - ref_dt).total_seconds() / 3600.0)
            except ValueError:
                ticket_age_hours = None
    is_older_ticket = ticket_age_hours is None or float(ticket_age_hours) > 24.0
    near_boundary = False
    if min_winner_shark is not None:
        near_boundary = (
            (0.35 <= min_winner_shark <= 0.45)
            or (track == "VIP" and 3.15 <= min_winner_shark <= 3.85)
            or (4.5 <= min_winner_shark <= 5.5)
        )
    near_frost_boundary = False
    if raw_total_frost is not None:
        if 0.08 <= raw_total_frost <= 0.12:
            near_frost_boundary = True
        if (
            is_giveaway
            and duration_minutes is not None
            and duration_minutes > 7200
            and (0.25 <= raw_total_frost <= 0.35)
        ):
            near_frost_boundary = True
    if is_drawing and raw_min_frost is not None and (0.08 <= raw_min_frost <= 0.12):
        near_frost_boundary = True
    r4_frost_dependent_fail = bool(
        r4_status == "FAIL"
        and is_giveaway
        and duration_minutes is not None
        and 7200 < duration_minutes <= 10080
        and winner_count is not None
        and winner_count <= 10
    )
    needs_value_updates_check = bool(
        item_category == "ADOPT_ME"
        and is_older_ticket
        and (
            r3_status == "FAIL"
            or r4_frost_dependent_fail
            or r9_status == "FAIL"
            or near_boundary
            or near_frost_boundary
        )
    )

    # R14: Max Bypassers
    if bypasser_count is None or bypasser_count == 0:
        r14_status = "PASS"
        r14_reason = "No bypassers listed."
    elif is_drop:
        if bypasser_count <= 4:
            r14_status = "PASS"
            r14_reason = f"Drop bypassers {bypasser_count} <= 4."
        else:
            r14_status = "FAIL"
            r14_reason = f"Drop bypassers {bypasser_count} exceeds maximum of 4."
    elif is_giveaway:
        if bypasser_count <= 5:
            r14_status = "PASS"
            r14_reason = f"Giveaway bypassers {bypasser_count} <= 5."
        else:
            r14_status = "FAIL"
            r14_reason = f"Giveaway bypassers {bypasser_count} exceeds maximum of 5."
    else:
        r14_status = "UNCLEAR"
        r14_reason = f"Cannot check bypasser cap without Drop/Giveaway category (got {rule_category})."

    # R15: Posted Discord Channel Link Verification (strict VIP/Staff channel enforcement)
    expected_channels: set[str] = set()
    if computed_category == "DROP":
        expected_channels = {"DROP"}
    elif computed_category == "GIVEAWAY":
        expected_channels = {"GIVEAWAY"}
    elif computed_category in {"VIP_DROP", "VIP_GIVEAWAY"}:
        expected_channels = {"VIP_GIVEAWAY"}
    elif computed_category in {"STAFF_DROP", "STAFF_GIVEAWAY"}:
        expected_channels = {"STAFF_GIVEAWAY"}

    if not link_info["present"]:
        r15_status = "FAIL"
        r15_reason = "No Discord giveaway/drop launch link was posted in the ticket."
    elif not link_info["valid_url"] or link_info["guild_id"] != GUILD_ID:
        r15_status = "FAIL"
        r15_reason = f"Posted link '{payload.get('posted_link')}' is not a valid guild {GUILD_ID} channel link."
    elif posted_category == "UNKNOWN":
        r15_status = "FAIL"
        r15_reason = f"Posted channel ID {link_info['channel_id']} is not one of the 4 official giveaway/drop channels."
    elif expected_channels and posted_category not in expected_channels:
        r15_status = "FAIL"
        r15_reason = (
            f"Posted link points to {posted_category} ({link_info['channel_id']}), "
            f"expected {sorted(expected_channels)}."
        )
    elif not expected_channels and computed_category == "DISQUALIFIED":
        r15_status = "FAIL"
        r15_reason = f"Prize was disqualified under R3 yet was posted to {posted_category}."
    elif not expected_channels:
        r15_status = "UNCLEAR"
        r15_reason = f"Link points to {posted_category}, but computed_category is {computed_category}."
    else:
        r15_status = "PASS"
        r15_reason = f"Launch link verified in {posted_category} ({link_info['channel_id']})."

    # R16 & R17: Optional Closeout Proofs Link (category-specific) & Wait Window
    expected_proofs_channel_id, expected_proofs_label = _expected_proofs_channel(
        computed_category, requested_type
    )
    is_completed_payout = payload.get("is_completed_payout")
    gw_proofs_link = payload.get("gw_proofs_link")
    gw_proofs_posted_at = payload.get("gw_proofs_posted_at")
    closed_at = payload.get("closed_at")
    host_replied_after_proofs = payload.get("host_replied_after_proofs")

    if is_completed_payout is False:
        r16_status, r16_reason = "NOT_APPLICABLE", "Ticket cancelled/unclaimed with no payout."
        r17_status, r17_reason = "NOT_APPLICABLE", "Ticket cancelled/unclaimed with no payout."
    elif is_completed_payout is True or gw_proofs_link is not None:
        proof_info = parse_discord_channel_link(gw_proofs_link)
        if (
            not proof_info["present"]
            or not proof_info["valid_url"]
            or proof_info["guild_id"] != GUILD_ID
            or proof_info["channel_id"] != expected_proofs_channel_id
        ):
            r16_status = "FAIL"
            if proof_info["present"] and proof_info["valid_url"] and proof_info["channel_id"]:
                actual_label = PROOFS_CHANNEL_LABELS.get(proof_info["channel_id"])
                actual_desc = (
                    f"{actual_label} ({proof_info['channel_id']})"
                    if actual_label
                    else proof_info["channel_id"]
                )
                r16_reason = (
                    f"Proof link posted in {actual_desc}, expected {expected_proofs_label} "
                    f"({expected_proofs_channel_id})."
                )
            else:
                r16_reason = (
                    f"Completed ticket missing valid {expected_proofs_label} "
                    f"({expected_proofs_channel_id}) Discord message link."
                )
            r17_status = "NOT_APPLICABLE"
            r17_reason = (
                f"Closeout wait window not applicable when {expected_proofs_label} link is missing."
            )
        else:
            r16_status = "PASS"
            r16_reason = f"Valid {expected_proofs_label} ({expected_proofs_channel_id}) link posted."
            if host_replied_after_proofs is True:
                r17_status = "PASS"
                r17_reason = (
                    f"Host replied after {expected_proofs_label} link; immediate close allowed."
                )
            elif gw_proofs_posted_at and closed_at:
                wait_hours = (
                    parse_timestamp(str(closed_at), default_tz=default_tz)
                    - parse_timestamp(str(gw_proofs_posted_at), default_tz=default_tz)
                ).total_seconds() / 3600.0
                if wait_hours >= 10.0:
                    r17_status = "PASS"
                    r17_reason = (
                        f"Closed {wait_hours:.2f}h (>= 10h) after {expected_proofs_label} "
                        "with no host reply."
                    )
                else:
                    r17_status = "FAIL"
                    r17_reason = (
                        f"Closed {wait_hours:.2f}h (< 10h) after {expected_proofs_label} "
                        "with no host reply (MINOR)."
                    )
            else:
                r17_status = "UNCLEAR"
                r17_reason = "Missing closeout timestamps or host-reply flag to verify >= 10h wait window."
    else:
        r16_status, r16_reason = "UNCLEAR", f"Closeout {expected_proofs_label} status not provided."
        r17_status, r17_reason = "UNCLEAR", "Closeout wait window not provided."

    # R18: Staff Response Timeliness (mid-ticket delays >= 24h)
    r18_status, r18_reason, staff_response_summary = _evaluate_staff_timeliness(
        payload.get("staff_response_gaps"),
        cancelled_without_launch=bool(payload.get("ticket_cancelled_without_launch", False)),
        default_tz=default_tz,
    )

    return {
        "frost_dragon_shark_value": frost_dragon_shark,
        "per_winner_summary": per_winner_summary,
        "resolved_per_winner_payouts": resolved_per_winner_payouts,
        "missing_cache_items": missing_cache_items,
        "min_winner_shark_value": min_winner_shark,
        "total_shark_value": total_shark,
        "min_winner_frost_value": min_winner_frost,
        "total_frost_value": total_frost,
        "elvebredd_min_winner_frost_value": elve_min_frost,
        "elvebredd_total_frost_value": elve_total_frost,
        "min_winner_robux": min_winner_robux,
        "total_robux": total_robux,
        "total_item_count": total_item_count,
        "computed_category": computed_category,
        "computed_ticket_age_hours": _round_num(ticket_age_hours, 2) if ticket_age_hours is not None else None,
        "needs_value_updates_check": needs_value_updates_check,
        "posted_link_info": link_info,
        "expected_proofs_channel_id": expected_proofs_channel_id,
        "expected_proofs_channel_label": expected_proofs_label,
        "staff_response_summary": staff_response_summary,
        "role_checks": role_info,
        "checks": {
            "R3": {"status": r3_status, "reason": r3_reason},
            "R4": {"status": r4_status, "reason": r4_reason},
            "R5": {"status": r5_status, "reason": r5_reason},
            "R6_computable": {
                "hold_required": len(hold_triggers) > 0,
                "triggers": hold_triggers,
                "roles_visible": role_info["roles_visible"],
            },
            "R9": {"status": r9_status, "reason": r9_reason},
            "R14": {"status": r14_status, "reason": r14_reason},
            "R15": {"status": r15_status, "reason": r15_reason},
            "R16": {"status": r16_status, "reason": r16_reason},
            "R17": {"status": r17_status, "reason": r17_reason},
            "R18": {"status": r18_status, "reason": r18_reason},
        },
    }


def compute_verdict_rollup(rule_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically compute overall verdict and counts from rule_results."""
    critical_fails = 0
    minor_fails = 0
    critical_unclear = 0
    minor_unclear = 0
    not_visible_rules: list[str] = []

    for rr in rule_results:
        sev = rr["severity"]
        st = rr["status"]
        if st == "FAIL":
            if sev == "CRITICAL":
                critical_fails += 1
            else:
                minor_fails += 1
        elif st == "UNCLEAR":
            if sev == "CRITICAL":
                critical_unclear += 1
            else:
                minor_unclear += 1
        elif st == "NOT_VISIBLE_IN_TRANSCRIPT":
            not_visible_rules.append(rr["rule_id"])

    if critical_fails > 0:
        overall = "FAIL"
    elif critical_unclear > 0:
        overall = "UNCLEAR"
    elif minor_fails > 0:
        overall = "MINOR_FAIL"
    else:
        overall = "PASS"

    return {
        "overall": overall,
        "critical_fails": critical_fails,
        "minor_fails": minor_fails,
        "critical_unclear": critical_unclear,
        "minor_unclear": minor_unclear,
        "not_visible_rules": not_visible_rules,
    }


def _require_keys(obj: Any, required: list[str], context: str) -> None:
    if not isinstance(obj, dict):
        raise ValidationError(f"{context} must be an object.")
    missing = [k for k in required if k not in obj]
    if missing:
        raise ValidationError(f"{context} missing required key(s): {missing}")
    extra = [k for k in obj.keys() if k not in required]
    if extra:
        raise ValidationError(f"{context} has unexpected key(s): {extra}")


def validate_audit_record(record: dict[str, Any], autofill_verdict: bool = False) -> dict[str, Any]:
    """Validate an audit JSON record against the schema contract & verdict rollup."""
    _require_keys(
        record,
        [
            "schema_version",
            "ticket",
            "form_details",
            "image_checks",
            "valuation",
            "rule_results",
            "verdict",
            "audit_meta",
        ],
        "root",
    )
    if record["schema_version"] != SCHEMA_VERSION:
        raise ValidationError(f"schema_version must be '{SCHEMA_VERSION}'.")

    ticket = record["ticket"]
    _require_keys(
        ticket,
        [
            "channel_id",
            "bucket_id",
            "slug",
            "url",
            "opened_at",
            "closed_at",
            "donor",
            "staff",
            "requested_type",
            "posted_link",
            "posted_channel_id",
            "posted_channel_category",
        ],
        "ticket",
    )
    if not isinstance(ticket["channel_id"], str) or not ticket["channel_id"].strip():
        raise ValidationError("ticket.channel_id must be a non-empty string.")
    if ticket["requested_type"] not in VALID_REQUESTED_TYPES:
        raise ValidationError(f"Invalid ticket.requested_type: {ticket['requested_type']}")
    if ticket["posted_channel_category"] not in VALID_POSTED_CATEGORIES:
        raise ValidationError(
            f"Invalid ticket.posted_channel_category: {ticket['posted_channel_category']}"
        )

    donor = ticket["donor"]
    if not isinstance(donor, dict):
        raise ValidationError("ticket.donor must be an object.")
    req_donor = ["username", "display_hint", "level_evidence", "level_quote"]
    allowed_donor = set(req_donor) | {"roles"}
    missing_donor = [k for k in req_donor if k not in donor]
    if missing_donor:
        raise ValidationError(f"ticket.donor missing required key(s): {missing_donor}")
    extra_donor = [k for k in donor.keys() if k not in allowed_donor]
    if extra_donor:
        raise ValidationError(f"ticket.donor has unexpected key(s): {extra_donor}")
    if donor["level_evidence"] not in VALID_LEVEL_EVIDENCE:
        raise ValidationError(f"Invalid donor.level_evidence: {donor['level_evidence']}")
    if "roles" in donor and donor["roles"] is not None:
        if not isinstance(donor["roles"], list) or not all(isinstance(r, str) for r in donor["roles"]):
            raise ValidationError("ticket.donor.roles must be a list of strings or null.")

    if not isinstance(ticket["staff"], list):
        raise ValidationError("ticket.staff must be a list.")
    for idx, st_entry in enumerate(ticket["staff"]):
        _require_keys(st_entry, ["username"], f"ticket.staff[{idx}]")

    fd = record["form_details"]
    _require_keys(
        fd,
        [
            "item_category",
            "duration_minutes",
            "claim_time_minutes",
            "winner_count",
            "bypasser_count",
            "total_item_count",
            "is_drawing",
            "requirements_summary",
        ],
        "form_details",
    )
    if fd["item_category"] not in VALID_ITEM_CATEGORIES:
        raise ValidationError(f"Invalid form_details.item_category: {fd['item_category']}")
    if not isinstance(fd["is_drawing"], bool):
        raise ValidationError("form_details.is_drawing must be boolean.")

    if not isinstance(record["image_checks"], list):
        raise ValidationError("image_checks must be a list.")
    for idx, img in enumerate(record["image_checks"]):
        _require_keys(
            img,
            ["message_ref", "status", "proof_type", "observed_items", "notes"],
            f"image_checks[{idx}]",
        )
        if img["status"] not in VALID_IMAGE_STATUSES:
            raise ValidationError(f"Invalid image_checks[{idx}].status: {img['status']}")
        if img["proof_type"] not in VALID_PROOF_TYPES:
            raise ValidationError(f"Invalid image_checks[{idx}].proof_type: {img['proof_type']}")
        for j, obs in enumerate(img["observed_items"]):
            _require_keys(obs, ["name", "variant", "potions", "quantity"], f"image_checks[{idx}].observed_items[{j}]")
            if obs["variant"] not in VALID_VARIANTS:
                raise ValidationError(f"Invalid observed variant: {obs['variant']}")
            if obs["potions"] not in VALID_POTIONS:
                raise ValidationError(f"Invalid observed potions: {obs['potions']}")

    val = record["valuation"]
    _require_keys(
        val,
        [
            "frost_dragon_shark_value",
            "per_winner_payouts",
            "min_winner_shark_value",
            "total_shark_value",
            "min_winner_frost_value",
            "total_frost_value",
            "computed_category",
            "value_updates_check",
        ],
        "valuation",
    )
    if val["computed_category"] not in VALID_COMPUTED_CATEGORIES:
        raise ValidationError(f"Invalid valuation.computed_category: {val['computed_category']}")
    _require_keys(val["value_updates_check"], ["checked", "historical_notes"], "valuation.value_updates_check")
    if not isinstance(val["per_winner_payouts"], list):
        raise ValidationError("valuation.per_winner_payouts must be a list.")
    for idx, p in enumerate(val["per_winner_payouts"]):
        _require_keys(
            p,
            ["winner_index", "items", "total_shark_value", "total_frost_value", "total_robux"],
            f"valuation.per_winner_payouts[{idx}]",
        )
        for j, item in enumerate(p["items"]):
            _require_keys(
                item,
                [
                    "name",
                    "variant",
                    "potions",
                    "quantity",
                    "unit_shark_value",
                    "unit_robux",
                    "house_item_count",
                    "source",
                    "looked_up_at",
                ],
                f"valuation.per_winner_payouts[{idx}].items[{j}]",
            )
            if item["variant"] not in VALID_VARIANTS:
                raise ValidationError(f"Invalid item variant: {item['variant']}")
            if item["potions"] not in VALID_POTIONS:
                raise ValidationError(f"Invalid item potions: {item['potions']}")
            if item["source"] not in VALID_SOURCES:
                raise ValidationError(f"Invalid item source: {item['source']}")

    rule_results = record["rule_results"]
    if not isinstance(rule_results, list) or not rule_results:
        raise ValidationError("rule_results must be a non-empty list.")
    seen_rules: set[str] = set()
    for idx, rr in enumerate(rule_results):
        _require_keys(rr, ["rule_id", "severity", "status", "evidence", "reason"], f"rule_results[{idx}]")
        rid = rr["rule_id"]
        if rid not in RULE_SEVERITIES:
            raise ValidationError(f"Unknown rule_id: {rid}")
        if rid in seen_rules:
            raise ValidationError(f"Duplicate rule_id in rule_results: {rid}")
        seen_rules.add(rid)
        if rr["severity"] != RULE_SEVERITIES[rid]:
            raise ValidationError(
                f"Rule {rid} severity must be {RULE_SEVERITIES[rid]}, got {rr['severity']}."
            )
        if rr["status"] not in VALID_RULE_STATUSES:
            raise ValidationError(f"Invalid rule_results[{idx}].status: {rr['status']}")
        if not isinstance(rr["evidence"], list):
            raise ValidationError(f"rule_results[{idx}].evidence must be a list.")
        for j, ev in enumerate(rr["evidence"]):
            _require_keys(ev, ["message_ref", "author", "quote"], f"rule_results[{idx}].evidence[{j}]")

    verdict = record["verdict"]
    _require_keys(
        verdict,
        [
            "overall",
            "critical_fails",
            "minor_fails",
            "critical_unclear",
            "minor_unclear",
            "not_visible_rules",
            "summary",
        ],
        "verdict",
    )
    computed = compute_verdict_rollup(rule_results)
    if autofill_verdict:
        verdict.update(computed)
    else:
        for k, expected in computed.items():
            if verdict[k] != expected:
                raise ValidationError(
                    f"verdict.{k} mismatch: got {verdict[k]!r}, expected {expected!r}."
                )
    if verdict["overall"] not in VALID_OVERALL_VERDICTS:
        raise ValidationError(f"Invalid verdict.overall: {verdict['overall']}")

    _require_keys(record["audit_meta"], ["audited_at", "auditor_stage"], "audit_meta")
    return record


def _record_validated_audit(
    record: dict[str, Any],
    audits_dir: Path,
    index_file: Path,
) -> dict[str, Any]:
    """Persist an already-validated audit record and update data/audit-index.json."""
    channel_id = record["ticket"]["channel_id"]
    dest_path = audits_dir / f"{channel_id}.json"
    atomic_write_json(dest_path, record)

    index_data = load_json_or_default(
        index_file, {"schema_version": SCHEMA_VERSION, "tickets": {}}
    )
    index_data.setdefault("tickets", {})[channel_id] = {
        "url": record["ticket"]["url"],
        "verdict": record["verdict"]["overall"],
        "critical_fails": record["verdict"]["critical_fails"],
        "minor_fails": record["verdict"]["minor_fails"],
        "critical_unclear": record["verdict"]["critical_unclear"],
        "audited_at": record["audit_meta"]["audited_at"],
        "audit_file": str(dest_path).replace("\\", "/"),
    }
    atomic_write_json(index_file, index_data)
    return {
        "status": "RECORDED",
        "channel_id": channel_id,
        "verdict": record["verdict"]["overall"],
        "audit_file": str(dest_path),
        "index_file": str(index_file),
    }


def validate_and_record(
    audit_file: Path,
    audits_dir: Path,
    index_file: Path,
    autofill_verdict: bool = False,
) -> dict[str, Any]:
    """Validate an audit JSON file, store it under audits/<channel_id>.json, and update index."""
    with audit_file.open("r", encoding="utf-8") as fh:
        record = json.load(fh)

    validate_audit_record(record, autofill_verdict=autofill_verdict)
    return _record_validated_audit(record, audits_dir=audits_dir, index_file=index_file)


def _normalize_evidence_list(raw: Any) -> list[dict[str, str]]:
    if not raw:
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        out.append(
            {
                "message_ref": str(item["message_ref"]),
                "author": str(item["author"]),
                "quote": str(item.get("quote", "")),
            }
        )
    return out


def build_audit_record(
    compact_payload: dict[str, Any],
    cache_file: Path | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Assemble a full schema-compliant TicketAuditRecord from compact extracted ticket facts.

    Returns (record, math_result). Deterministic rules (R3-R6, R9, R14-R18) are auto-filled
    from evaluate_math() and can be explicitly overridden via `rule_overrides` when justified
    (e.g. historical Value Updates for R3 or custom hold-proof resolution for R6).
    """
    if not isinstance(compact_payload, dict):
        raise ValidationError("build-and-record payload must be a JSON object.")

    url = str(compact_payload.get("url") or "").strip()
    if not url:
        raise ValidationError("build-and-record payload missing non-empty 'url'.")
    parsed_url = parse_ticket_url(url)

    donor_in = compact_payload.get("donor")
    if not isinstance(donor_in, dict) or not str(donor_in.get("username") or "").strip():
        raise ValidationError("build-and-record payload requires donor.username.")
    donor_roles = donor_in.get("roles")
    role_info = parse_donor_roles(donor_roles)
    level_evidence = donor_in.get("level_evidence")
    if not level_evidence or level_evidence == "not_visible":
        if role_info["roles_visible"]:
            level_evidence = "<10" if role_info["is_below_level_10"] else ">=10"
        else:
            level_evidence = "not_visible"
    donor_obj: dict[str, Any] = {
        "username": str(donor_in["username"]),
        "display_hint": donor_in.get("display_hint"),
        "level_evidence": level_evidence,
        "level_quote": donor_in.get("level_quote"),
    }
    if donor_roles is not None:
        donor_obj["roles"] = list(donor_roles)

    raw_staff = compact_payload.get("staff") or []
    staff_list: list[dict[str, str]] = []
    for st in raw_staff:
        if isinstance(st, str):
            if st.strip():
                staff_list.append({"username": st.strip()})
        elif isinstance(st, dict) and str(st.get("username") or "").strip():
            staff_list.append({"username": str(st["username"]).strip()})

    fd_in = compact_payload.get("form_details") or {}
    payouts_in = compact_payload.get("per_winner_payouts") or []
    closeout = compact_payload.get("closeout") or {}
    posted_link = compact_payload.get("posted_link")
    requested_type = compact_payload.get("requested_type", "UNKNOWN")

    math_input: dict[str, Any] = {
        "item_category": fd_in.get("item_category", "ADOPT_ME"),
        "requested_type": requested_type,
        "duration_minutes": fd_in.get("duration_minutes"),
        "claim_time_minutes": fd_in.get("claim_time_minutes"),
        "winner_count": fd_in.get("winner_count"),
        "bypasser_count": fd_in.get("bypasser_count"),
        "total_item_count": fd_in.get("total_item_count"),
        "is_drawing": bool(fd_in.get("is_drawing", False)),
        "is_robux_gift_card_or_pass": bool(compact_payload.get("is_robux_gift_card_or_pass", False)),
        "frost_dragon_shark_value": compact_payload.get("frost_dragon_shark_value"),
        "donor_roles": donor_roles,
        "posted_link": posted_link,
        "per_winner_payouts": payouts_in,
        "opened_at": compact_payload.get("opened_at"),
        "closed_at": compact_payload.get("closed_at"),
        "ticket_age_hours": compact_payload.get("ticket_age_hours"),
        "timezone_offset_hours": compact_payload.get("timezone_offset_hours"),
        "is_completed_payout": closeout.get(
            "is_completed_payout", compact_payload.get("is_completed_payout")
        ),
        "gw_proofs_link": closeout.get("gw_proofs_link", compact_payload.get("gw_proofs_link")),
        "gw_proofs_posted_at": closeout.get(
            "gw_proofs_posted_at", compact_payload.get("gw_proofs_posted_at")
        ),
        "host_replied_after_proofs": closeout.get(
            "host_replied_after_proofs", compact_payload.get("host_replied_after_proofs")
        ),
        "staff_response_gaps": compact_payload.get("staff_response_gaps"),
        "ticket_cancelled_without_launch": compact_payload.get("ticket_cancelled_without_launch"),
    }
    math_res = evaluate_math(math_input, cache_file=cache_file, now=now)
    link_info = math_res["posted_link_info"]

    form_details = {
        "item_category": fd_in.get("item_category", "ADOPT_ME"),
        "duration_minutes": fd_in.get("duration_minutes"),
        "claim_time_minutes": fd_in.get("claim_time_minutes"),
        "winner_count": fd_in.get("winner_count") or (len(payouts_in) if payouts_in else None),
        "bypasser_count": fd_in.get("bypasser_count"),
        "total_item_count": (
            fd_in["total_item_count"]
            if fd_in.get("total_item_count") is not None
            else math_res["total_item_count"]
        ),
        "is_drawing": bool(fd_in.get("is_drawing", False)),
        "requirements_summary": fd_in.get("requirements_summary"),
    }

    val_updates_in = compact_payload.get("value_updates_check") or {}
    valuation = {
        "frost_dragon_shark_value": math_res["frost_dragon_shark_value"],
        "per_winner_payouts": math_res["resolved_per_winner_payouts"],
        "min_winner_shark_value": math_res["min_winner_shark_value"],
        "total_shark_value": math_res["total_shark_value"],
        "min_winner_frost_value": math_res["min_winner_frost_value"],
        "total_frost_value": math_res["total_frost_value"],
        "computed_category": math_res["computed_category"],
        "value_updates_check": {
            "checked": bool(val_updates_in.get("checked", False)),
            "historical_notes": val_updates_in.get("historical_notes"),
        },
    }

    qual_in = compact_payload.get("qualitative_rules") or {}
    rule_ev_in = compact_payload.get("rule_evidence") or {}
    overrides_in = compact_payload.get("rule_overrides") or {}
    hold_proof = compact_payload.get("hold_proof") or {}

    # Build deterministic R6 result
    r6_info = math_res["checks"]["R6_computable"]
    r6_evidence = _normalize_evidence_list(
        rule_ev_in.get("R6") or hold_proof.get("evidence")
    )
    if r6_info["hold_required"]:
        triggers_str = ", ".join(r6_info["triggers"])
        if hold_proof.get("provided") is True:
            r6_status = "PASS"
            note = f" ({hold_proof['notes']})" if hold_proof.get("notes") else ""
            r6_reason = f"Always Hold required [{triggers_str}]; valid hold proof verified{note}."
        elif hold_proof.get("expired") is True:
            r6_status = "UNCLEAR"
            r6_reason = (
                f"Always Hold required [{triggers_str}]; hold trade screenshot expired (EXPIRED_IMAGE) "
                "with no explicit chat receipt confirmation."
            )
        else:
            r6_status = "FAIL"
            r6_reason = f"Always Hold required [{triggers_str}], but no hold proof was recorded before launch."
    else:
        if r6_info["roles_visible"]:
            r6_status = "PASS"
            r6_reason = (
                "No Always Hold triggers apply (computable triggers false and ?gform2 Roles clear "
                "level >= 10, giveaway-ban, and VIP/Staff access)."
            )
        else:
            r6_status = "NOT_VISIBLE_IN_TRANSCRIPT"
            r6_reason = (
                "Computable Always Hold triggers (a)-(c) do not apply; ?gform2 Roles were not "
                "visible in the transcript to verify level/ban/VIP-Staff status."
            )

    deterministic_map: dict[str, dict[str, Any]] = {
        "R3": math_res["checks"]["R3"],
        "R4": math_res["checks"]["R4"],
        "R5": math_res["checks"]["R5"],
        "R6": {"status": r6_status, "reason": r6_reason},
        "R9": math_res["checks"]["R9"],
        "R14": math_res["checks"]["R14"],
        "R15": math_res["checks"]["R15"],
        "R16": math_res["checks"]["R16"],
        "R17": math_res["checks"]["R17"],
        "R18": math_res["checks"]["R18"],
    }

    rule_results: list[dict[str, Any]] = []
    for rid in RULE_ORDER:
        if rid in overrides_in:
            ov = overrides_in[rid]
            if not isinstance(ov, dict) or not ov.get("status") or not str(ov.get("reason") or "").strip():
                raise ValidationError(
                    f"rule_overrides['{rid}'] must be an object with non-empty 'status' and 'reason'."
                )
            ev = _normalize_evidence_list(ov.get("evidence", rule_ev_in.get(rid)))
            rule_results.append(
                {
                    "rule_id": rid,
                    "severity": RULE_SEVERITIES[rid],
                    "status": ov["status"],
                    "evidence": ev,
                    "reason": str(ov["reason"]).strip(),
                }
            )
        elif rid in QUALITATIVE_RULE_IDS:
            q = qual_in.get(rid)
            if not isinstance(q, dict) or not q.get("status") or not str(q.get("reason") or "").strip():
                raise ValidationError(
                    f"qualitative_rules['{rid}'] is required with non-empty 'status' and 'reason'."
                )
            rule_results.append(
                {
                    "rule_id": rid,
                    "severity": RULE_SEVERITIES[rid],
                    "status": q["status"],
                    "evidence": _normalize_evidence_list(q.get("evidence")),
                    "reason": str(q["reason"]).strip(),
                }
            )
        else:
            det = deterministic_map[rid]
            if rid == "R6":
                ev = r6_evidence
            elif rid in {"R16", "R17"} and not rule_ev_in.get(rid) and closeout.get("evidence"):
                ev = _normalize_evidence_list(closeout.get("evidence"))
            else:
                ev = _normalize_evidence_list(rule_ev_in.get(rid))
            rule_results.append(
                {
                    "rule_id": rid,
                    "severity": RULE_SEVERITIES[rid],
                    "status": det["status"],
                    "evidence": ev,
                    "reason": det["reason"],
                }
            )

    verdict = compute_verdict_rollup(rule_results)
    summary = str(compact_payload.get("summary") or "").strip()
    if not summary:
        flagged = [
            f"{r['rule_id']} ({r['status']})"
            for r in rule_results
            if r["status"] in {"FAIL", "UNCLEAR"}
        ]
        summary = (
            f"{verdict['overall']}: {math_res['computed_category']} "
            f"(flagged: {', '.join(flagged) if flagged else 'None'})."
        )
    verdict["summary"] = summary

    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ticket": {
            "channel_id": str(compact_payload.get("channel_id") or parsed_url["channel_id"]),
            "bucket_id": compact_payload.get("bucket_id", parsed_url["bucket_id"]),
            "slug": compact_payload.get("slug", parsed_url["slug"]),
            "url": url,
            "opened_at": compact_payload.get("opened_at"),
            "closed_at": compact_payload.get("closed_at"),
            "donor": donor_obj,
            "staff": staff_list,
            "requested_type": requested_type,
            "posted_link": posted_link,
            "posted_channel_id": link_info["channel_id"],
            "posted_channel_category": link_info["category"],
        },
        "form_details": form_details,
        "image_checks": compact_payload.get("image_checks") or [],
        "valuation": valuation,
        "rule_results": rule_results,
        "verdict": verdict,
        "audit_meta": {
            "audited_at": compact_payload.get("audited_at") or utc_now_iso(now),
            "auditor_stage": compact_payload.get("auditor_stage") or "stage1-local",
        },
    }
    validate_audit_record(record)
    return record, math_res


def build_and_record(
    compact_payload: dict[str, Any],
    cache_file: Path | None,
    audits_dir: Path,
    index_file: Path,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble, validate, persist audits/<channel_id>.json, and update index in one step."""
    record, math_res = build_audit_record(compact_payload, cache_file=cache_file, now=now)
    recorded = _record_validated_audit(record, audits_dir=audits_dir, index_file=index_file)
    return {
        **recorded,
        "computed_category": math_res["computed_category"],
        "needs_value_updates_check": math_res["needs_value_updates_check"],
        "missing_cache_items": math_res["missing_cache_items"],
    }


def _next_batch_path(reports_dir: Path, date_str: str) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(reports_dir.glob(f"{date_str}_batch-*.md"))
    max_num = 0
    for p in existing:
        m = _BATCH_NUM_RE.search(p.name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return reports_dir / f"{date_str}_batch-{max_num + 1:03d}.md"


def _append_detail_records(lines: list[str], records: list[dict[str, Any]]) -> None:
    """Append detailed audit breakdowns for FAIL, UNCLEAR, or MINOR_FAIL records."""
    for r in records:
        t = r["ticket"]
        v = r["verdict"]
        val = r["valuation"]
        staff_names = ", ".join(s["username"] for s in t["staff"]) or "Unknown"
        lines.extend(
            [
                f"### `{t['channel_id']}` ({t['slug'] or 'transcript'}) — {v['overall']}",
                f"- **Transcript:** {t['url']}",
                f"- **Donor:** `{t['donor']['username']}` | **Staff:** `{staff_names}`",
                f"- **Category:** Requested `{t['requested_type']}` | Computed `{val['computed_category']}` | Posted `{t['posted_channel_category']}`",
                f"- **Summary:** {v['summary']}",
            ]
        )
        if val["per_winner_payouts"]:
            lines.append("- **Per-Winner Valuation:**")
            for p in val["per_winner_payouts"]:
                item_desc = ", ".join(
                    f"{it['quantity']}x {it['name']} ({it['variant']} {it['potions']}) = {it['unit_shark_value']}"
                    for it in p["items"]
                )
                lines.append(
                    f"  - Winner {p['winner_index']}: {item_desc} -> `{p['total_shark_value']}` Shark / `{p['total_frost_value']}` Frost / `{p['total_robux']}` Robux"
                )
        if val["value_updates_check"]["checked"]:
            lines.append(
                f"- **Value Updates Check:** {val['value_updates_check']['historical_notes']}"
            )
        if r["image_checks"]:
            lines.append("- **Image Checks:**")
            for img in r["image_checks"]:
                lines.append(
                    f"  - `{img['message_ref']}` [{img['proof_type']}]: **{img['status']}** — {img['notes']}"
                )
        lines.append("- **Flagged Rules:**")
        for rr in r["rule_results"]:
            if rr["status"] not in {"FAIL", "UNCLEAR"}:
                continue
            lines.append(
                f"  - **{rr['rule_id']}** (`{rr['severity']}` — **{rr['status']}**): {rr['reason']}"
            )
            for ev in rr["evidence"]:
                lines.append(
                    f"    - Quote (`{ev['message_ref']}` by `{ev['author']}`): > {ev['quote']}"
                )
        lines.append("")


def render_report(
    records: list[dict[str, Any]],
    out_path: Path,
    generated_at: str | None = None,
) -> str:
    """Render a scannable Markdown batch audit report and write it to out_path."""
    ts = generated_at or utc_now_iso()
    counts = {"PASS": 0, "MINOR_FAIL": 0, "FAIL": 0, "UNCLEAR": 0}
    for r in records:
        counts[r["verdict"]["overall"]] = counts.get(r["verdict"]["overall"], 0) + 1

    lines: list[str] = [
        "# Giveaway Ticket Audit Report",
        "",
        f"- **Generated:** {ts}",
        f"- **Total Tickets Audited:** {len(records)}",
        f"- **Summary:** `PASS`: {counts['PASS']} | `MINOR_FAIL`: {counts['MINOR_FAIL']} | `FAIL`: {counts['FAIL']} | `UNCLEAR`: {counts['UNCLEAR']}",
        "",
        "## Batch Summary",
        "",
        "| Ticket | Staff | Requested -> Posted | Min Shark / Total Frost | Verdict | Flagged Rules |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    action_records: list[dict[str, Any]] = []
    minor_records: list[dict[str, Any]] = []
    passed_records: list[dict[str, Any]] = []

    for r in records:
        t = r["ticket"]
        v = r["verdict"]
        val = r["valuation"]
        staff_names = ", ".join(s["username"] for s in t["staff"]) or "Unknown"
        slug_label = t["slug"] or t["channel_id"]
        ticket_link = f"[{slug_label} (`{t['channel_id']}`)]({t['url']})"
        flow = f"{t['requested_type']} -> {t['posted_channel_category']}"
        min_s = val["min_winner_shark_value"]
        tot_f = val["total_frost_value"]
        val_col = f"{min_s if min_s is not None else 'N/A'} / {tot_f if tot_f is not None else 'N/A'}"

        flagged = [
            f"{rr['rule_id']} ({rr['status']})"
            for rr in r["rule_results"]
            if rr["status"] in {"FAIL", "UNCLEAR"}
        ]
        if v["overall"] == "MINOR_FAIL":
            verdict_badge = f"**MINOR_FAIL ({v['minor_fails']})**"
        else:
            verdict_badge = f"**{v['overall']}**"

        lines.append(
            f"| {ticket_link} | {staff_names} | {flow} | {val_col} | {verdict_badge} | {', '.join(flagged) or 'None'} |"
        )

        if v["overall"] in {"FAIL", "UNCLEAR"}:
            action_records.append(r)
        elif v["overall"] == "MINOR_FAIL":
            minor_records.append(r)
        else:
            passed_records.append(r)

    if action_records:
        lines.extend(["", "## Action Required (`FAIL` & `UNCLEAR`)", ""])
        _append_detail_records(lines, action_records)

    if minor_records:
        lines.extend(["", "## Minor Issues (`MINOR_FAIL`)", ""])
        _append_detail_records(lines, minor_records)

    if passed_records:
        lines.extend(["## Passed Tickets", ""])
        for r in passed_records:
            t = r["ticket"]
            v = r["verdict"]
            staff_names = ", ".join(s["username"] for s in t["staff"]) or "Unknown"
            notes = []
            if v["not_visible_rules"]:
                notes.append(f"Not visible in transcript: {', '.join(v['not_visible_rules'])}")
            if v["minor_unclear"] > 0:
                notes.append(f"Minor unclear: {v['minor_unclear']}")
            note_str = f" ({'; '.join(notes)})" if notes else ""
            lines.append(
                f"- **`{t['channel_id']}`** ({t['slug'] or 'transcript'}) | Staff: `{staff_names}` | {v['summary']}{note_str}"
            )

    content = "\n".join(lines).rstrip() + "\n"
    atomic_write_text(out_path, content)
    return content


def _load_json_input(input_arg: str) -> Any:
    """Read JSON from stdin ('-') or a file path."""
    if input_arg == "-":
        return json.load(sys.stdin)
    return json.loads(Path(input_arg).read_text(encoding="utf-8"))


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Giveaway Ticket Auditor helper CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse-queue", help="Parse and deduplicate Ticket Tool URLs")
    p_parse.add_argument("--urls", nargs="*", default=[], help="Ticket Tool URLs passed inline")
    p_parse.add_argument("--queue-file", default="queue.txt", help="Queue file path")
    p_parse.add_argument("--index", default="data/audit-index.json", help="Audit index JSON path")
    p_parse.add_argument("--force", action="store_true", help="Include already-audited IDs")

    p_get = sub.add_parser("cache-get", help="Lookup item Shark value in 24h cache")
    p_get.add_argument("--item", required=True)
    p_get.add_argument("--variant", default="Normal")
    p_get.add_argument("--potions", default="NP")
    p_get.add_argument("--cache", default="data/elvebredd-cache.json")

    p_get_b = sub.add_parser("cache-get-batch", help="Lookup multiple items from 24h cache in one read")
    p_get_b.add_argument("--input", required=True, help="JSON list path or '-' for stdin")
    p_get_b.add_argument("--cache", default="data/elvebredd-cache.json")

    p_set = sub.add_parser("cache-set", help="Store item Shark value in 24h cache")
    p_set.add_argument("--item", required=True)
    p_set.add_argument("--variant", default="Normal")
    p_set.add_argument("--potions", default="NP")
    p_set.add_argument("--value", required=True, type=float, help="Shark value")
    p_set.add_argument("--frost-value", type=float, default=None, help="Optional direct Frost value")
    p_set.add_argument("--notes", default=None)
    p_set.add_argument("--cache", default="data/elvebredd-cache.json")

    p_set_b = sub.add_parser("cache-set-batch", help="Store multiple item values in 24h cache in one write")
    p_set_b.add_argument("--input", required=True, help="JSON list path or '-' for stdin")
    p_set_b.add_argument("--cache", default="data/elvebredd-cache.json")

    p_eval = sub.add_parser("evaluate-math", help="Evaluate R3/R4/R5/R6/R9/R14/R15/R16/R17/R18 math")
    p_eval.add_argument("--input", required=True, help="Input JSON path or '-' for stdin")
    p_eval.add_argument("--cache", default="data/elvebredd-cache.json")

    p_val = sub.add_parser("validate-and-record", help="Validate audit JSON and update index")
    p_val.add_argument("--audit-file", required=True)
    p_val.add_argument("--audits-dir", default="audits")
    p_val.add_argument("--index", default="data/audit-index.json")
    p_val.add_argument("--autofill-verdict", action="store_true")

    p_build = sub.add_parser(
        "build-and-record",
        help="Assemble full audit JSON from compact facts, validate, and update index",
    )
    p_build.add_argument("--input", required=True, help="Compact audit JSON path or '-' for stdin")
    p_build.add_argument("--cache", default="data/elvebredd-cache.json")
    p_build.add_argument("--audits-dir", default="audits")
    p_build.add_argument("--index", default="data/audit-index.json")

    p_rep = sub.add_parser("render-report", help="Render Markdown batch report from audit JSONs")
    p_rep.add_argument("--ticket-ids", default="", help="Comma-separated channel IDs")
    p_rep.add_argument("--audit-files", nargs="*", default=[], help="Explicit audit JSON paths")
    p_rep.add_argument("--audits-dir", default="audits")
    p_rep.add_argument("--reports-dir", default="reports")
    p_rep.add_argument("--out", default="", help="Output Markdown path")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli()
    args = parser.parse_args(argv)

    if args.command == "parse-queue":
        q_path = Path(args.queue_file) if args.queue_file else None
        result = parse_queue(
            urls=args.urls,
            queue_file=q_path,
            index_file=Path(args.index),
            force=args.force,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "cache-get":
        result = cache_get(
            cache_file=Path(args.cache),
            item=args.item,
            variant=args.variant,
            potions=args.potions,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "cache-get-batch":
        raw_items = _load_json_input(args.input)
        items = raw_items["items"] if isinstance(raw_items, dict) and "items" in raw_items else raw_items
        result = cache_get_batch(cache_file=Path(args.cache), items=items)
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "cache-set":
        result = cache_set(
            cache_file=Path(args.cache),
            item=args.item,
            variant=args.variant,
            potions=args.potions,
            shark_value=args.value,
            frost_value=args.frost_value,
            notes=args.notes,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "cache-set-batch":
        raw_items = _load_json_input(args.input)
        items = raw_items["items"] if isinstance(raw_items, dict) and "items" in raw_items else raw_items
        result = cache_set_batch(cache_file=Path(args.cache), items=items)
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "evaluate-math":
        payload = _load_json_input(args.input)
        cache_path = Path(args.cache) if args.cache else None
        result = evaluate_math(payload, cache_file=cache_path)
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "validate-and-record":
        result = validate_and_record(
            audit_file=Path(args.audit_file),
            audits_dir=Path(args.audits_dir),
            index_file=Path(args.index),
            autofill_verdict=args.autofill_verdict,
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "build-and-record":
        payload = _load_json_input(args.input)
        cache_path = Path(args.cache) if args.cache else None
        result = build_and_record(
            compact_payload=payload,
            cache_file=cache_path,
            audits_dir=Path(args.audits_dir),
            index_file=Path(args.index),
        )
        print(json.dumps(result, indent=2))
        return 0

    if args.command == "render-report":
        files: list[Path] = [Path(p) for p in args.audit_files]
        if args.ticket_ids:
            for tid in [x.strip() for x in args.ticket_ids.split(",") if x.strip()]:
                files.append(Path(args.audits_dir) / f"{tid}.json")
        if not files:
            raise SystemExit("Provide --ticket-ids or --audit-files to render-report.")
        records = [json.loads(p.read_text(encoding="utf-8")) for p in files]
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        out_path = Path(args.out) if args.out else _next_batch_path(Path(args.reports_dir), date_str)
        render_report(records, out_path)
        print(json.dumps({"status": "RENDERED", "report_file": str(out_path), "tickets": len(records)}, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Pure logic for weekly Cairo staff feedback, Giveaway Boat parsing, ranking, and templates."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_FEEDBACK_CONFIG: dict[str, Any] = {
    "ticket_floor": 5.0,
    "low_volume_zero_score": "7",
    "normal_zero_score": "0",
    "critical_penalty": 2.0,
    "minor_penalty": 1.0,
}

DEFAULT_FEEDBACK_TEMPLATE = (
    "# {name}'s Stocker Review ({date_range}) 🍪\n"
    "* **Weekly Giveaway:** {weekly_giveaway}\n"
    "* **Weekly Messages:** {messages} ▸ {messages_score}/10\n"
    "* **Weekly Tickets:** {tickets} ▸ {tickets_score}/10\n"
    "* **Participation & Teamwork:** {participation_score}/10\n"
    "* **Ticket Handling:** {handling_score}/10\n"
    "* **Additional Comments:** {comments}\n"
    "* **Next feedback:** {next_feedback}\n"
    "{mention}"
)

KNOWN_PLACEHOLDERS: tuple[str, ...] = (
    "name",
    "mention",
    "date_range",
    "weekly_giveaway",
    "messages",
    "messages_score",
    "tickets",
    "tickets_score",
    "handling_score",
    "participation_score",
    "comments",
    "next_feedback",
)

_PLACEHOLDER_RE = re.compile(r"\{(" + "|".join(KNOWN_PLACEHOLDERS) + r")\}")
_GB_TITLE_RE = re.compile(r"^\s*(.+?)[’']s\s+Messages\s*$", re.IGNORECASE)
_GB_TODAY_RE = re.compile(r"\bToday\s*:\s*\*{0,2}([\d,]+)\*{0,2}", re.IGNORECASE)
_GB_WEEK_RE = re.compile(r"\bThis\s+Week\s*:\s*\*{0,2}([\d,]+)\*{0,2}", re.IGNORECASE)
_GB_MONTH_RE = re.compile(r"\bThis\s+Month\s*:\s*\*{0,2}([\d,]+)\*{0,2}", re.IGNORECASE)
_GB_TOTAL_RE = re.compile(r"\bTotal\s*:\s*\*{0,2}([\d,]+)\*{0,2}", re.IGNORECASE)

_HEADER_NAME_RE = re.compile(r"^(#+\s*)?([^\s][^\n]*?)[’']s\b", re.IGNORECASE)
_DATE_RANGE_RE = re.compile(r"\((\d{1,2}/\d{1,2}\s*[-–—]\s*\d{1,2}/\d{1,2})\)")
_DISCORD_MENTION_RE = re.compile(r"<@!?\d+>")
_PLAIN_MENTION_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_.-]+")
_NEXT_FB_TS_RE = re.compile(r"<t:\d+:[a-zA-Z]>")

# Order matters: more specific formats first.
_NAIVE_DATETIME_FORMATS: tuple[str, ...] = (
    "%b %d, %Y %I:%M:%S %p",
    "%b %d, %Y %I:%M %p",
    "%b %d, %Y %H:%M:%S",
    "%b %d, %Y %H:%M",
    "%B %d, %Y %I:%M:%S %p",
    "%B %d, %Y %I:%M %p",
    "%B %d, %Y %H:%M:%S",
    "%B %d, %Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%d/%m/%Y %I:%M:%S %p",
    "%d/%m/%Y %I:%M %p",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d %b %Y %H:%M:%S",
    "%d %b %Y %H:%M",
    "%d %B %Y %H:%M:%S",
    "%d %B %Y %H:%M",
)


@dataclass(frozen=True)
class CairoWeekWindow:
    """Half-open UTC range representing one Cairo Saturday->Saturday weekly cycle."""

    week_key: str  # YYYY-MM-DD of ending Saturday
    start_sat_date: date
    end_sat_date: date
    period_label: str  # DD/MM - DD/MM
    start_utc_iso: str
    end_utc_iso: str
    next_feedback_unix: int
    tz_name: str = "Africa/Cairo"


@dataclass(frozen=True)
class GiveawayBoatSnapshot:
    """Parsed message counts from a Giveaway Boat `/messages` embed."""

    staff_display: str
    staff_key: str
    today_count: int | None
    week_count: int
    month_count: int | None
    total_count: int | None


@dataclass
class StaffWeeklyStats:
    """Aggregated ticket & mistake statistics for one staff member in a week."""

    staff_id: int | None
    key: str
    display_name: str
    discord_user_id: int | None = None
    role_title: str = "Stocker"
    active: bool = True
    ticket_count: int = 0
    critical_fails: int = 0
    minor_fails: int = 0
    ticket_ids: list[str] = field(default_factory=list)
    mistakes: list[dict[str, Any]] = field(default_factory=list)
    tickets_score: float | str = "N/A"
    handling_score: float | str = "N/A"
    mistake_bullets: list[str] = field(default_factory=list)
    is_ad_hoc: bool = False


@dataclass
class WeeklyLeaderboard:
    """Full weekly ticket leaderboard and relative scoring metadata."""

    entries: list[StaffWeeklyStats]
    active_staff_count: int
    total_tickets: int
    max_tickets: int
    is_low_volume: bool

    def find_entry(
        self,
        *,
        staff_id: int | None = None,
        staff_key: str | None = None,
        aliases: list[str] | None = None,
    ) -> StaffWeeklyStats | None:
        if staff_id is not None:
            for entry in self.entries:
                if entry.staff_id == staff_id:
                    return entry
        keys_to_check: set[str] = set()
        if staff_key:
            keys_to_check.add(normalize_staff_key(staff_key))
        for alias in aliases or []:
            norm = normalize_staff_key(alias)
            if norm:
                keys_to_check.add(norm)
        compact_keys = {_compact_staff_key(k) for k in keys_to_check if _compact_staff_key(k)}
        for entry in self.entries:
            ek = normalize_staff_key(entry.key)
            ed = normalize_staff_key(entry.display_name)
            if ek in keys_to_check or ed in keys_to_check:
                return entry
            if compact_keys and (
                _compact_staff_key(entry.key) in compact_keys
                or _compact_staff_key(entry.display_name) in compact_keys
            ):
                return entry
        return None


# --- Normalization & Formatting Helpers ---


def normalize_staff_key(name: str | None) -> str:
    """Normalize a staff name/alias for case-insensitive matching."""
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def _compact_staff_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _parse_comma_int(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.replace(",", "").strip()
    return int(cleaned) if cleaned.isdigit() else None


def round_to_half(value: float) -> float:
    """Round a numeric score to the nearest 0.5."""
    return round(float(value) * 2.0) / 2.0


def parse_score_value(raw: str | float | int | None) -> float | str | None:
    """Parse a user-provided score string into a float (0..10) or 'N/A'."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return round_to_half(max(0.0, min(10.0, float(raw))))
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    if cleaned.lower() in {"n/a", "na", "none", "-"}:
        return "N/A"
    cleaned = re.sub(r"\s*/\s*10\s*$", "", cleaned)
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return round_to_half(max(0.0, min(10.0, val)))


def format_score(value: float | str | None) -> str:
    """Format a score cleanly ('10', '8.5', 'N/A', or '?')."""
    if value is None:
        return "?"
    if isinstance(value, str):
        return value.strip() or "?"
    num = float(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:g}"


def format_score_with_denom(value: float | str | None) -> str:
    """Format score with '/10' suffix unless it is N/A or unknown."""
    formatted = format_score(value)
    if formatted in {"N/A", "?"}:
        return formatted
    return f"{formatted}/10"


def normalize_feedback_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge persisted feedback config with defaults safely."""
    merged = dict(DEFAULT_FEEDBACK_CONFIG)
    if isinstance(raw, dict):
        for key in ("ticket_floor", "critical_penalty", "minor_penalty"):
            if key in raw and raw[key] is not None:
                try:
                    merged[key] = max(0.0, min(10.0, float(raw[key])))
                except (TypeError, ValueError):
                    pass
        for key in ("low_volume_zero_score", "normal_zero_score"):
            if key in raw and raw[key] is not None:
                parsed = parse_score_value(raw[key])
                if parsed is not None:
                    merged[key] = format_score(parsed)
    return merged


# --- Timezone & Weekly Window Helpers ---


def _resolve_tzinfo(
    *,
    tz_id: str | None = None,
    tz_offset_hours: float | None = None,
) -> Any:
    if tz_id:
        try:
            return ZoneInfo(tz_id)
        except Exception:
            pass
    if tz_offset_hours is not None:
        return timezone(timedelta(hours=float(tz_offset_hours)))
    return timezone.utc


def parse_transcript_timestamp_to_utc(
    raw_ts: str | None,
    *,
    tz_id: str | None = None,
    tz_offset_hours: float | None = None,
) -> str | None:
    """Parse Ticket Tool `closed_at` text or ISO-8601 into UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`)."""
    if not raw_ts or not str(raw_ts).strip():
        return None
    cleaned = re.sub(r"\s+", " ", str(raw_ts).strip())
    # Strip trailing parentheticals or common UTC suffix variations
    cleaned_iso = cleaned.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_resolve_tzinfo(tz_id=tz_id, tz_offset_hours=tz_offset_hours))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass

    # Remove ordinal suffixes (e.g., "13th") and normalize commas / "at"
    normalized = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", cleaned, flags=re.IGNORECASE)
    normalized = re.sub(r"\s+at\s+", " ", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\s*\([^)]*\)\s*$", "", normalized).strip()
    if normalized.upper().endswith(" UTC"):
        normalized = normalized[:-4].strip()
        tzinfo: Any = timezone.utc
    else:
        tzinfo = _resolve_tzinfo(tz_id=tz_id, tz_offset_hours=tz_offset_hours)

    for fmt in _NAIVE_DATETIME_FORMATS:
        try:
            dt = datetime.strptime(normalized, fmt).replace(tzinfo=tzinfo)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    # Date-only fallback
    for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            d = datetime.strptime(normalized, fmt).date()
            dt = datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=tzinfo)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    return None


def compute_cairo_week_window(
    now_utc: datetime | None = None,
    *,
    week_offset: int = 0,
    tz_name: str = "Africa/Cairo",
) -> CairoWeekWindow:
    """Compute the Sunday->Saturday weekly window covering `[Sun 00:00, next Sun 00:00)`.

    The active week rolls over at Sunday 02:00 AM local time so Saturday night and
    Sunday 00:00–01:59 AM still target the ending Saturday's week (e.g. `20/12 - 26/12`),
    then automatically roll to `27/12 - 02/01` at Sunday 02:00 AM.
    """
    tz = ZoneInfo(tz_name)
    ref = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local_now = ref.astimezone(tz)

    # Shift back 2 hours so Sunday 00:00-01:59 stays in the ending Saturday's week.
    effective_date = (local_now - timedelta(hours=2)).date()
    # Python weekday: Mon=0 .. Sat=5 .. Sun=6 -> days_since_sunday: Sun=0 .. Sat=6
    days_since_sunday = (effective_date.weekday() + 1) % 7
    start_sun = effective_date - timedelta(days=days_since_sunday) + timedelta(days=7 * int(week_offset))
    end_sat = start_sun + timedelta(days=6)

    window_start_local = datetime(start_sun.year, start_sun.month, start_sun.day, 0, 0, 0, tzinfo=tz)
    window_end_local = window_start_local + timedelta(days=7)
    next_fb_local = window_end_local + timedelta(days=7)

    return CairoWeekWindow(
        week_key=end_sat.strftime("%Y-%m-%d"),
        start_sat_date=start_sun,
        end_sat_date=end_sat,
        period_label=f"{start_sun:%d/%m} - {end_sat:%d/%m}",
        start_utc_iso=window_start_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        end_utc_iso=window_end_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        next_feedback_unix=int(next_fb_local.timestamp()),
        tz_name=tz_name,
    )


# --- Giveaway Boat Embed Parser ---


def parse_giveaway_boat_embed(message: Any) -> GiveawayBoatSnapshot | None:
    """Extract staff message counts from a Giveaway Boat `/messages` Discord embed."""
    embeds = getattr(message, "embeds", None) or []
    for embed in embeds:
        title_candidates: list[str] = []
        title = getattr(embed, "title", None)
        if title:
            title_candidates.append(str(title))
        author = getattr(embed, "author", None)
        if author is not None:
            author_name = getattr(author, "name", None)
            if author_name:
                title_candidates.append(str(author_name))

        staff_display: str | None = None
        for candidate in title_candidates:
            m = _GB_TITLE_RE.match(candidate)
            if m:
                staff_display = m.group(1).strip()
                break

        text_parts: list[str] = []
        desc = getattr(embed, "description", None)
        if desc:
            text_parts.append(str(desc))
        for field_obj in getattr(embed, "fields", None) or []:
            fname = getattr(field_obj, "name", None)
            fval = getattr(field_obj, "value", None)
            if fname:
                text_parts.append(str(fname))
            if fval:
                text_parts.append(str(fval))
        combined = "\n".join(text_parts)

        # Fallback: author line inside description if title lacked "'s Messages"
        if not staff_display:
            for line in combined.splitlines():
                m = _GB_TITLE_RE.match(line.strip())
                if m:
                    staff_display = m.group(1).strip()
                    break

        if not staff_display:
            continue

        week_match = _GB_WEEK_RE.search(combined)
        if not week_match:
            continue
        week_count = _parse_comma_int(week_match.group(1))
        if week_count is None:
            continue

        today_match = _GB_TODAY_RE.search(combined)
        month_match = _GB_MONTH_RE.search(combined)
        total_match = _GB_TOTAL_RE.search(combined)

        return GiveawayBoatSnapshot(
            staff_display=staff_display,
            staff_key=normalize_staff_key(staff_display),
            today_count=_parse_comma_int(today_match.group(1)) if today_match else None,
            week_count=week_count,
            month_count=_parse_comma_int(month_match.group(1)) if month_match else None,
            total_count=_parse_comma_int(total_match.group(1)) if total_match else None,
        )
    return None


# --- Roster Matching ---


def parse_aliases_csv(raw: str | None) -> list[str]:
    """Split a comma-separated aliases string into unique non-empty names."""
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        cleaned = part.strip()
        key = normalize_staff_key(cleaned)
        if cleaned and key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def roster_entry_keys(entry: dict[str, Any]) -> list[str]:
    """Return all normalized lookup keys for a roster member."""
    keys: list[str] = []
    seen: set[str] = set()
    candidates = [str(entry.get("display_name") or "")]
    raw_aliases = entry.get("aliases")
    if isinstance(raw_aliases, str):
        try:
            parsed = json.loads(raw_aliases)
            if isinstance(parsed, list):
                candidates.extend(str(a) for a in parsed)
        except Exception:
            candidates.extend(parse_aliases_csv(raw_aliases))
    elif isinstance(raw_aliases, list):
        candidates.extend(str(a) for a in raw_aliases)
    if entry.get("aliases_json"):
        try:
            parsed = json.loads(str(entry["aliases_json"]))
            if isinstance(parsed, list):
                candidates.extend(str(a) for a in parsed)
        except Exception:
            pass
    uid = entry.get("discord_user_id")
    if uid:
        candidates.append(str(uid))

    for cand in candidates:
        norm = normalize_staff_key(cand)
        if norm and norm not in seen:
            seen.add(norm)
            keys.append(norm)
    return keys


def match_staff_to_roster(
    raw_username: str | None,
    roster: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Match a transcript or Giveaway Boat username to a roster entry."""
    norm = normalize_staff_key(raw_username)
    if not norm:
        return None
    compact = _compact_staff_key(raw_username)

    for entry in roster:
        if norm in roster_entry_keys(entry):
            return entry

    if compact:
        for entry in roster:
            if any(_compact_staff_key(k) == compact for k in roster_entry_keys(entry)):
                return entry
    return None


# --- Mistake Extraction & Weekly Leaderboard ---


def _shorten_reason(reason: str, max_len: int = 160) -> str:
    cleaned = re.sub(r"\s+", " ", (reason or "").strip())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def extract_ticket_mistakes(
    audit_row: dict[str, Any],
    *,
    project_root: Path | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Load failed rules and posted giveaway link for one audit row."""
    posted_link = (audit_row.get("posted_link") or "").strip() or None
    ticket_url = (audit_row.get("url") or "").strip() or None
    slug = (audit_row.get("slug") or audit_row.get("channel_id") or "").strip()
    raw_json_path = audit_row.get("json_path")
    mistakes: list[dict[str, Any]] = []

    if raw_json_path:
        path = Path(str(raw_json_path))
        if not path.is_absolute() and project_root is not None:
            path = (project_root / path).resolve()
        if path.exists():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                ticket = record.get("ticket") or {}
                if not posted_link:
                    posted_link = (ticket.get("posted_link") or "").strip() or None
                if not ticket_url:
                    ticket_url = (ticket.get("url") or "").strip() or None
                if not slug:
                    slug = (ticket.get("slug") or ticket.get("channel_id") or "").strip()
                for rule in record.get("rule_results") or []:
                    if str(rule.get("status") or "").upper() == "FAIL":
                        mistakes.append(
                            {
                                "rule_id": str(rule.get("rule_id") or "?"),
                                "severity": str(rule.get("severity") or "MINOR").upper(),
                                "reason": _shorten_reason(str(rule.get("reason") or "Rule violation.")),
                                "posted_link": posted_link,
                                "ticket_url": ticket_url,
                                "slug": slug,
                            }
                        )
            except Exception:
                pass

    return mistakes, posted_link


def format_mistake_bullets(mistakes: list[dict[str, Any]]) -> list[str]:
    """Format concise mistake bullets with inline `[Giveaway](url)` links."""
    bullets: list[str] = []
    for m in mistakes:
        rule_id = m.get("rule_id") or "?"
        severity = m.get("severity") or "MINOR"
        reason = _shorten_reason(str(m.get("reason") or "Rule violation."))
        posted_link = (m.get("posted_link") or "").strip()
        ticket_url = (m.get("ticket_url") or "").strip()
        if posted_link:
            link_part = f"[Giveaway]({posted_link})"
        elif ticket_url:
            link_part = f"[Ticket]({ticket_url})"
        else:
            link_part = "(link unavailable)"
        bullets.append(f"- [{rule_id} ({severity})] {reason} — {link_part}")
    return bullets


def build_weekly_leaderboard(
    *,
    audits: list[dict[str, Any]],
    roster: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    project_root: Path | None = None,
) -> WeeklyLeaderboard:
    """Build the weekly staff leaderboard with primary-staff-only attribution and relative scoring."""
    cfg = normalize_feedback_config(config)
    ticket_floor = float(cfg["ticket_floor"])
    critical_penalty = float(cfg["critical_penalty"])
    minor_penalty = float(cfg["minor_penalty"])
    low_vol_zero = parse_score_value(cfg["low_volume_zero_score"])
    if low_vol_zero is None:
        low_vol_zero = 7.0
    normal_zero = parse_score_value(cfg["normal_zero_score"])
    if normal_zero is None:
        normal_zero = 0.0

    by_roster_id: dict[int, StaffWeeklyStats] = {}
    by_key: dict[str, StaffWeeklyStats] = {}
    entries: list[StaffWeeklyStats] = []

    for r in roster:
        rid = int(r["id"])
        is_active = bool(r.get("active", 1))
        if not is_active:
            continue
        display_name = str(r.get("display_name") or "").strip()
        stats = StaffWeeklyStats(
            staff_id=rid,
            key=normalize_staff_key(display_name),
            display_name=display_name,
            discord_user_id=int(r["discord_user_id"]) if r.get("discord_user_id") else None,
            role_title=str(r.get("role_title") or "Stocker"),
            active=True,
        )
        by_roster_id[rid] = stats
        by_key[stats.key] = stats
        entries.append(stats)

    # Credit tickets and mistakes ONLY to primary staff (staff_json[0]).
    for audit in audits:
        raw_staff = audit.get("staff_json") or "[]"
        try:
            staff_list = json.loads(raw_staff) if isinstance(raw_staff, str) else list(raw_staff)
        except Exception:
            staff_list = []
        if not staff_list:
            continue
        first_item = staff_list[0]
        primary_name = (
            str(first_item.get("username") or "").strip()
            if isinstance(first_item, dict)
            else str(first_item).strip()
        )
        if not primary_name:
            continue

        matched = match_staff_to_roster(primary_name, roster)
        if matched is not None:
            rid = int(matched["id"])
            if rid in by_roster_id:
                stats = by_roster_id[rid]
            else:
                # Inactive/LOA staff member who still handled a ticket this week
                display_name = str(matched.get("display_name") or primary_name)
                stats = StaffWeeklyStats(
                    staff_id=rid,
                    key=normalize_staff_key(display_name),
                    display_name=display_name,
                    discord_user_id=int(matched["discord_user_id"]) if matched.get("discord_user_id") else None,
                    role_title=str(matched.get("role_title") or "Stocker"),
                    active=False,
                )
                by_roster_id[rid] = stats
                by_key[stats.key] = stats
                entries.append(stats)
        else:
            norm = normalize_staff_key(primary_name)
            if norm not in by_key:
                stats = StaffWeeklyStats(
                    staff_id=None,
                    key=norm,
                    display_name=primary_name,
                    is_ad_hoc=True,
                )
                by_key[norm] = stats
                entries.append(stats)
            stats = by_key[norm]

        crit_cnt = int(audit.get("critical_fails") or 0)
        minor_cnt = int(audit.get("minor_fails") or 0)
        stats.ticket_count += 1
        stats.critical_fails += crit_cnt
        stats.minor_fails += minor_cnt
        stats.ticket_ids.append(str(audit.get("channel_id") or ""))

        mistakes, _posted_link = extract_ticket_mistakes(audit, project_root=project_root)
        stats.mistakes.extend(mistakes)

    active_roster_count = sum(1 for r in roster if r.get("active", 1))
    effective_active_count = max(1, active_roster_count if active_roster_count > 0 else len(entries))
    total_tickets = sum(e.ticket_count for e in entries)
    max_tickets = max((e.ticket_count for e in entries), default=0)
    is_low_volume = total_tickets <= effective_active_count

    for e in entries:
        if max_tickets == 0:
            e.tickets_score = "N/A"
        elif e.ticket_count == max_tickets:
            e.tickets_score = 10.0
        elif e.ticket_count > 0:
            scaled = ticket_floor + (10.0 - ticket_floor) * (e.ticket_count / max_tickets)
            e.tickets_score = min(10.0, round_to_half(scaled))
        else:
            e.tickets_score = low_vol_zero if is_low_volume else normal_zero

        if e.ticket_count == 0:
            e.handling_score = "N/A"
        else:
            raw_h = 10.0 - (e.critical_fails * critical_penalty) - (e.minor_fails * minor_penalty)
            e.handling_score = max(0.0, min(10.0, round_to_half(raw_h)))

        e.mistake_bullets = format_mistake_bullets(e.mistakes)

    entries.sort(
        key=lambda x: (-x.ticket_count, -x.active, x.display_name.lower())
    )

    return WeeklyLeaderboard(
        entries=entries,
        active_staff_count=effective_active_count,
        total_tickets=total_tickets,
        max_tickets=max_tickets,
        is_low_volume=is_low_volume,
    )


# --- Paste-to-Template Converter & Renderer ---


def _replace_score_token(after_colon: str, placeholder: str) -> tuple[str, bool]:
    """Replace a `X/10` or `N/A` score token while preserving surrounding formatting."""
    if re.search(r"\d+(?:\.\d+)?\s*/\s*10", after_colon):
        return re.sub(r"\d+(?:\.\d+)?\s*/\s*10", f"{{{placeholder}}}/10", after_colon, count=1), True
    if re.search(r"\bN/A\b", after_colon, flags=re.IGNORECASE):
        return re.sub(r"\bN/A\b", f"{{{placeholder}}}/10", after_colon, count=1, flags=re.IGNORECASE), True
    return after_colon, False


def _replace_count_and_score(after_colon: str, count_ph: str, score_ph: str) -> tuple[str, bool]:
    """Replace `<count> <sep> <score>/10` preserving text, Unicode, or custom emoji separators."""
    pat = re.compile(
        r"((?:~\s*)?[\d,]+(?:\s*\+?)?|\?)\s*(<a?:[A-Za-z0-9_]+:\d+>|:[A-Za-z0-9_]+:|[▸►➤➔\-–—|/]+)\s*(\d+(?:\.\d+)?\s*/\s*10|N/A|\{messages_score\}/10|\{tickets_score\}/10)",
        re.IGNORECASE,
    )
    m = pat.search(after_colon)
    if m:
        sep = m.group(2)
        replacement = f"{{{count_ph}}} {sep} {{{score_ph}}}/10"
        return after_colon[: m.start()] + replacement + after_colon[m.end() :], True
    replaced, ok = _replace_score_token(after_colon, score_ph)
    return replaced, ok


def _split_after_label_colon(line: str, label_re: str) -> tuple[str, str] | None:
    """Split `line` right after `<label>:` so colons inside custom emojis (`<:star:123>`) stay untouched."""
    m = re.search(rf"({label_re})\s*:", line, flags=re.IGNORECASE)
    if not m:
        return None
    return line[: m.end()], line[m.end() :]


def templatize_feedback_message(raw_text: str) -> tuple[str, list[str]]:
    """Convert a pasted Discord feedback message into a reusable placeholder template.

    Preserves all custom Discord emojis (`<:name:id>`, `<a:name:id>`), Unicode emojis,
    markdown formatting, arrows, separators, and line ordering.
    """
    lines = (raw_text or "").replace("\r\n", "\n").split("\n")
    out_lines: list[str] = []
    detected: list[str] = []

    def _mark(ph: str) -> None:
        if ph not in detected:
            detected.append(ph)

    in_comments = False
    comments_emitted = False

    for line in lines:
        stripped = line.strip()
        lower = stripped.lower()

        if in_comments:
            is_next_section = (
                not stripped
                or "next feedback" in lower
                or bool(_DISCORD_MENTION_RE.fullmatch(stripped))
                or bool(
                    re.search(
                        r"(?:weekly\s+(?:giveaway|messages|tickets)|tickets?\s+taken|ticket\s+handling|participation|next\s+feedback)\s*:",
                        lower,
                    )
                )
            )
            if not is_next_section:
                # Absorb continuation lines of a multi-line Additional Comments paragraph.
                continue
            in_comments = False

        # Header line with "<Name>'s ..." (only before we leave top 3 lines)
        if len(out_lines) < 3 and "name" not in detected:
            hm = _HEADER_NAME_RE.match(line)
            if hm and ("review" in lower or "feedback" in lower or "stocker" in lower):
                prefix = hm.group(1) or ""
                end_pos = hm.end()
                apos = line[end_pos - 2 : end_pos]
                line = f"{prefix}{{name}}{apos}{line[end_pos:]}"
                _mark("name")

        # Date range `(DD/MM - DD/MM)`
        if _DATE_RANGE_RE.search(line):
            line = _DATE_RANGE_RE.sub("({date_range})", line, count=1)
            _mark("date_range")

        # Weekly Giveaway line
        parts = _split_after_label_colon(line, r"weekly\s+giveaway")
        if parts is not None:
            head, tail = parts
            lead_bold = "**" if tail.startswith("**") else ""
            if lead_bold:
                tail = tail[2:]
            ws = re.match(r"^\s*", tail)
            pad = ws.group(0) if ws else " "
            out_lines.append(f"{head}{lead_bold}{pad}{{weekly_giveaway}}")
            _mark("weekly_giveaway")
            continue

        # Weekly Messages line
        parts = _split_after_label_colon(line, r"weekly\s+messages")
        if parts is not None:
            head, tail = parts
            new_tail, ok = _replace_count_and_score(tail, "messages", "messages_score")
            if ok:
                out_lines.append(f"{head}{new_tail}")
                _mark("messages")
                _mark("messages_score")
                continue

        # Weekly Tickets / Tickets Taken line
        parts = _split_after_label_colon(line, r"(?:weekly\s+tickets?|tickets?\s+taken)")
        if parts is not None:
            head, tail = parts
            new_tail, ok = _replace_count_and_score(tail, "tickets", "tickets_score")
            if ok:
                out_lines.append(f"{head}{new_tail}")
                _mark("tickets")
                _mark("tickets_score")
                continue

        # Ticket Handling line
        parts = _split_after_label_colon(line, r"ticket\s+handling")
        if parts is not None:
            head, tail = parts
            new_tail, ok = _replace_score_token(tail, "handling_score")
            if ok:
                out_lines.append(f"{head}{new_tail}")
                _mark("handling_score")
                continue

        # Participation & Teamwork line
        parts = _split_after_label_colon(line, r"participation(?:\s*(?:&|and)\s*teamwork)?")
        if parts is not None:
            head, tail = parts
            new_tail, ok = _replace_score_token(tail, "participation_score")
            if ok:
                out_lines.append(f"{head}{new_tail}")
                _mark("participation_score")
                continue

        # Additional Comments line (supports multi-line bodies)
        if not comments_emitted:
            parts = _split_after_label_colon(line, r"additional\s+comments?")
            if parts is not None:
                head, tail = parts
                lead_bold = "**" if tail.startswith("**") else ""
                if lead_bold:
                    tail = tail[2:]
                ws = re.match(r"^\s*", tail)
                pad = ws.group(0) if ws else " "
                out_lines.append(f"{head}{lead_bold}{pad}{{comments}}")
                _mark("comments")
                comments_emitted = True
                in_comments = True
                continue

        # Next feedback line (either "<t:...:R>" or "Next feedback: Saturday")
        if "next feedback" in lower:
            if _NEXT_FB_TS_RE.search(line):
                line = _NEXT_FB_TS_RE.sub("{next_feedback}", line, count=1)
                _mark("next_feedback")
            else:
                parts = _split_after_label_colon(line, r"next\s+feedback")
                if parts is not None:
                    head, tail = parts
                    lead_bold = "**" if tail.startswith("**") else ""
                    if lead_bold:
                        tail = tail[2:]
                    ws = re.match(r"^\s*", tail)
                    pad = ws.group(0) if ws else " "
                    line = f"{head}{lead_bold}{pad}{{next_feedback}}"
                    _mark("next_feedback")
                else:
                    m = re.search(r"(next\s+feedback)\s+.+$", line, flags=re.IGNORECASE)
                    if m:
                        line = f"{line[: m.end(1)]} {{next_feedback}}"
                        _mark("next_feedback")
            out_lines.append(line)
            continue

        # Discord user mention `<@123456>` (check after field lines so we don't clobber anything else)
        if _DISCORD_MENTION_RE.search(line) and "mention" not in detected:
            line = _DISCORD_MENTION_RE.sub("{mention}", line, count=1)
            _mark("mention")
            out_lines.append(line)
            continue

        # Plain "@username" mention line (e.g. standalone line)
        if "mention" not in detected and _PLAIN_MENTION_RE.fullmatch(stripped):
            line = _PLAIN_MENTION_RE.sub("{mention}", line, count=1)
            _mark("mention")
            out_lines.append(line)
            continue

        out_lines.append(line)

    return "\n".join(out_lines), detected


def render_feedback_template(template_text: str, values: dict[str, str]) -> str:
    """Safely render known `{placeholder}` tokens without failing on literal braces."""
    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(values.get(key, match.group(0)))

    rendered = _PLACEHOLDER_RE.sub(_sub, template_text or DEFAULT_FEEDBACK_TEMPLATE)
    rendered = re.sub(r"\bN/A\s*/\s*10\b", "N/A", rendered)
    rendered = re.sub(r"\?\s*/\s*10\b", "?", rendered)
    return rendered.strip()


def build_sample_values(period_label: str = "24/10 - 31/10", next_unix: int = 1793491200) -> dict[str, str]:
    """Sample placeholder values for live template preview."""
    return {
        "name": "Milly",
        "mention": "@Milly",
        "date_range": period_label,
        "weekly_giveaway": "✅",
        "messages": "1,250",
        "messages_score": "10",
        "tickets": "3",
        "tickets_score": "10",
        "handling_score": "9",
        "participation_score": "10",
        "comments": "- [R15 (MINOR)] Claim time wording note — [Giveaway](https://discord.com/channels/1/2/3)",
        "next_feedback": f"<t:{next_unix}:R>",
    }


def build_template_values(
    *,
    display_name: str,
    discord_user_id: int | None,
    period_label: str,
    weekly_giveaway: bool,
    weekly_giveaway_link: str | None,
    messages_count: int | None,
    messages_score: float | str | None,
    ticket_count: int,
    tickets_score: float | str | None,
    handling_score: float | str | None,
    participation_score: float | str | None,
    comments: str,
    next_feedback_unix: int,
) -> dict[str, str]:
    """Build placeholder value dictionary for rendering a staff feedback message."""
    gw_emoji = "✅" if weekly_giveaway else "❌"
    if weekly_giveaway and weekly_giveaway_link and weekly_giveaway_link.strip():
        gw_val = f"{gw_emoji} [here]({weekly_giveaway_link.strip()})"
    else:
        gw_val = gw_emoji

    msg_str = f"{messages_count:,}" if messages_count is not None else "?"
    mention_str = f"<@{discord_user_id}>" if discord_user_id else f"@{display_name}"
    comment_str = (comments or "").strip() or "Good job!"

    return {
        "name": display_name,
        "mention": mention_str,
        "date_range": period_label,
        "weekly_giveaway": gw_val,
        "messages": msg_str,
        "messages_score": format_score(messages_score),
        "tickets": str(int(ticket_count)),
        "tickets_score": format_score(tickets_score),
        "handling_score": format_score(handling_score),
        "participation_score": format_score(participation_score),
        "comments": comment_str,
        "next_feedback": f"<t:{int(next_feedback_unix)}:R>",
    }

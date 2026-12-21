"""SQLite WAL persistence layer with bidirectional Stage 1 JSON synchronization."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from bot.feedback_core import (
    match_staff_to_roster,
    normalize_staff_key,
    parse_aliases_csv,
    parse_transcript_timestamp_to_utc,
)
from bot.item_matcher import (
    CURATED_ITEM_ALIASES,
    evaluate_candidates,
    normalize_slug,
    resolve_curated_alias,
)
from scripts import audit_tools

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS audits (
    channel_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    slug TEXT,
    verdict TEXT NOT NULL,
    staff_json TEXT NOT NULL DEFAULT '[]',
    critical_fails INTEGER NOT NULL DEFAULT 0,
    minor_fails INTEGER NOT NULL DEFAULT 0,
    discord_message_id INTEGER,
    discord_thread_id INTEGER,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    model_used TEXT,
    json_path TEXT,
    audited_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    url TEXT NOT NULL,
    html_path TEXT,
    source_trigger TEXT NOT NULL,
    requested_by INTEGER NOT NULL DEFAULT 0,
    force INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_queue_status_id
    ON audit_queue (status, id);

CREATE TABLE IF NOT EXISTS elvebredd_cache (
    item_key TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    compact_name TEXT,
    variant TEXT NOT NULL,
    potions TEXT NOT NULL,
    shark_value REAL NOT NULL,
    updated_at TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS elvebredd_value_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL,
    old_value REAL,
    new_value REAL,
    effective_date TEXT NOT NULL,
    raw_note TEXT,
    scraped_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_value_updates_item_date
    ON elvebredd_value_updates (item_key, effective_date DESC);

CREATE TABLE IF NOT EXISTS api_usage (
    date_utc TEXT PRIMARY KEY,
    requests_count INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bot_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_requests (
    item_key TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    variant TEXT NOT NULL,
    potions TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    claimed_by TEXT,
    claimed_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    search_hints_json TEXT,
    context_snippet TEXT,
    resolved_name TEXT,
    candidates_json TEXT,
    disambiguation_attempted INTEGER NOT NULL DEFAULT 0,
    source_channel_id TEXT,
    requested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_price_requests_status
    ON price_requests (status, requested_at);

CREATE TABLE IF NOT EXISTS item_aliases (
    raw_slug TEXT PRIMARY KEY,
    raw_name TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'learned',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff_roster (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_user_id INTEGER UNIQUE,
    display_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    role_title TEXT NOT NULL DEFAULT 'Stocker',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS staff_message_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_id INTEGER,
    staff_key TEXT NOT NULL,
    staff_display TEXT NOT NULL,
    week_key TEXT NOT NULL,
    today_count INTEGER,
    week_count INTEGER NOT NULL,
    month_count INTEGER,
    total_count INTEGER,
    source_message_id INTEGER,
    captured_by INTEGER NOT NULL DEFAULT 0,
    captured_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_msg_snapshots_week_staff
    ON staff_message_snapshots (week_key, staff_key, captured_at DESC);

CREATE TABLE IF NOT EXISTS reviewer_templates (
    user_id INTEGER PRIMARY KEY,
    template_text TEXT NOT NULL,
    sample_source TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_id INTEGER,
    staff_display TEXT NOT NULL,
    week_key TEXT NOT NULL,
    period_label TEXT NOT NULL,
    week_messages INTEGER,
    ticket_count INTEGER NOT NULL DEFAULT 0,
    critical_fails INTEGER NOT NULL DEFAULT 0,
    minor_fails INTEGER NOT NULL DEFAULT 0,
    rendered_text TEXT NOT NULL,
    created_by INTEGER NOT NULL DEFAULT 0,
    log_message_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_feedback_history_week
    ON feedback_history (week_key, created_at DESC);
"""

_PRICE_REQUEST_EXTRA_COLS: tuple[tuple[str, str], ...] = (
    ("search_hints_json", "TEXT"),
    ("context_snippet", "TEXT"),
    ("resolved_name", "TEXT"),
    ("candidates_json", "TEXT"),
    ("disambiguation_attempted", "INTEGER NOT NULL DEFAULT 0"),
    ("source_channel_id", "TEXT"),
)


def _utc_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _utc_date_str(now: datetime | None = None) -> str:
    return _utc_now(now).strftime("%Y-%m-%d")


def effective_cache_ttl_hours(
    item: str,
    variant: str,
    potions: str,
    shark_value: float | None,
    *,
    frost_shark_value: float | None = None,
    boundary_ttl_hours: int = 24,
    stable_ttl_hours: int = 72,
) -> int:
    """Return strict boundary TTL for Frost Dragon FR or threshold-adjacent items, else stable TTL."""
    norm_var = audit_tools.canonicalize_variant(variant)
    norm_pot = audit_tools.canonicalize_potions(potions)
    key = audit_tools.normalize_item_key(item, norm_var, norm_pot)
    if key == "frost_dragon|Normal|FR" or shark_value is None:
        return int(boundary_ttl_hours)

    val = float(shark_value)
    if 0.25 <= val <= 0.65 or 2.5 <= val <= 6.5:
        return int(boundary_ttl_hours)

    if frost_shark_value is not None and frost_shark_value > 0:
        for frost_threshold in (0.1, 0.3):
            target = frost_threshold * float(frost_shark_value)
            if (target * 0.8) <= val <= (target * 1.2):
                return int(boundary_ttl_hours)

    return int(stable_ttl_hours)


class AuditStore:
    """Concurrency-safe SQLite WAL store synchronized with Stage 1 JSON artifacts."""

    def __init__(
        self,
        db_path: Path,
        audit_index_path: Path,
        elvebredd_cache_path: Path,
        *,
        persistent_connection: bool = False,
        transcript_tz_id: str | None = None,
        transcript_tz_offset_hours: float | None = None,
    ) -> None:
        self.db_path = db_path
        self.audit_index_path = audit_index_path
        self.elvebredd_cache_path = elvebredd_cache_path
        self._persistent_connection = bool(persistent_connection)
        self._transcript_tz_id = transcript_tz_id
        self._transcript_tz_offset_hours = transcript_tz_offset_hours
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._catalog_names_cache: dict[tuple[str, str], list[dict[str, str]]] | None = None
        self._all_item_names_cache: list[str] | None = None
        self._catalog_meta_cache: dict[str, Any] | None = None

    def _open_configured_connection(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.db_path,
            timeout=15.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def close(self) -> None:
        """Close the persistent SQLite connection if enabled."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._persistent_connection:
            with self._lock:
                if self._conn is None:
                    self._conn = self._open_configured_connection()
                conn = self._conn
                with conn:
                    yield conn
            return

        conn = self._open_configured_connection()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create schema if missing, apply additive column migrations, and import Stage 1 JSON data."""
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(price_requests)").fetchall()
            }
            for col_name, col_def in _PRICE_REQUEST_EXTRA_COLS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE price_requests ADD COLUMN {col_name} {col_def}")

            cache_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(elvebredd_cache)").fetchall()
            }
            if "compact_name" not in cache_cols:
                conn.execute("ALTER TABLE elvebredd_cache ADD COLUMN compact_name TEXT")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_elvebredd_cache_compact
                    ON elvebredd_cache (compact_name, variant, potions)
                """
            )
            missing_compact = conn.execute(
                "SELECT item_key, item FROM elvebredd_cache WHERE compact_name IS NULL OR compact_name = ''"
            ).fetchall()
            if missing_compact:
                conn.executemany(
                    "UPDATE elvebredd_cache SET compact_name = ? WHERE item_key = ?",
                    [
                        (re.sub(r"[^a-z0-9]", "", str(r["item"]).lower()), str(r["item_key"]))
                        for r in missing_compact
                    ],
                )
            self._catalog_names_cache = None
            self._all_item_names_cache = None
            self._catalog_meta_cache = None

            # Additive columns on `audits` for weekly Cairo feedback queries
            audit_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(audits)").fetchall()
            }
            if "ticket_closed_at" not in audit_cols:
                conn.execute("ALTER TABLE audits ADD COLUMN ticket_closed_at TEXT")
            if "posted_link" not in audit_cols:
                conn.execute("ALTER TABLE audits ADD COLUMN posted_link TEXT")
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audits_closed_at
                    ON audits (ticket_closed_at)
                """
            )
            missing_closed = conn.execute(
                """
                SELECT channel_id, json_path, posted_link
                FROM audits
                WHERE ticket_closed_at IS NULL AND json_path IS NOT NULL AND json_path != ''
                """
            ).fetchall()
            backfill_updates: list[tuple[str | None, str | None, str]] = []
            for mrow in missing_closed:
                jpath = Path(str(mrow["json_path"]))
                if not jpath.is_absolute():
                    jpath = (self.db_path.parent.parent / jpath).resolve()
                if not jpath.exists():
                    continue
                try:
                    rec = json.loads(jpath.read_text(encoding="utf-8"))
                    tkt = rec.get("ticket") or {}
                    closed_utc = parse_transcript_timestamp_to_utc(
                        tkt.get("closed_at"),
                        tz_id=self._transcript_tz_id,
                        tz_offset_hours=self._transcript_tz_offset_hours,
                    )
                    plink = (mrow["posted_link"] or tkt.get("posted_link") or "").strip() or None
                    if closed_utc or plink:
                        backfill_updates.append((closed_utc, plink, str(mrow["channel_id"])))
                except Exception:
                    continue
            if backfill_updates:
                conn.executemany(
                    """
                    UPDATE audits
                    SET ticket_closed_at = COALESCE(?, ticket_closed_at),
                        posted_link = COALESCE(?, posted_link)
                    WHERE channel_id = ?
                    """,
                    backfill_updates,
                )
        self.sync_from_stage1_files()

    def sync_from_stage1_files(self) -> dict[str, int]:
        """Hydrate SQLite with any existing Stage 1 audit-index and elvebredd-cache entries."""
        imported_audits = 0
        imported_cache = 0
        now_iso = audit_tools.utc_now_iso()

        index_data = audit_tools.load_json_or_default(
            self.audit_index_path, {"schema_version": audit_tools.SCHEMA_VERSION, "tickets": {}}
        )
        cache_data = audit_tools.load_json_or_default(
            self.elvebredd_cache_path,
            {"schema_version": audit_tools.SCHEMA_VERSION, "ttl_hours": 24, "entries": {}},
        )

        with self._lock, self._connect() as conn:
            for cid, entry in (index_data.get("tickets") or {}).items():
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO audits (
                        channel_id, url, slug, verdict, staff_json,
                        critical_fails, minor_fails, json_path, audited_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(cid),
                        str(entry.get("url") or ""),
                        entry.get("slug"),
                        str(entry.get("verdict") or "UNCLEAR"),
                        json.dumps(entry.get("staff") or []),
                        int(entry.get("critical_fails") or 0),
                        int(entry.get("minor_fails") or 0),
                        entry.get("audit_file"),
                        str(entry.get("audited_at") or now_iso),
                        now_iso,
                    ),
                )
                if cur.rowcount:
                    imported_audits += 1

            for item_key, entry in (cache_data.get("entries") or {}).items():
                shark_val = entry.get("shark_value")
                if shark_val is None:
                    continue
                updated_at = str(entry.get("updated_at") or now_iso)
                existing = conn.execute(
                    "SELECT updated_at FROM elvebredd_cache WHERE item_key = ?",
                    (item_key,),
                ).fetchone()
                if existing and str(existing["updated_at"]) >= updated_at:
                    continue
                item_str = str(entry.get("item") or "")
                compact_str = re.sub(r"[^a-z0-9]", "", item_str.lower())
                conn.execute(
                    """
                    INSERT INTO elvebredd_cache (
                        item_key, item, compact_name, variant, potions, shark_value, updated_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        item = excluded.item,
                        compact_name = excluded.compact_name,
                        variant = excluded.variant,
                        potions = excluded.potions,
                        shark_value = excluded.shark_value,
                        updated_at = excluded.updated_at,
                        notes = excluded.notes
                    """,
                    (
                        item_key,
                        item_str,
                        compact_str,
                        str(entry.get("variant") or "Normal"),
                        str(entry.get("potions") or "NP"),
                        float(shark_val),
                        updated_at,
                        entry.get("notes"),
                    ),
                )
                imported_cache += 1

        if imported_cache > 0:
            with self._lock:
                self._catalog_names_cache = None
                self._all_item_names_cache = None
        return {"imported_audits": imported_audits, "imported_cache": imported_cache}

    # --- Audits ---

    def is_audited(self, channel_id: str) -> dict[str, Any] | None:
        """Return existing audit summary if already audited in SQLite or Stage 1 index."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audits WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            if row:
                return dict(row)

        index_data = audit_tools.load_json_or_default(
            self.audit_index_path, {"schema_version": audit_tools.SCHEMA_VERSION, "tickets": {}}
        )
        entry = (index_data.get("tickets") or {}).get(channel_id)
        if entry:
            return {
                "channel_id": channel_id,
                "url": entry.get("url"),
                "slug": entry.get("slug"),
                "verdict": entry.get("verdict"),
                "audited_at": entry.get("audited_at"),
                "json_path": entry.get("audit_file"),
            }
        return None

    def get_audit(self, channel_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM audits WHERE channel_id = ?",
                (channel_id,),
            ).fetchone()
            return dict(row) if row else None

    def record_audit_result(
        self,
        *,
        record: dict[str, Any],
        json_path: Path,
        tokens_in: int = 0,
        tokens_out: int = 0,
        latency_ms: int = 0,
        model_used: str | None = None,
        discord_message_id: int | None = None,
        discord_thread_id: int | None = None,
    ) -> None:
        """Upsert a completed audit record into SQLite."""
        ticket = record["ticket"]
        verdict = record["verdict"]
        now_iso = audit_tools.utc_now_iso()
        staff_names = [s["username"] for s in (ticket.get("staff") or []) if isinstance(s, dict)]
        ticket_closed_at = parse_transcript_timestamp_to_utc(
            ticket.get("closed_at"),
            tz_id=self._transcript_tz_id,
            tz_offset_hours=self._transcript_tz_offset_hours,
        )
        posted_link = (str(ticket.get("posted_link") or "").strip()) or None

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audits (
                    channel_id, url, slug, verdict, staff_json,
                    critical_fails, minor_fails, discord_message_id, discord_thread_id,
                    tokens_in, tokens_out, latency_ms, model_used, json_path,
                    ticket_closed_at, posted_link, audited_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    url = excluded.url,
                    slug = excluded.slug,
                    verdict = excluded.verdict,
                    staff_json = excluded.staff_json,
                    critical_fails = excluded.critical_fails,
                    minor_fails = excluded.minor_fails,
                    discord_message_id = COALESCE(excluded.discord_message_id, audits.discord_message_id),
                    discord_thread_id = COALESCE(excluded.discord_thread_id, audits.discord_thread_id),
                    tokens_in = excluded.tokens_in,
                    tokens_out = excluded.tokens_out,
                    latency_ms = excluded.latency_ms,
                    model_used = excluded.model_used,
                    json_path = excluded.json_path,
                    ticket_closed_at = COALESCE(excluded.ticket_closed_at, audits.ticket_closed_at),
                    posted_link = COALESCE(excluded.posted_link, audits.posted_link),
                    audited_at = excluded.audited_at
                """,
                (
                    str(ticket["channel_id"]),
                    str(ticket["url"]),
                    ticket.get("slug"),
                    str(verdict["overall"]),
                    json.dumps(staff_names),
                    int(verdict.get("critical_fails", 0)),
                    int(verdict.get("minor_fails", 0)),
                    discord_message_id,
                    discord_thread_id,
                    int(tokens_in),
                    int(tokens_out),
                    int(latency_ms),
                    model_used,
                    str(json_path),
                    ticket_closed_at,
                    posted_link,
                    str(record.get("audit_meta", {}).get("audited_at") or now_iso),
                    now_iso,
                ),
            )

    def update_audit_discord_refs(
        self,
        channel_id: str,
        *,
        discord_message_id: int | None = None,
        discord_thread_id: int | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE audits
                SET discord_message_id = COALESCE(?, discord_message_id),
                    discord_thread_id = COALESCE(?, discord_thread_id)
                WHERE channel_id = ?
                """,
                (discord_message_id, discord_thread_id, channel_id),
            )

    # --- Persistent Queue ---

    def enqueue_job(
        self,
        *,
        channel_id: str,
        url: str,
        source_trigger: str,
        requested_by: int = 0,
        html_path: str | None = None,
        force: bool = False,
    ) -> int:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_queue (
                    channel_id, url, html_path, source_trigger,
                    requested_by, force, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    channel_id,
                    url,
                    html_path,
                    source_trigger,
                    int(requested_by),
                    1 if force else 0,
                    now_iso,
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def claim_next_pending_job(self) -> dict[str, Any] | None:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM audit_queue
                WHERE status = 'pending'
                ORDER BY id ASC
                LIMIT 1
                """
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE audit_queue SET status = 'running', updated_at = ? WHERE id = ?",
                (now_iso, row["id"]),
            )
            result = dict(row)
            result["status"] = "running"
            return result

    def mark_job_done(self, job_id: int) -> None:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE audit_queue SET status = 'done', error = NULL, updated_at = ? WHERE id = ?",
                (now_iso, job_id),
            )

    def mark_job_failed(self, job_id: int, error: str) -> None:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE audit_queue SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (error[:1000], now_iso, job_id),
            )

    def mark_job_auth_blocked(self, job_id: int, error: str) -> None:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE audit_queue SET status = 'auth_blocked', error = ?, updated_at = ? WHERE id = ?",
                (error[:1000], now_iso, job_id),
            )

    def requeue_auth_blocked_jobs(self) -> int:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE audit_queue
                SET status = 'pending', error = NULL, updated_at = ?
                WHERE status = 'auth_blocked'
                """,
                (now_iso,),
            )
            return int(cur.rowcount)

    def mark_job_price_pending(
        self,
        job_id: int,
        missing_item_keys: list[str],
        reason: str = "",
    ) -> None:
        now_iso = audit_tools.utc_now_iso()
        payload = json.dumps(
            {
                "missing_keys": list(dict.fromkeys(str(k) for k in missing_item_keys if k)),
                "reason": reason[:400],
            },
            separators=(",", ":"),
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE audit_queue SET status = 'price_pending', error = ?, updated_at = ? WHERE id = ?",
                (payload[:1000], now_iso, job_id),
            )

    def get_price_pending_jobs(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_queue WHERE status = 'price_pending' ORDER BY id ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                missing_keys: list[str] = []
                raw_err = d.get("error") or ""
                try:
                    parsed = json.loads(raw_err)
                    if isinstance(parsed, dict) and isinstance(parsed.get("missing_keys"), list):
                        missing_keys = [str(k) for k in parsed["missing_keys"] if k]
                except Exception:
                    pass
                d["missing_keys"] = missing_keys
                out.append(d)
            return out

    def requeue_ready_price_pending_jobs(
        self,
        *,
        ttl_hours: int = 24,
        stable_ttl_hours: int | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Re-queue any `price_pending` jobs whose required items are now freshly cached."""
        ref_now = _utc_now(now)
        now_iso = audit_tools.utc_now_iso(ref_now)
        pending_jobs = self.get_price_pending_jobs()
        requeued: list[dict[str, Any]] = []

        frost_shark_value: float | None = None
        if stable_ttl_hours is not None:
            frost_lookup = self.get_cached_item(
                "Frost Dragon", "Normal", "FR", ttl_hours=ttl_hours, now=ref_now
            )
            if frost_lookup["entry"] is not None:
                frost_shark_value = float(frost_lookup["entry"]["shark_value"])

        for job in pending_jobs:
            missing_keys: list[str] = job.get("missing_keys") or []
            all_ready = True
            for key in missing_keys:
                hit = False
                with self._lock, self._connect() as conn:
                    row = conn.execute(
                        "SELECT item, variant, potions, shark_value, updated_at, notes FROM elvebredd_cache WHERE item_key = ?",
                        (key,),
                    ).fetchone()
                if row is not None:
                    updated_dt = self._effective_entry_updated_dt(
                        str(row["updated_at"]), row["notes"]
                    )
                    eff_ttl = (
                        effective_cache_ttl_hours(
                            str(row["item"]),
                            str(row["variant"]),
                            str(row["potions"]),
                            float(row["shark_value"]),
                            frost_shark_value=frost_shark_value,
                            boundary_ttl_hours=ttl_hours,
                            stable_ttl_hours=stable_ttl_hours,
                        )
                        if stable_ttl_hours is not None
                        else ttl_hours
                    )
                    if (ref_now - updated_dt) <= timedelta(hours=eff_ttl):
                        hit = True
                if not hit:
                    parts = key.split("|")
                    if len(parts) == 3:
                        item_name, variant, potions = parts[0].replace("_", " "), parts[1], parts[2]
                    else:
                        item_name, variant, potions = key, "Normal", "NP"
                    lookup = self.get_cached_item(
                        item_name,
                        variant,
                        potions,
                        ttl_hours=ttl_hours,
                        stable_ttl_hours=stable_ttl_hours,
                        frost_shark_value=frost_shark_value,
                        now=ref_now,
                    )
                    hit = lookup["status"] == "HIT"
                if not hit:
                    all_ready = False
                    break
            if all_ready:
                with self._lock, self._connect() as conn:
                    cur = conn.execute(
                        """
                        UPDATE audit_queue
                        SET status = 'pending', error = NULL, updated_at = ?
                        WHERE id = ? AND status = 'price_pending'
                        """,
                        (now_iso, int(job["id"])),
                    )
                    if cur.rowcount > 0:
                        requeued.append(job)

        return requeued

    def requeue_expired_price_pending_dependencies(
        self,
        *,
        ttl_hours: int = 24,
        stable_ttl_hours: int | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Auto-requeue any missing/expired keys (e.g. Frost Dragon FR) needed by paused `price_pending` jobs."""
        ref_now = _utc_now(now)
        pending_jobs = self.get_price_pending_jobs()
        if not pending_jobs:
            return []

        frost_key = "frost_dragon|Normal|FR"
        frost_lookup = self.get_cached_item(
            "Frost Dragon", "Normal", "FR", ttl_hours=ttl_hours, now=ref_now
        )
        frost_shark_value = (
            float(frost_lookup["entry"]["shark_value"])
            if frost_lookup["status"] == "HIT" and frost_lookup["entry"] is not None
            else None
        )

        candidate_keys: list[str] = []
        seen_keys: set[str] = set()
        for job in pending_jobs:
            for k in job.get("missing_keys") or []:
                if k and k not in seen_keys:
                    seen_keys.add(k)
                    candidate_keys.append(k)
        if candidate_keys and frost_lookup["status"] == "EXPIRED" and frost_key not in seen_keys:
            seen_keys.add(frost_key)
            candidate_keys.append(frost_key)

        to_enqueue: list[dict[str, Any]] = []
        for key in candidate_keys:
            existing_pr = self.get_price_request(key)
            if existing_pr and str(existing_pr["status"]) in {"pending", "claimed", "failed"}:
                continue

            item_name = ""
            variant = "Normal"
            potions = "NP"
            if existing_pr:
                item_name = str(existing_pr["item"]).strip()
                variant = str(existing_pr["variant"]).strip()
                potions = str(existing_pr["potions"]).strip()
            else:
                with self._lock, self._connect() as conn:
                    crow = conn.execute(
                        "SELECT item, variant, potions FROM elvebredd_cache WHERE item_key = ?",
                        (key,),
                    ).fetchone()
                if crow:
                    item_name = str(crow["item"]).strip()
                    variant = str(crow["variant"]).strip()
                    potions = str(crow["potions"]).strip()
                else:
                    parts = key.split("|")
                    if len(parts) == 3:
                        item_name = parts[0].replace("_", " ").strip().title()
                        variant = parts[1]
                        potions = parts[2]
                    else:
                        continue

            if not item_name:
                continue

            lookup = self.get_cached_item(
                item_name,
                variant,
                potions,
                ttl_hours=ttl_hours,
                stable_ttl_hours=stable_ttl_hours,
                frost_shark_value=frost_shark_value,
                now=ref_now,
            )
            if lookup["status"] == "HIT":
                continue

            to_enqueue.append(
                {
                    "item": item_name,
                    "variant": variant,
                    "potions": potions,
                }
            )

        return self.enqueue_price_requests(to_enqueue, now=ref_now) if to_enqueue else []

    def recover_interrupted_jobs(self) -> int:
        now_iso = audit_tools.utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE audit_queue
                SET status = 'pending', updated_at = ?
                WHERE status = 'running'
                """,
                (now_iso,),
            )
            return int(cur.rowcount)

    def count_jobs_by_status(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM audit_queue GROUP BY status"
            ).fetchall()
            return {str(r["status"]): int(r["cnt"]) for r in rows}

    # --- Elvebredd Cache ---

    def _effective_entry_updated_dt(
        self,
        row_updated_at: str,
        row_notes: str | None,
    ) -> datetime:
        """Return freshness timestamp, honoring lightweight catalog version verifications."""
        updated_dt = audit_tools.parse_iso_dt(row_updated_at)
        if not row_notes:
            return updated_dt
        meta = self.get_catalog_meta()
        ver = meta.get("version")
        verified_at = meta.get("verified_at")
        if ver and verified_at and str(row_notes).startswith(f"Elvebredd catalog v{ver}"):
            try:
                verified_dt = audit_tools.parse_iso_dt(str(verified_at))
                if verified_dt > updated_dt:
                    return verified_dt
            except Exception:
                pass
        return updated_dt

    def get_cached_item(
        self,
        item: str,
        variant: str = "Normal",
        potions: str = "NP",
        *,
        ttl_hours: int = 24,
        stable_ttl_hours: int | None = None,
        frost_shark_value: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        norm_var = audit_tools.canonicalize_variant(variant)
        norm_pot = audit_tools.canonicalize_potions(potions)
        key = audit_tools.normalize_item_key(item, norm_var, norm_pot)
        ref_now = _utc_now(now)

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM elvebredd_cache WHERE item_key = ?",
                (key,),
            ).fetchone()
            if not row:
                # O(log N) indexed space/punctuation-insensitive lookup
                compact_target = re.sub(r"[^a-z0-9]", "", item.lower())
                if compact_target:
                    cand = conn.execute(
                        """
                        SELECT * FROM elvebredd_cache
                        WHERE compact_name = ? AND variant = ? AND potions = ?
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        (compact_target, norm_var, norm_pot),
                    ).fetchone()
                    if cand is not None:
                        row = cand
                        key = str(cand["item_key"])

        if not row:
            return {"status": "MISS", "key": key, "entry": None}

        updated_dt = self._effective_entry_updated_dt(str(row["updated_at"]), row["notes"])
        age = ref_now - updated_dt
        shark_val = float(row["shark_value"])
        eff_ttl = (
            effective_cache_ttl_hours(
                str(row["item"]),
                str(row["variant"]),
                str(row["potions"]),
                shark_val,
                frost_shark_value=frost_shark_value,
                boundary_ttl_hours=ttl_hours,
                stable_ttl_hours=stable_ttl_hours,
            )
            if stable_ttl_hours is not None
            else ttl_hours
        )
        entry = {
            "item": row["item"],
            "variant": row["variant"],
            "potions": row["potions"],
            "shark_value": shark_val,
            "updated_at": row["updated_at"],
            "notes": row["notes"],
        }
        if age > timedelta(hours=eff_ttl):
            return {
                "status": "EXPIRED",
                "key": key,
                "age_hours": round(age.total_seconds() / 3600.0, 2),
                "ttl_hours": eff_ttl,
                "entry": entry,
            }
        return {
            "status": "HIT",
            "key": key,
            "age_hours": round(age.total_seconds() / 3600.0, 2),
            "ttl_hours": eff_ttl,
            "entry": entry,
        }

    def upsert_cached_items(
        self,
        items: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> None:
        """Write Elvebredd items to SQLite and mirror to Stage 1 `elvebredd-cache.json`."""
        if not items:
            return
        now_dt = _utc_now(now)
        now_iso = audit_tools.utc_now_iso(now_dt)

        with self._lock:
            with self._connect() as conn:
                for raw in items:
                    item_name = str(raw["item"]).strip()
                    compact_name = re.sub(r"[^a-z0-9]", "", item_name.lower())
                    norm_var = audit_tools.canonicalize_variant(raw.get("variant", "Normal"))
                    norm_pot = audit_tools.canonicalize_potions(raw.get("potions", "NP"))
                    key = audit_tools.normalize_item_key(item_name, norm_var, norm_pot)
                    shark_val = float(raw["shark_value"])
                    notes = raw.get("notes")
                    conn.execute(
                        """
                        INSERT INTO elvebredd_cache (
                            item_key, item, compact_name, variant, potions, shark_value, updated_at, notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(item_key) DO UPDATE SET
                            item = excluded.item,
                            compact_name = excluded.compact_name,
                            variant = excluded.variant,
                            potions = excluded.potions,
                            shark_value = excluded.shark_value,
                            updated_at = excluded.updated_at,
                            notes = excluded.notes
                        """,
                        (key, item_name, compact_name, norm_var, norm_pot, shark_val, now_iso, notes),
                    )
                    conn.execute(
                        """
                        UPDATE price_requests
                        SET status = 'resolved', last_error = NULL, updated_at = ?
                        WHERE item_key = ? AND status != 'resolved'
                        """,
                        (now_iso, key),
                    )
            self._catalog_names_cache = None
            self._all_item_names_cache = None

            audit_tools.cache_set_batch(
                self.elvebredd_cache_path,
                items,
                now=now_dt,
            )

    def get_catalog_meta(self) -> dict[str, Any]:
        """Return cached metadata about the last bulk-synced Elvebredd catalog."""
        with self._lock:
            if self._catalog_meta_cache is not None:
                return dict(self._catalog_meta_cache)
            raw_count = self.get_meta("elvebredd_catalog_count")
            raw_entries = self.get_meta("elvebredd_catalog_entries")
            meta = {
                "version": self.get_meta("elvebredd_catalog_version"),
                "catalog_key": self.get_meta("elvebredd_catalog_key"),
                "count": int(raw_count) if raw_count and raw_count.isdigit() else None,
                "entries": int(raw_entries) if raw_entries and raw_entries.isdigit() else None,
                "synced_at": self.get_meta("elvebredd_catalog_synced_at"),
                "verified_at": self.get_meta("elvebredd_catalog_verified_at"),
            }
            self._catalog_meta_cache = meta
            return dict(meta)

    def touch_catalog_verified(
        self,
        version: str | int,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Mark the active synced catalog version as still live (1 tiny meta write, 0 table churn)."""
        ver_str = str(version).strip()
        if not ver_str:
            return False
        meta = self.get_catalog_meta()
        if not meta.get("version") or str(meta["version"]) != ver_str:
            return False
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        self.set_meta("elvebredd_catalog_verified_at", now_iso, now=now)
        with self._lock:
            if self._catalog_meta_cache is not None:
                self._catalog_meta_cache["verified_at"] = now_iso
        return True

    def lookup_cached_item_fuzzy(
        self,
        item: str,
        variant: str = "Normal",
        potions: str = "NP",
        *,
        search_hints: list[str] | None = None,
        ttl_hours: int = 24,
        stable_ttl_hours: int | None = None,
        frost_shark_value: float | None = None,
        min_catalog_items: int = 500,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resolve slight typos locally against a full synced catalog without waking Firefox."""
        norm_var = audit_tools.canonicalize_variant(variant)
        norm_pot = audit_tools.canonicalize_potions(potions)
        meta = self.get_catalog_meta()
        if (meta.get("count") or 0) < int(min_catalog_items):
            return {"status": "MISS", "entry": None}

        with self._lock:
            if self._catalog_names_cache is None:
                self._catalog_names_cache = {}
            candidates = self._catalog_names_cache.get((norm_var, norm_pot))
            if candidates is None:
                with self._connect() as conn:
                    rows = conn.execute(
                        "SELECT DISTINCT item FROM elvebredd_cache WHERE variant = ? AND potions = ?",
                        (norm_var, norm_pot),
                    ).fetchall()
                candidates = [{"alt": str(r["item"]), "data_type": ""} for r in rows if r["item"]]
                self._catalog_names_cache[(norm_var, norm_pot)] = candidates

        if len(candidates) < int(min_catalog_items):
            return {"status": "MISS", "entry": None}

        decision = evaluate_candidates(item, candidates, search_hints=search_hints)
        if decision.mode not in {"exact", "high_fuzzy"} or decision.winner is None:
            return {"status": "MISS", "entry": None}

        hit = self.get_cached_item(
            decision.winner.name,
            norm_var,
            norm_pot,
            ttl_hours=ttl_hours,
            stable_ttl_hours=stable_ttl_hours,
            frost_shark_value=frost_shark_value,
            now=now,
        )
        if hit["status"] != "HIT" or hit["entry"] is None:
            return {"status": "MISS", "entry": None}
        return {
            **hit,
            "matched_name": decision.winner.name,
            "match_mode": decision.mode,
            "match_score": decision.winner.score,
        }

    def bulk_upsert_catalog(
        self,
        items: list[dict[str, Any]],
        *,
        version: str | int | None = None,
        catalog_key: str | None = None,
        count: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically upsert an entire Elvebredd IndexedDB catalog into SQLite `elvebredd_cache`."""
        now_dt = _utc_now(now)
        now_iso = audit_tools.utc_now_iso(now_dt)
        ver_str = str(version).strip()[:40] if version is not None and str(version).strip() else None
        key_str = str(catalog_key).strip()[:80] if catalog_key and str(catalog_key).strip() else None
        note_text = f"Elvebredd catalog v{ver_str}" if ver_str else "Elvebredd catalog sync"

        slot_specs: tuple[tuple[str, str, tuple[str, ...]], ...] = (
            ("Normal", "NP", ("rvalue - nopotion", "r_np", "rvalue", "value")),
            ("Normal", "R", ("rvalue - ride", "r_r")),
            ("Normal", "F", ("rvalue - fly", "r_f")),
            ("Normal", "FR", ("rvalue - fly&ride", "r_fr")),
            ("N", "NP", ("nvalue - nopotion", "n_np")),
            ("N", "R", ("nvalue - ride", "n_r")),
            ("N", "F", ("nvalue - fly", "n_f")),
            ("N", "FR", ("nvalue - fly&ride", "n_fr")),
            ("M", "NP", ("mvalue - nopotion", "m_np")),
            ("M", "R", ("mvalue - ride", "m_r")),
            ("M", "F", ("mvalue - fly", "m_f")),
            ("M", "FR", ("mvalue - fly&ride", "m_fr")),
        )

        def _as_valid_number(raw_val: Any) -> float | None:
            if isinstance(raw_val, bool) or raw_val is None:
                return None
            if not isinstance(raw_val, (int, float, str)):
                return None
            if isinstance(raw_val, str) and not raw_val.strip():
                return None
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(val) or val < 0 or val > 1_000_000:
                return None
            return val

        rows_to_upsert: list[tuple[str, str, str, str, str, float, str, str]] = []
        seen_keys: dict[str, tuple[str, str, str, str, float]] = {}
        compact_index: dict[tuple[str, str, str], tuple[str, str, str, str, float]] = {}
        items_received = 0

        for raw in items:
            if not isinstance(raw, dict):
                continue
            item_name = str(raw.get("name") or raw.get("n") or "").strip()
            if not item_name:
                continue
            items_received += 1

            vals_map = raw.get("v") if isinstance(raw.get("v"), dict) else raw
            compact_name = re.sub(r"[^a-z0-9]", "", item_name.lower())

            for norm_var, norm_pot, field_names in slot_specs:
                chosen: float | None = None
                for fname in field_names:
                    val = _as_valid_number(vals_map.get(fname))
                    if val is None and vals_map is not raw:
                        val = _as_valid_number(raw.get(fname))
                    if val is not None:
                        chosen = val
                        break
                if chosen is None:
                    continue
                if not (norm_var == "Normal" and norm_pot == "NP") and chosen <= 0:
                    continue

                item_key = audit_tools.normalize_item_key(item_name, norm_var, norm_pot)
                seen_keys[item_key] = (item_name, compact_name, norm_var, norm_pot, chosen)
                if compact_name:
                    compact_index[(compact_name, norm_var, norm_pot)] = (
                        item_key,
                        item_name,
                        norm_var,
                        norm_pot,
                        chosen,
                    )

        for item_key, (item_name, compact_name, norm_var, norm_pot, chosen) in seen_keys.items():
            rows_to_upsert.append(
                (item_key, item_name, compact_name, norm_var, norm_pot, chosen, now_iso, note_text)
            )

        resolved_items: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            if rows_to_upsert:
                conn.executemany(
                    """
                    INSERT INTO elvebredd_cache (
                        item_key, item, compact_name, variant, potions, shark_value, updated_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        item = excluded.item,
                        compact_name = excluded.compact_name,
                        variant = excluded.variant,
                        potions = excluded.potions,
                        shark_value = excluded.shark_value,
                        updated_at = excluded.updated_at,
                        notes = excluded.notes
                    """,
                    rows_to_upsert,
                )

            # Auto-resolve any pending/claimed price_requests now covered by the catalog
            open_reqs = conn.execute(
                """
                SELECT item_key, item, variant, potions, resolved_name
                FROM price_requests
                WHERE status IN ('pending', 'claimed')
                """
            ).fetchall()
            alias_rows: list[tuple[str, str, str, str, str, float, str, str]] = []
            for req in open_reqs:
                rk = str(req["item_key"])
                rv = audit_tools.canonicalize_variant(str(req["variant"] or "Normal"))
                rp = audit_tools.canonicalize_potions(str(req["potions"] or "NP"))
                hit_tuple = seen_keys.get(rk)
                matched_name: str | None = None
                if hit_tuple is None:
                    for probe in (req["resolved_name"], req["item"]):
                        probe_str = str(probe or "").strip()
                        if not probe_str:
                            continue
                        pk = audit_tools.normalize_item_key(probe_str, rv, rp)
                        if pk in seen_keys:
                            hit_tuple = seen_keys[pk]
                            matched_name = hit_tuple[0]
                            break
                        comp = re.sub(r"[^a-z0-9]", "", probe_str.lower())
                        comp_hit = compact_index.get((comp, rv, rp))
                        if comp_hit is not None:
                            hit_tuple = (comp_hit[1], comp, comp_hit[2], comp_hit[3], comp_hit[4])
                            matched_name = comp_hit[1]
                            break
                if hit_tuple is not None:
                    h_name, _, h_var, h_pot, h_val = hit_tuple
                    if rk not in seen_keys:
                        req_item_str = str(req["item"])
                        alias_rows.append(
                            (
                                rk,
                                req_item_str,
                                re.sub(r"[^a-z0-9]", "", req_item_str.lower()),
                                rv,
                                rp,
                                h_val,
                                now_iso,
                                f"{note_text} (matched: {h_name})",
                            )
                        )
                    conn.execute(
                        """
                        UPDATE price_requests
                        SET status = 'resolved', last_error = NULL, updated_at = ?
                        WHERE item_key = ?
                        """,
                        (now_iso, rk),
                    )
                    resolved_items.append(
                        {
                            "item_key": rk,
                            "item": str(req["item"]),
                            "matched_name": matched_name or h_name,
                            "variant": h_var,
                            "potions": h_pot,
                            "shark_value": h_val,
                        }
                    )
            if alias_rows:
                conn.executemany(
                    """
                    INSERT INTO elvebredd_cache (
                        item_key, item, compact_name, variant, potions, shark_value, updated_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        item = excluded.item,
                        compact_name = excluded.compact_name,
                        variant = excluded.variant,
                        potions = excluded.potions,
                        shark_value = excluded.shark_value,
                        updated_at = excluded.updated_at,
                        notes = excluded.notes
                    """,
                    alias_rows,
                )

            total_items = int(count) if isinstance(count, int) and count >= 0 else items_received
            meta_pairs = [
                ("elvebredd_catalog_count", str(total_items)),
                ("elvebredd_catalog_entries", str(len(rows_to_upsert))),
                ("elvebredd_catalog_synced_at", now_iso),
                ("elvebredd_catalog_verified_at", now_iso),
            ]
            if ver_str:
                meta_pairs.append(("elvebredd_catalog_version", ver_str))
            if key_str:
                meta_pairs.append(("elvebredd_catalog_key", key_str))
            for mk, mv in meta_pairs:
                conn.execute(
                    """
                    INSERT INTO bot_meta (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (mk, mv, now_iso),
                )
            self._catalog_names_cache = None
            self._all_item_names_cache = None
            self._catalog_meta_cache = None

        return {
            "version": ver_str,
            "catalog_key": key_str,
            "items_received": items_received,
            "entries_upserted": len(rows_to_upsert),
            "resolved_requests": len(resolved_items),
            "resolved_items": resolved_items,
            "synced_at": now_iso,
        }

    def list_all_cached_item_names(self) -> list[str]:
        """Return all distinct cached item names (in-memory cached, invalidated on cache writes)."""
        with self._lock:
            if self._all_item_names_cache is not None:
                return list(self._all_item_names_cache)
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT item FROM elvebredd_cache WHERE item != '' ORDER BY item COLLATE NOCASE ASC"
                ).fetchall()
            names = [str(r["item"]).strip() for r in rows if r["item"] and str(r["item"]).strip()]
            self._all_item_names_cache = names
            return list(names)

    def search_cached_item_names(self, query: str, *, limit: int = 25) -> list[str]:
        """Fast in-memory prefix/alias/substring search for Discord `/value` autocomplete."""
        max_out = max(1, min(25, int(limit)))
        names = self.list_all_cached_item_names()
        if not names:
            return []

        lower_to_canon: dict[str, str] = {}
        for n in names:
            lower_to_canon.setdefault(n.lower(), n)

        cleaned = (query or "").strip()
        if not cleaned:
            popular = (
                "Bat Dragon",
                "Shadow Dragon",
                "Frost Dragon",
                "Giraffe",
                "Owl",
                "Parrot",
                "Crow",
                "Evil Unicorn",
                "Unicorn",
                "Turtle",
                "Cow",
                "Kangaroo",
                "Arctic Reindeer",
                "Strawberry Shortcake Bat Dragon",
                "Chocolate Chip Bat Dragon",
                "Fairy Bat Dragon",
                "Balloon Unicorn",
                "Peppermint Penguin",
                "Ride A Pet Potion Forever",
                "Fly A Pet Potion Forever",
            )
            out: list[str] = []
            seen: set[str] = set()
            for p in popular:
                hit = lower_to_canon.get(p.lower())
                if hit and hit.lower() not in seen:
                    seen.add(hit.lower())
                    out.append(hit)
                    if len(out) >= max_out:
                        return out
            for n in names:
                if n.lower() not in seen:
                    seen.add(n.lower())
                    out.append(n)
                    if len(out) >= max_out:
                        break
            return out

        q_lower = cleaned.lower()
        q_slug = normalize_slug(cleaned)
        q_compact = re.sub(r"[^a-z0-9]", "", q_lower)

        tier_alias: list[str] = []
        tier_exact: list[str] = []
        tier_prefix: list[str] = []
        tier_word: list[str] = []
        tier_sub: list[str] = []

        # Curated & learned alias matches surface immediately (e.g. "ssbd", "ride pot")
        direct_alias = resolve_curated_alias(cleaned) or self.get_learned_alias(cleaned)
        if direct_alias:
            hit = lower_to_canon.get(direct_alias.lower())
            if hit:
                tier_alias.append(hit)
        if q_slug:
            for alias_k, alias_v in CURATED_ITEM_ALIASES.items():
                if alias_k.startswith(q_slug) or q_slug in alias_k:
                    hit = lower_to_canon.get(alias_v.lower())
                    if hit:
                        tier_alias.append(hit)

        for n in names:
            nl = n.lower()
            if nl == q_lower:
                tier_exact.append(n)
            elif nl.startswith(q_lower):
                tier_prefix.append(n)
            elif any(tok.startswith(q_lower) for tok in re.split(r"[\s\-_]+", nl) if tok):
                tier_word.append(n)
            elif q_lower in nl or (q_compact and q_compact in re.sub(r"[^a-z0-9]", "", nl)):
                tier_sub.append(n)

        out_results: list[str] = []
        seen_lower: set[str] = set()
        for bucket in (tier_alias, tier_exact, tier_prefix, tier_word, tier_sub):
            for cand in bucket:
                cl = cand.lower()
                if cl not in seen_lower:
                    seen_lower.add(cl)
                    out_results.append(cand)
                    if len(out_results) >= max_out:
                        return out_results
        return out_results

    def get_item_all_variations(
        self,
        item: str,
        *,
        search_hints: list[str] | None = None,
    ) -> dict[str, Any]:
        """Look up all cached variant×potion Shark values for an item (read-only, ignores TTL)."""
        raw_query = (item or "").strip()
        catalog_meta = self.get_catalog_meta()

        frost_baseline: float | None = None
        with self._lock, self._connect() as conn:
            frost_row = conn.execute(
                "SELECT shark_value FROM elvebredd_cache WHERE item_key = ?",
                ("frost_dragon|Normal|FR",),
            ).fetchone()
            if frost_row is not None and frost_row["shark_value"] is not None:
                val = float(frost_row["shark_value"])
                if val > 0:
                    frost_baseline = val

        def _build_hit(rows: list[sqlite3.Row], matched_via: str) -> dict[str, Any]:
            variations: dict[tuple[str, str], float] = {}
            canonical_name = str(rows[0]["item"]).strip()
            latest_dt: datetime | None = None
            latest_iso: str | None = None
            for r in rows:
                var = audit_tools.canonicalize_variant(str(r["variant"] or "Normal"))
                pot = audit_tools.canonicalize_potions(str(r["potions"] or "NP"))
                variations[(var, pot)] = float(r["shark_value"])
                eff_dt = self._effective_entry_updated_dt(str(r["updated_at"]), r["notes"])
                if latest_dt is None or eff_dt > latest_dt:
                    latest_dt = eff_dt
                    latest_iso = audit_tools.utc_now_iso(eff_dt)
            return {
                "status": "HIT",
                "query": raw_query,
                "item": canonical_name,
                "matched_via": matched_via,
                "variations": variations,
                "updated_at": latest_iso,
                "frost_baseline": frost_baseline,
                "catalog_meta": catalog_meta,
                "suggestions": [],
            }

        def _fetch_exact_rows(probe: str) -> list[sqlite3.Row]:
            with self._lock, self._connect() as conn:
                return conn.execute(
                    """
                    SELECT item, variant, potions, shark_value, updated_at, notes
                    FROM elvebredd_cache
                    WHERE LOWER(item) = LOWER(?)
                    """,
                    (probe.strip(),),
                ).fetchall()

        def _fetch_compact_rows(probe: str) -> list[sqlite3.Row]:
            compact = re.sub(r"[^a-z0-9]", "", probe.lower())
            if not compact:
                return []
            with self._lock, self._connect() as conn:
                return conn.execute(
                    """
                    SELECT item, variant, potions, shark_value, updated_at, notes
                    FROM elvebredd_cache
                    WHERE compact_name = ?
                    """,
                    (compact,),
                ).fetchall()

        if not raw_query:
            return {
                "status": "MISS",
                "query": raw_query,
                "item": None,
                "matched_via": None,
                "variations": {},
                "updated_at": None,
                "frost_baseline": frost_baseline,
                "catalog_meta": catalog_meta,
                "suggestions": [],
            }

        # 1. Exact item name match
        exact_rows = _fetch_exact_rows(raw_query)
        if exact_rows:
            return _build_hit(exact_rows, "exact")

        # 2. Curated or learned shorthand alias
        alias_name = resolve_curated_alias(raw_query) or self.get_learned_alias(raw_query)
        if alias_name:
            alias_rows = _fetch_exact_rows(alias_name) or _fetch_compact_rows(alias_name)
            if alias_rows:
                return _build_hit(alias_rows, "alias")

        # 3. Indexed compact match (punctuation/spacing-insensitive)
        compact_rows = _fetch_compact_rows(raw_query)
        if compact_rows:
            return _build_hit(compact_rows, "compact")

        # 4. Fuzzy matching & ranked suggestions across all cached item names
        all_names = self.list_all_cached_item_names()
        if not all_names:
            return {
                "status": "MISS",
                "query": raw_query,
                "item": None,
                "matched_via": None,
                "variations": {},
                "updated_at": None,
                "frost_baseline": frost_baseline,
                "catalog_meta": catalog_meta,
                "suggestions": [],
            }

        candidates = [{"alt": n, "data_type": ""} for n in all_names]
        decision = evaluate_candidates(raw_query, candidates, search_hints=search_hints, top_k=8)
        if decision.mode in {"exact", "high_fuzzy"} and decision.winner is not None:
            fuzzy_rows = _fetch_exact_rows(decision.winner.name)
            if fuzzy_rows:
                return _build_hit(fuzzy_rows, "fuzzy")

        suggestions: list[str] = []
        seen_sugg: set[str] = set()
        for c in decision.candidates:
            if c.score >= 0.30 and c.name.lower() not in seen_sugg:
                seen_sugg.add(c.name.lower())
                suggestions.append(c.name)
                if len(suggestions) >= 5:
                    break
        if len(suggestions) < 5:
            for extra in self.search_cached_item_names(raw_query, limit=5):
                if extra.lower() not in seen_sugg:
                    seen_sugg.add(extra.lower())
                    suggestions.append(extra)
                    if len(suggestions) >= 5:
                        break

        return {
            "status": "AMBIGUOUS" if suggestions else "MISS",
            "query": raw_query,
            "item": None,
            "matched_via": None,
            "variations": {},
            "updated_at": None,
            "frost_baseline": frost_baseline,
            "catalog_meta": catalog_meta,
            "suggestions": suggestions,
        }

    # --- Learned Item Aliases ---

    def get_learned_alias(self, item_name: str) -> str | None:
        """Look up a previously learned unambiguous `raw_name -> canonical_name` alias."""
        slug = normalize_slug(item_name)
        if not slug:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT canonical_name FROM item_aliases WHERE raw_slug = ?",
                (slug,),
            ).fetchone()
            if row and row["canonical_name"]:
                return str(row["canonical_name"]).strip()
        return None

    def save_learned_alias(
        self,
        raw_name: str,
        canonical_name: str,
        *,
        source: str = "learned",
        now: datetime | None = None,
    ) -> bool:
        """Persist an unambiguous `raw_name -> canonical_name` mapping for future tickets."""
        slug = normalize_slug(raw_name)
        canon = canonical_name.strip()
        if not slug or not canon or slug == normalize_slug(canon):
            return False
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO item_aliases (raw_slug, raw_name, canonical_name, source, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(raw_slug) DO UPDATE SET
                    raw_name = excluded.raw_name,
                    canonical_name = excluded.canonical_name,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (slug, raw_name.strip(), canon, source, now_iso, now_iso),
            )
        return True

    # --- Browser Price Bridge Requests ---

    def enqueue_price_requests(
        self,
        items: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Insert or re-open pending price lookup requests for the browser bridge."""
        if not items:
            return []
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        enqueued: list[dict[str, Any]] = []
        seen: set[str] = set()

        with self._lock, self._connect() as conn:
            for raw in items:
                item_name = str(raw.get("item") or raw.get("name") or "").strip()
                if not item_name:
                    continue
                norm_var = audit_tools.canonicalize_variant(raw.get("variant", "Normal"))
                norm_pot = audit_tools.canonicalize_potions(raw.get("potions", "NP"))
                key = audit_tools.normalize_item_key(item_name, norm_var, norm_pot)
                if key in seen:
                    continue
                seen.add(key)

                hints_raw = raw.get("search_hints") or []
                hints = [str(h).strip() for h in hints_raw if isinstance(h, str) and str(h).strip()][:5]
                hints_json = json.dumps(hints, ensure_ascii=False) if hints else None
                ctx_snippet = str(raw.get("context_snippet") or "").strip()[:500] or None
                src_channel_id = str(raw.get("source_channel_id") or "").strip() or None

                existing = conn.execute(
                    "SELECT status, search_hints_json, context_snippet, source_channel_id FROM price_requests WHERE item_key = ?",
                    (key,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO price_requests (
                            item_key, item, variant, potions, status,
                            attempts, search_hints_json, context_snippet,
                            resolved_name, candidates_json, disambiguation_attempted,
                            source_channel_id, requested_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, NULL, NULL, 0, ?, ?, ?)
                        """,
                        (key, item_name, norm_var, norm_pot, hints_json, ctx_snippet, src_channel_id, now_iso, now_iso),
                    )
                elif str(existing["status"]) in {"resolved", "failed"}:
                    conn.execute(
                        """
                        UPDATE price_requests
                        SET item = ?, variant = ?, potions = ?, status = 'pending',
                            claimed_by = NULL, claimed_at = NULL, attempts = 0,
                            last_error = NULL,
                            search_hints_json = COALESCE(?, search_hints_json),
                            context_snippet = COALESCE(?, context_snippet),
                            resolved_name = NULL, candidates_json = NULL,
                            disambiguation_attempted = 0,
                            source_channel_id = COALESCE(?, source_channel_id),
                            requested_at = ?, updated_at = ?
                        WHERE item_key = ?
                        """,
                        (item_name, norm_var, norm_pot, hints_json, ctx_snippet, src_channel_id, now_iso, now_iso, key),
                    )
                else:
                    # Pending/claimed: enrich with hints/context/channel if newly provided
                    if hints_json or ctx_snippet or src_channel_id:
                        conn.execute(
                            """
                            UPDATE price_requests
                            SET search_hints_json = COALESCE(?, search_hints_json),
                                context_snippet = COALESCE(?, context_snippet),
                                source_channel_id = COALESCE(?, source_channel_id),
                                updated_at = ?
                            WHERE item_key = ?
                            """,
                            (hints_json, ctx_snippet, src_channel_id, now_iso, key),
                        )
                enqueued.append(
                    {
                        "item_key": key,
                        "item": item_name,
                        "variant": norm_var,
                        "potions": norm_pot,
                        "search_hints": hints,
                        "context_snippet": ctx_snippet,
                        "source_channel_id": src_channel_id,
                    }
                )
        return enqueued

    def get_price_request(self, item_key: str) -> dict[str, Any] | None:
        """Fetch one price_requests row (including rowid) by item_key."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            return dict(row) if row else None

    def get_price_request_by_rowid(self, rowid: int) -> dict[str, Any] | None:
        """Fetch one price_requests row (including rowid) by SQLite rowid."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE rowid = ?",
                (int(rowid),),
            ).fetchone()
            return dict(row) if row else None

    def queue_manual_price_target(
        self,
        item_key: str,
        *,
        resolved_name: str | None = None,
        reset_only: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Re-queue a price request after a user clicks a candidate or Retry button."""
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            if not row:
                return None
            if reset_only:
                conn.execute(
                    """
                    UPDATE price_requests
                    SET status = 'pending',
                        attempts = 0,
                        claimed_by = NULL,
                        claimed_at = NULL,
                        last_error = NULL,
                        updated_at = ?
                    WHERE item_key = ?
                    """,
                    (now_iso, item_key),
                )
            elif resolved_name and resolved_name.strip():
                conn.execute(
                    """
                    UPDATE price_requests
                    SET status = 'pending',
                        attempts = 0,
                        claimed_by = NULL,
                        claimed_at = NULL,
                        last_error = NULL,
                        resolved_name = ?,
                        disambiguation_attempted = 1,
                        updated_at = ?
                    WHERE item_key = ?
                    """,
                    (resolved_name.strip(), now_iso, item_key),
                )
            else:
                return None
            updated = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            return dict(updated) if updated else None

    def update_price_request_disambiguation(
        self,
        item_key: str,
        *,
        resolved_name: str | None = None,
        candidates: list[dict[str, Any]] | None = None,
        mark_failed: bool = False,
        error: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Record Layer-2 Gemini disambiguation result and either re-queue with exact_target or fail."""
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        cand_json = json.dumps(candidates[:12], ensure_ascii=False) if candidates else None
        new_status = "failed" if mark_failed else "pending"
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE price_requests
                SET status = ?,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    resolved_name = COALESCE(?, resolved_name),
                    candidates_json = COALESCE(?, candidates_json),
                    disambiguation_attempted = 1,
                    last_error = ?,
                    updated_at = ?
                WHERE item_key = ?
                """,
                (
                    new_status,
                    resolved_name.strip() if resolved_name else None,
                    cand_json,
                    (error or "")[:400] or None,
                    now_iso,
                    item_key,
                ),
            )
            updated = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            return dict(updated) if updated else None

    def claim_pending_price_requests(
        self,
        *,
        client_id: str,
        limit: int = 5,
        lease_seconds: int = 90,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Reclaim expired leases and atomically claim up to `limit` pending price requests."""
        ref_now = _utc_now(now)
        now_iso = audit_tools.utc_now_iso(ref_now)
        stale_cutoff_iso = audit_tools.utc_now_iso(ref_now - timedelta(seconds=lease_seconds))
        max_rows = max(1, min(20, int(limit)))

        with self._lock, self._connect() as conn:
            # Release any stale claimed leases back to pending
            conn.execute(
                """
                UPDATE price_requests
                SET status = 'pending', claimed_by = NULL, claimed_at = NULL, updated_at = ?
                WHERE status = 'claimed' AND claimed_at IS NOT NULL AND claimed_at < ?
                """,
                (now_iso, stale_cutoff_iso),
            )
            rows = conn.execute(
                """
                SELECT * FROM price_requests
                WHERE status = 'pending'
                ORDER BY requested_at ASC
                LIMIT ?
                """,
                (max_rows,),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for r in rows:
                conn.execute(
                    """
                    UPDATE price_requests
                    SET status = 'claimed', claimed_by = ?, claimed_at = ?, updated_at = ?
                    WHERE item_key = ?
                    """,
                    (client_id[:120], now_iso, now_iso, r["item_key"]),
                )
                d = dict(r)
                d["status"] = "claimed"
                d["claimed_by"] = client_id[:120]
                d["claimed_at"] = now_iso
                claimed.append(d)
            return claimed

    def extend_price_request_leases(
        self,
        item_keys: list[str],
        *,
        client_id: str | None = None,
        now: datetime | None = None,
    ) -> int:
        """Refresh `claimed_at` on active claimed price requests when Firefox reports progress."""
        del client_id
        unique_keys = list(dict.fromkeys(str(k).strip() for k in item_keys if k and str(k).strip()))
        if not unique_keys:
            return 0
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        placeholders = ",".join("?" for _ in unique_keys)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE price_requests
                SET claimed_at = ?, updated_at = ?
                WHERE status = 'claimed' AND item_key IN ({placeholders})
                """,
                (now_iso, now_iso, *unique_keys),
            )
            return int(cur.rowcount)

    def resolve_price_request(
        self,
        *,
        item_key: str | None = None,
        item: str,
        variant: str = "Normal",
        potions: str = "NP",
        shark_value: float,
        matched_name: str | None = None,
        learn_alias: bool = False,
        notes: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Persist a resolved Shark value into cache (both requested & matched keys) and mark resolved."""
        ref_now = _utc_now(now)
        now_iso = audit_tools.utc_now_iso(ref_now)
        norm_var = audit_tools.canonicalize_variant(variant)
        norm_pot = audit_tools.canonicalize_potions(potions)
        req_item = item.strip()
        canon_key = audit_tools.normalize_item_key(req_item, norm_var, norm_pot)

        cache_entries: list[dict[str, Any]] = [
            {
                "item": req_item,
                "variant": norm_var,
                "potions": norm_pot,
                "shark_value": float(shark_value),
                "notes": notes or "Resolved via Elvebredd Browser Bridge",
            }
        ]
        cleaned_matched = (matched_name or "").strip()
        if cleaned_matched:
            matched_key = audit_tools.normalize_item_key(cleaned_matched, norm_var, norm_pot)
            if matched_key != canon_key:
                cache_entries.append(
                    {
                        "item": cleaned_matched,
                        "variant": norm_var,
                        "potions": norm_pot,
                        "shark_value": float(shark_value),
                        "notes": notes or "Resolved via Elvebredd Browser Bridge",
                    }
                )

        self.upsert_cached_items(cache_entries, now=ref_now)
        if learn_alias and cleaned_matched:
            self.save_learned_alias(req_item, cleaned_matched, source="learned", now=ref_now)

        if item_key and item_key != canon_key:
            with self._lock, self._connect() as conn:
                conn.execute(
                    """
                    UPDATE price_requests
                    SET status = 'resolved', last_error = NULL, updated_at = ?
                    WHERE item_key = ?
                    """,
                    (now_iso, item_key),
                )
        return canon_key

    def fail_price_request(
        self,
        item_key: str,
        error: str,
        *,
        max_attempts: int = 3,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Record a lookup failure; retry until `max_attempts`, then mark `failed`."""
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT rowid, * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            if not row:
                return None
            new_attempts = int(row["attempts"]) + 1
            new_status = "failed" if new_attempts >= max_attempts else "pending"
            conn.execute(
                """
                UPDATE price_requests
                SET status = ?, attempts = ?, claimed_by = NULL, claimed_at = NULL,
                    last_error = ?, updated_at = ?
                WHERE item_key = ?
                """,
                (new_status, new_attempts, error[:400], now_iso, item_key),
            )
            result = dict(row)
            result["status"] = new_status
            result["attempts"] = new_attempts
            result["last_error"] = error[:400]
            return result

    def list_pending_price_requests(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM price_requests
                WHERE status IN ('pending', 'claimed')
                ORDER BY requested_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def list_failed_price_requests(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rowid, * FROM price_requests
                WHERE status = 'failed'
                ORDER BY updated_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Phase 2 Value Updates History ---

    def get_value_updates_for_item(
        self,
        item_key: str,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM elvebredd_value_updates
                WHERE item_key = ?
                ORDER BY effective_date DESC, id DESC
                LIMIT ?
                """,
                (item_key, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- API Usage & Stats ---

    def record_api_usage(
        self,
        *,
        tokens_in: int,
        tokens_out: int,
        requests: int = 1,
        now: datetime | None = None,
    ) -> None:
        date_str = _utc_date_str(now)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO api_usage (date_utc, requests_count, tokens_in, tokens_out)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(date_utc) DO UPDATE SET
                    requests_count = api_usage.requests_count + excluded.requests_count,
                    tokens_in = api_usage.tokens_in + excluded.tokens_in,
                    tokens_out = api_usage.tokens_out + excluded.tokens_out
                """,
                (date_str, int(requests), int(tokens_in), int(tokens_out)),
            )

    def get_daily_api_usage(self, now: datetime | None = None) -> dict[str, int]:
        date_str = _utc_date_str(now)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT requests_count, tokens_in, tokens_out FROM api_usage WHERE date_utc = ?",
                (date_str,),
            ).fetchone()
            if not row:
                return {"requests_count": 0, "tokens_in": 0, "tokens_out": 0}
            return {
                "requests_count": int(row["requests_count"]),
                "tokens_in": int(row["tokens_in"]),
                "tokens_out": int(row["tokens_out"]),
            }

    def get_stats_summary(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM audits").fetchone()[0])
            verdict_rows = conn.execute(
                "SELECT verdict, COUNT(*) AS cnt FROM audits GROUP BY verdict"
            ).fetchall()
            verdicts = {str(r["verdict"]): int(r["cnt"]) for r in verdict_rows}
            agg = conn.execute(
                """
                SELECT
                    COALESCE(SUM(tokens_in), 0) AS total_in,
                    COALESCE(SUM(tokens_out), 0) AS total_out,
                    COALESCE(AVG(NULLIF(latency_ms, 0)), 0) AS avg_ms
                FROM audits
                """
            ).fetchone()
            cache_cnt = int(conn.execute("SELECT COUNT(*) FROM elvebredd_cache").fetchone()[0])
            pending_price_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM price_requests WHERE status IN ('pending', 'claimed')"
                ).fetchone()[0]
            )

        return {
            "total_audits": total,
            "verdicts": verdicts,
            "total_tokens_in": int(agg["total_in"]),
            "total_tokens_out": int(agg["total_out"]),
            "avg_latency_ms": int(agg["avg_ms"]),
            "cached_items": cache_cnt,
            "pending_price_requests": pending_price_cnt,
            "queue_counts": self.count_jobs_by_status(),
            "today_api_usage": self.get_daily_api_usage(),
        }

    # --- Operational Metadata & Online SQLite Backups ---

    def get_meta(self, key: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM bot_meta WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str, *, now: datetime | None = None) -> None:
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_meta (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), now_iso),
            )

    def delete_meta(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM bot_meta WHERE key = ?", (key,))

    def get_meta_json(self, key: str, default: Any = None) -> Any:
        raw = self.get_meta(key)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    def set_meta_json(self, key: str, value: Any, *, now: datetime | None = None) -> None:
        self.set_meta(key, json.dumps(value, separators=(",", ":")), now=now)

    # --- Staff Roster, Message Snapshots, Templates & Weekly Feedback ---

    def _hydrate_staff_row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        try:
            d["aliases"] = json.loads(str(d.get("aliases_json") or "[]"))
        except Exception:
            d["aliases"] = []
        d["active"] = bool(d.get("active", 1))
        return d

    def upsert_staff_member(
        self,
        *,
        display_name: str,
        discord_user_id: int | None = None,
        aliases: list[str] | None = None,
        role_title: str = "Stocker",
        active: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_name = display_name.strip()
        if not clean_name:
            raise ValueError("display_name is required.")
        clean_aliases = parse_aliases_csv(",".join(aliases or []))
        now_iso = audit_tools.utc_now_iso(_utc_now(now))

        with self._lock, self._connect() as conn:
            existing = None
            if discord_user_id is not None:
                existing = conn.execute(
                    "SELECT * FROM staff_roster WHERE discord_user_id = ?",
                    (int(discord_user_id),),
                ).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT * FROM staff_roster WHERE LOWER(display_name) = LOWER(?)",
                    (clean_name,),
                ).fetchone()

            if existing is not None:
                conn.execute(
                    """
                    UPDATE staff_roster
                    SET discord_user_id = COALESCE(?, discord_user_id),
                        display_name = ?,
                        aliases_json = ?,
                        role_title = ?,
                        active = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        int(discord_user_id) if discord_user_id is not None else None,
                        clean_name,
                        json.dumps(clean_aliases),
                        (role_title or "Stocker").strip(),
                        1 if active else 0,
                        now_iso,
                        int(existing["id"]),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM staff_roster WHERE id = ?",
                    (int(existing["id"]),),
                ).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO staff_roster (
                        discord_user_id, display_name, aliases_json,
                        role_title, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(discord_user_id) if discord_user_id is not None else None,
                        clean_name,
                        json.dumps(clean_aliases),
                        (role_title or "Stocker").strip(),
                        1 if active else 0,
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM staff_roster WHERE id = ?",
                    (int(cur.lastrowid),),
                ).fetchone()

        return self._hydrate_staff_row(row) or {}

    def update_staff_member(
        self,
        staff_id: int,
        *,
        display_name: str | None = None,
        discord_user_id: int | None = None,
        aliases: list[str] | None = None,
        role_title: str | None = None,
        active: bool | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM staff_roster WHERE id = ?",
                (int(staff_id),),
            ).fetchone()
            if row is None:
                return None
            new_name = display_name.strip() if display_name is not None and display_name.strip() else str(row["display_name"])
            new_uid = int(discord_user_id) if discord_user_id is not None else row["discord_user_id"]
            new_aliases_json = (
                json.dumps(parse_aliases_csv(",".join(aliases)))
                if aliases is not None
                else str(row["aliases_json"])
            )
            new_role = role_title.strip() if role_title is not None and role_title.strip() else str(row["role_title"])
            new_active = (1 if active else 0) if active is not None else int(row["active"])
            conn.execute(
                """
                UPDATE staff_roster
                SET discord_user_id = ?, display_name = ?, aliases_json = ?,
                    role_title = ?, active = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_uid, new_name, new_aliases_json, new_role, new_active, now_iso, int(staff_id)),
            )
            updated = conn.execute(
                "SELECT * FROM staff_roster WHERE id = ?",
                (int(staff_id),),
            ).fetchone()
        return self._hydrate_staff_row(updated)

    def remove_staff_member(self, staff_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM staff_roster WHERE id = ?", (int(staff_id),))
            return cur.rowcount > 0

    def get_staff_member(self, staff_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM staff_roster WHERE id = ?",
                (int(staff_id),),
            ).fetchone()
        return self._hydrate_staff_row(row)

    def list_staff_members(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM staff_roster"
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY active DESC, LOWER(display_name) ASC"
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [h for r in rows if (h := self._hydrate_staff_row(r)) is not None]

    def find_staff_member(self, query: str) -> dict[str, Any] | None:
        cleaned = (query or "").strip()
        if not cleaned:
            return None
        roster = self.list_staff_members(active_only=False)
        uid_clean = cleaned.strip("<>@!")
        if uid_clean.isdigit():
            uid_int = int(uid_clean)
            for r in roster:
                if r.get("discord_user_id") == uid_int or r.get("id") == uid_int:
                    return r
        return match_staff_to_roster(cleaned, roster)

    def record_message_snapshot(
        self,
        *,
        week_key: str,
        staff_key: str,
        staff_display: str,
        week_count: int,
        staff_id: int | None = None,
        today_count: int | None = None,
        month_count: int | None = None,
        total_count: int | None = None,
        source_message_id: int | None = None,
        captured_by: int = 0,
        now: datetime | None = None,
    ) -> int:
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO staff_message_snapshots (
                    staff_id, staff_key, staff_display, week_key,
                    today_count, week_count, month_count, total_count,
                    source_message_id, captured_by, captured_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(staff_id) if staff_id is not None else None,
                    normalize_staff_key(staff_key),
                    staff_display.strip(),
                    str(week_key).strip(),
                    int(today_count) if today_count is not None else None,
                    int(week_count),
                    int(month_count) if month_count is not None else None,
                    int(total_count) if total_count is not None else None,
                    int(source_message_id) if source_message_id is not None else None,
                    int(captured_by),
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def get_latest_message_snapshot(
        self,
        week_key: str,
        *,
        staff_id: int | None = None,
        staff_keys: list[str] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            if staff_id is not None:
                row = conn.execute(
                    """
                    SELECT * FROM staff_message_snapshots
                    WHERE week_key = ? AND staff_id = ?
                    ORDER BY captured_at DESC, id DESC
                    LIMIT 1
                    """,
                    (str(week_key).strip(), int(staff_id)),
                ).fetchone()
                if row:
                    return dict(row)
            norm_keys = [normalize_staff_key(k) for k in (staff_keys or []) if normalize_staff_key(k)]
            if norm_keys:
                placeholders = ",".join("?" for _ in norm_keys)
                row = conn.execute(
                    f"""
                    SELECT * FROM staff_message_snapshots
                    WHERE week_key = ? AND staff_key IN ({placeholders})
                    ORDER BY captured_at DESC, id DESC
                    LIMIT 1
                    """,
                    (str(week_key).strip(), *norm_keys),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def list_week_message_snapshots(self, week_key: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM staff_message_snapshots
                WHERE week_key = ?
                ORDER BY captured_at DESC, id DESC
                """,
                (str(week_key).strip(),),
            ).fetchall()
        seen: set[str] = set()
        latest: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            dedup_key = f"id:{d['staff_id']}" if d.get("staff_id") is not None else f"key:{d['staff_key']}"
            if dedup_key not in seen:
                seen.add(dedup_key)
                latest.append(d)
        return latest

    def get_audits_in_utc_window(
        self,
        start_utc_iso: str,
        end_utc_iso: str,
    ) -> list[dict[str, Any]]:
        """Return audits whose `COALESCE(ticket_closed_at, audited_at)` falls in `[start, end)`."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM audits
                WHERE COALESCE(ticket_closed_at, audited_at) >= ?
                  AND COALESCE(ticket_closed_at, audited_at) < ?
                ORDER BY COALESCE(ticket_closed_at, audited_at) ASC
                """,
                (str(start_utc_iso), str(end_utc_iso)),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_recent_primary_staff_names(self, limit: int = 25) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT staff_json FROM audits
                ORDER BY COALESCE(ticket_closed_at, audited_at) DESC
                LIMIT 200
                """
            ).fetchall()
        seen: set[str] = set()
        out: list[str] = []
        for r in rows:
            try:
                staff_list = json.loads(str(r["staff_json"] or "[]"))
            except Exception:
                continue
            if not staff_list:
                continue
            first = staff_list[0]
            name = str(first.get("username") if isinstance(first, dict) else first).strip()
            key = normalize_staff_key(name)
            if name and key not in seen:
                seen.add(key)
                out.append(name)
                if len(out) >= limit:
                    break
        return out

    def get_reviewer_template(self, user_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM reviewer_templates WHERE user_id = ?",
                (int(user_id),),
            ).fetchone()
        return dict(row) if row else None

    def save_reviewer_template(
        self,
        user_id: int,
        template_text: str,
        *,
        sample_source: str | None = None,
        now: datetime | None = None,
    ) -> None:
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reviewer_templates (user_id, template_text, sample_source, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    template_text = excluded.template_text,
                    sample_source = excluded.sample_source,
                    updated_at = excluded.updated_at
                """,
                (int(user_id), template_text, sample_source, now_iso),
            )

    def delete_reviewer_template(self, user_id: int) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM reviewer_templates WHERE user_id = ?", (int(user_id),))
            return cur.rowcount > 0

    def record_feedback_history(
        self,
        *,
        staff_id: int | None,
        staff_display: str,
        week_key: str,
        period_label: str,
        week_messages: int | None,
        ticket_count: int,
        critical_fails: int,
        minor_fails: int,
        rendered_text: str,
        created_by: int,
        log_message_id: int | None = None,
        now: datetime | None = None,
    ) -> int:
        now_iso = audit_tools.utc_now_iso(_utc_now(now))
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO feedback_history (
                    staff_id, staff_display, week_key, period_label,
                    week_messages, ticket_count, critical_fails, minor_fails,
                    rendered_text, created_by, log_message_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(staff_id) if staff_id is not None else None,
                    staff_display.strip(),
                    str(week_key).strip(),
                    str(period_label).strip(),
                    int(week_messages) if week_messages is not None else None,
                    int(ticket_count),
                    int(critical_fails),
                    int(minor_fails),
                    rendered_text,
                    int(created_by),
                    int(log_message_id) if log_message_id is not None else None,
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def create_backup(
        self,
        backups_dir: Path,
        *,
        retention_days: int = 7,
        now: datetime | None = None,
    ) -> Path:
        """Create a WAL-safe online SQLite backup and prune old backup files beyond retention."""
        ref_now = _utc_now(now)
        date_str = ref_now.strftime("%Y-%m-%d")
        backups_dir.mkdir(parents=True, exist_ok=True)
        target = backups_dir / f"auditor-{date_str}.db"
        tmp_target = backups_dir / f".auditor-{date_str}.db.tmp"

        with self._lock, self._connect() as src_conn:
            if tmp_target.exists():
                tmp_target.unlink()
            dst_conn = sqlite3.connect(tmp_target)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
            tmp_target.replace(target)

        if retention_days > 0:
            cutoff_date = (ref_now - timedelta(days=retention_days)).date()
            for existing in backups_dir.glob("auditor-*.db"):
                m = re.fullmatch(r"auditor-(\d{4}-\d{2}-\d{2})\.db", existing.name)
                if not m:
                    continue
                try:
                    file_date = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                except ValueError:
                    continue
                if file_date < cutoff_date:
                    try:
                        existing.unlink()
                    except OSError:
                        pass

        self.set_meta("last_backup_date_utc", date_str, now=ref_now)
        return target

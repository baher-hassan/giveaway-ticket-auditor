"""SQLite WAL persistence layer with bidirectional Stage 1 JSON synchronization."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from bot.item_matcher import normalize_slug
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
"""

_PRICE_REQUEST_EXTRA_COLS: tuple[tuple[str, str], ...] = (
    ("search_hints_json", "TEXT"),
    ("context_snippet", "TEXT"),
    ("resolved_name", "TEXT"),
    ("candidates_json", "TEXT"),
    ("disambiguation_attempted", "INTEGER NOT NULL DEFAULT 0"),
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
    ) -> None:
        self.db_path = db_path
        self.audit_index_path = audit_index_path
        self.elvebredd_cache_path = elvebredd_cache_path
        self._persistent_connection = bool(persistent_connection)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()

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
                conn.execute(
                    """
                    INSERT INTO elvebredd_cache (
                        item_key, item, variant, potions, shark_value, updated_at, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        item = excluded.item,
                        variant = excluded.variant,
                        potions = excluded.potions,
                        shark_value = excluded.shark_value,
                        updated_at = excluded.updated_at,
                        notes = excluded.notes
                    """,
                    (
                        item_key,
                        str(entry.get("item") or ""),
                        str(entry.get("variant") or "Normal"),
                        str(entry.get("potions") or "NP"),
                        float(shark_val),
                        updated_at,
                        entry.get("notes"),
                    ),
                )
                imported_cache += 1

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

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audits (
                    channel_id, url, slug, verdict, staff_json,
                    critical_fails, minor_fails, discord_message_id, discord_thread_id,
                    tokens_in, tokens_out, latency_ms, model_used, json_path,
                    audited_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        "SELECT item, variant, potions, shark_value, updated_at FROM elvebredd_cache WHERE item_key = ?",
                        (key,),
                    ).fetchone()
                if row is not None:
                    updated_dt = audit_tools.parse_iso_dt(str(row["updated_at"]))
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
                # Fallback: space/punctuation-insensitive match on item name with same variant & potions
                compact_target = re.sub(r"[^a-z0-9]", "", item.lower())
                if compact_target:
                    candidates = conn.execute(
                        "SELECT * FROM elvebredd_cache WHERE variant = ? AND potions = ?",
                        (norm_var, norm_pot),
                    ).fetchall()
                    for cand in candidates:
                        if re.sub(r"[^a-z0-9]", "", str(cand["item"]).lower()) == compact_target:
                            row = cand
                            key = str(cand["item_key"])
                            break

        if not row:
            return {"status": "MISS", "key": key, "entry": None}

        updated_dt = audit_tools.parse_iso_dt(str(row["updated_at"]))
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
                    norm_var = audit_tools.canonicalize_variant(raw.get("variant", "Normal"))
                    norm_pot = audit_tools.canonicalize_potions(raw.get("potions", "NP"))
                    key = audit_tools.normalize_item_key(item_name, norm_var, norm_pot)
                    shark_val = float(raw["shark_value"])
                    notes = raw.get("notes")
                    conn.execute(
                        """
                        INSERT INTO elvebredd_cache (
                            item_key, item, variant, potions, shark_value, updated_at, notes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(item_key) DO UPDATE SET
                            item = excluded.item,
                            variant = excluded.variant,
                            potions = excluded.potions,
                            shark_value = excluded.shark_value,
                            updated_at = excluded.updated_at,
                            notes = excluded.notes
                        """,
                        (key, item_name, norm_var, norm_pot, shark_val, now_iso, notes),
                    )
                    conn.execute(
                        """
                        UPDATE price_requests
                        SET status = 'resolved', last_error = NULL, updated_at = ?
                        WHERE item_key = ? AND status != 'resolved'
                        """,
                        (now_iso, key),
                    )

            audit_tools.cache_set_batch(
                self.elvebredd_cache_path,
                items,
                now=now_dt,
            )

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

                existing = conn.execute(
                    "SELECT status, search_hints_json, context_snippet FROM price_requests WHERE item_key = ?",
                    (key,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO price_requests (
                            item_key, item, variant, potions, status,
                            attempts, search_hints_json, context_snippet,
                            resolved_name, candidates_json, disambiguation_attempted,
                            requested_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, NULL, NULL, 0, ?, ?)
                        """,
                        (key, item_name, norm_var, norm_pot, hints_json, ctx_snippet, now_iso, now_iso),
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
                            requested_at = ?, updated_at = ?
                        WHERE item_key = ?
                        """,
                        (item_name, norm_var, norm_pot, hints_json, ctx_snippet, now_iso, now_iso, key),
                    )
                else:
                    # Pending/claimed: enrich with hints/context if newly provided
                    if hints_json or ctx_snippet:
                        conn.execute(
                            """
                            UPDATE price_requests
                            SET search_hints_json = COALESCE(?, search_hints_json),
                                context_snippet = COALESCE(?, context_snippet),
                                updated_at = ?
                            WHERE item_key = ?
                            """,
                            (hints_json, ctx_snippet, now_iso, key),
                        )
                enqueued.append(
                    {
                        "item_key": key,
                        "item": item_name,
                        "variant": norm_var,
                        "potions": norm_pot,
                        "search_hints": hints,
                        "context_snippet": ctx_snippet,
                    }
                )
        return enqueued

    def get_price_request(self, item_key: str) -> dict[str, Any] | None:
        """Fetch one price_requests row by item_key."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM price_requests WHERE item_key = ?",
                (item_key,),
            ).fetchone()
            return dict(row) if row else None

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
                "SELECT * FROM price_requests WHERE item_key = ?",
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
                "SELECT * FROM price_requests WHERE item_key = ?",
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
                "SELECT * FROM price_requests WHERE item_key = ?",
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
                SELECT * FROM price_requests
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

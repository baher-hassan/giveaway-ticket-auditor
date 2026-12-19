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
"""


def _utc_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _utc_date_str(now: datetime | None = None) -> str:
    return _utc_now(now).strftime("%Y-%m-%d")


class AuditStore:
    """Concurrency-safe SQLite WAL store synchronized with Stage 1 JSON artifacts."""

    def __init__(
        self,
        db_path: Path,
        audit_index_path: Path,
        elvebredd_cache_path: Path,
    ) -> None:
        self.db_path = db_path
        self.audit_index_path = audit_index_path
        self.elvebredd_cache_path = elvebredd_cache_path
        self._lock = threading.RLock()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create schema if missing and import existing Stage 1 JSON data."""
        with self._lock, self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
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
        entry = {
            "item": row["item"],
            "variant": row["variant"],
            "potions": row["potions"],
            "shark_value": float(row["shark_value"]),
            "updated_at": row["updated_at"],
            "notes": row["notes"],
        }
        if age > timedelta(hours=ttl_hours):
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

            audit_tools.cache_set_batch(
                self.elvebredd_cache_path,
                items,
                now=now_dt,
            )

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

        return {
            "total_audits": total,
            "verdicts": verdicts,
            "total_tokens_in": int(agg["total_in"]),
            "total_tokens_out": int(agg["total_out"]),
            "avg_latency_ms": int(agg["avg_ms"]),
            "cached_items": cache_cnt,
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

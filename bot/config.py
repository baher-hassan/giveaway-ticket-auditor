"""Configuration loader for the Giveaway Ticket Auditor Discord bot."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_int(raw: str | None, default: int = 0) -> int:
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _parse_float(raw: str | None, default: float | None = None) -> float | None:
    if raw is None or not raw.strip():
        return default
    return float(raw.strip())


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_id_set(raw: str | None) -> frozenset[int]:
    if not raw or not raw.strip():
        return frozenset()
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned:
            val = int(cleaned)
            if val > 0:
                ids.add(val)
    return frozenset(ids)


def _resolve_path(raw: str | None, default_rel: str, root: Path) -> Path:
    candidate = Path((raw or default_rel).strip())
    if candidate.is_absolute():
        return candidate
    return (root / candidate).resolve()


@dataclass(frozen=True)
class BotConfig:
    """Immutable runtime settings for the Discord bot and audit pipeline."""

    project_root: Path
    discord_bot_token: str
    private_guild_id: int
    audit_log_channel_id: int
    queue_channel_id: int
    allowed_user_ids: frozenset[int]
    gemini_api_key: str
    gemini_model: str
    gemini_rpm_limit: int
    gemini_rpd_limit: int
    gemini_escalation_model: str | None
    enable_context_cache: bool
    tickettool_auth_state: Path
    playwright_headless: bool
    tickettool_cooldown_seconds: float
    elvebredd_cooldown_seconds: float
    sqlite_db_path: Path
    local_timezone_offset_hours: float | None
    log_level: str
    browser_idle_timeout_seconds: int = 900
    browser_close_after_audit: bool = False
    playwright_timezone_id: str | None = None
    backup_retention_days: int = 7
    cookie_expiry_warn_hours: float = 48.0
    healthcheck_file: Path = Path(tempfile.gettempdir()) / "giveaway-auditor-heartbeat"
    force_sync_commands: bool = False
    price_bridge_enabled: bool = False
    price_bridge_host: str = "127.0.0.1"
    price_bridge_port: int = 8765
    price_bridge_token: str = ""
    price_bridge_wait_seconds: float = 45.0
    gemini_thinking_budget: int = 256
    queue_concurrency: int = 2
    elvebredd_boundary_ttl_hours: int = 24
    elvebredd_stable_ttl_hours: int = 72
    feedback_log_channel_id: int = 0
    feedback_timezone: str = "Africa/Cairo"

    @property
    def data_dir(self) -> Path:
        return self.project_root / "data"

    @property
    def audits_dir(self) -> Path:
        return self.project_root / "audits"

    @property
    def reports_dir(self) -> Path:
        return self.project_root / "reports"

    @property
    def backups_dir(self) -> Path:
        return self.project_root / "backups"

    @property
    def audit_index_path(self) -> Path:
        return self.data_dir / "audit-index.json"

    @property
    def elvebredd_cache_path(self) -> Path:
        return self.data_dir / "elvebredd-cache.json"

    @property
    def rubric_path(self) -> Path:
        return self.project_root / "bot" / "prompts" / "audit_rubric.md"

    def is_user_allowed(self, user_id: int) -> bool:
        return user_id in self.allowed_user_ids


def load_config(
    env_file: Path | None = None,
    *,
    project_root: Path | None = None,
    require_discord: bool = False,
    require_gemini: bool = False,
) -> BotConfig:
    """Load configuration from `.env` + environment variables."""
    root = (project_root or PROJECT_ROOT).resolve()
    env_path = env_file if env_file is not None else (root / ".env")
    if env_path.exists():
        load_dotenv(dotenv_path=env_path, override=False)

    discord_token = (os.getenv("DISCORD_BOT_TOKEN") or "").strip()
    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    escalation_raw = (os.getenv("GEMINI_ESCALATION_MODEL") or "").strip()
    tz_id_raw = (os.getenv("PLAYWRIGHT_TIMEZONE_ID") or "").strip()
    hc_raw = (os.getenv("HEALTHCHECK_FILE") or "").strip()
    healthcheck_path = (
        _resolve_path(hc_raw, "", root)
        if hc_raw
        else Path(tempfile.gettempdir()) / "giveaway-auditor-heartbeat"
    )

    cfg = BotConfig(
        project_root=root,
        discord_bot_token=discord_token,
        private_guild_id=_parse_int(os.getenv("PRIVATE_GUILD_ID"), 0),
        audit_log_channel_id=_parse_int(os.getenv("AUDIT_LOG_CHANNEL_ID"), 0),
        queue_channel_id=_parse_int(os.getenv("QUEUE_CHANNEL_ID"), 0),
        allowed_user_ids=_parse_id_set(os.getenv("ALLOWED_USER_IDS")),
        gemini_api_key=gemini_key,
        gemini_model=(os.getenv("GEMINI_MODEL") or "gemini-2.5-flash").strip(),
        gemini_rpm_limit=max(1, _parse_int(os.getenv("GEMINI_RPM_LIMIT"), 10)),
        gemini_rpd_limit=max(1, _parse_int(os.getenv("GEMINI_RPD_LIMIT"), 250)),
        gemini_escalation_model=escalation_raw or None,
        enable_context_cache=_parse_bool(os.getenv("ENABLE_CONTEXT_CACHE"), False),
        tickettool_auth_state=_resolve_path(
            os.getenv("TICKETTOOL_AUTH_STATE"), "secrets/tickettool-auth.json", root
        ),
        playwright_headless=_parse_bool(os.getenv("PLAYWRIGHT_HEADLESS"), True),
        tickettool_cooldown_seconds=max(
            0.0, _parse_float(os.getenv("TICKETTOOL_COOLDOWN_SECONDS"), 2.5) or 2.5
        ),
        elvebredd_cooldown_seconds=max(
            0.0, _parse_float(os.getenv("ELVEBREDD_COOLDOWN_SECONDS"), 2.0) or 2.0
        ),
        sqlite_db_path=_resolve_path(
            os.getenv("SQLITE_DB_PATH"), "data/auditor.db", root
        ),
        local_timezone_offset_hours=_parse_float(
            os.getenv("LOCAL_TIMEZONE_OFFSET_HOURS"), None
        ),
        log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper(),
        browser_idle_timeout_seconds=max(
            0, _parse_int(os.getenv("BROWSER_IDLE_TIMEOUT_SECONDS"), 900)
        ),
        browser_close_after_audit=_parse_bool(
            os.getenv("BROWSER_CLOSE_AFTER_AUDIT"), False
        ),
        playwright_timezone_id=tz_id_raw or None,
        backup_retention_days=max(
            0, _parse_int(os.getenv("BACKUP_RETENTION_DAYS"), 7)
        ),
        cookie_expiry_warn_hours=max(
            0.0, _parse_float(os.getenv("COOKIE_EXPIRY_WARN_HOURS"), 48.0) or 48.0
        ),
        healthcheck_file=healthcheck_path,
        force_sync_commands=_parse_bool(os.getenv("FORCE_SYNC_COMMANDS"), False),
        price_bridge_enabled=_parse_bool(os.getenv("PRICE_BRIDGE_ENABLED"), False),
        price_bridge_host=(os.getenv("PRICE_BRIDGE_HOST") or "127.0.0.1").strip(),
        price_bridge_port=max(1, min(65535, _parse_int(os.getenv("PRICE_BRIDGE_PORT"), 8765))),
        price_bridge_token=(os.getenv("PRICE_BRIDGE_TOKEN") or "").strip(),
        price_bridge_wait_seconds=max(
            0.0, _parse_float(os.getenv("PRICE_BRIDGE_WAIT_SECONDS"), 45.0) or 45.0
        ),
        gemini_thinking_budget=max(-1, _parse_int(os.getenv("GEMINI_THINKING_BUDGET"), 256)),
        queue_concurrency=max(1, min(4, _parse_int(os.getenv("QUEUE_CONCURRENCY"), 2))),
        elvebredd_boundary_ttl_hours=max(
            1, _parse_int(os.getenv("ELVEBREDD_BOUNDARY_TTL_HOURS"), 24)
        ),
        elvebredd_stable_ttl_hours=max(
            1, _parse_int(os.getenv("ELVEBREDD_STABLE_TTL_HOURS"), 72)
        ),
        feedback_log_channel_id=_parse_int(os.getenv("FEEDBACK_LOG_CHANNEL_ID"), 0),
        feedback_timezone=(os.getenv("FEEDBACK_TIMEZONE") or "Africa/Cairo").strip(),
    )

    errors: list[str] = []
    if cfg.price_bridge_enabled and (
        not cfg.price_bridge_token
        or cfg.price_bridge_token == "change_me_to_a_long_random_secret_token"
    ):
        errors.append(
            "PRICE_BRIDGE_TOKEN must be set to a strong secret when PRICE_BRIDGE_ENABLED=true."
        )
    if require_discord:
        if not cfg.discord_bot_token or cfg.discord_bot_token == "your_discord_bot_token_here":
            errors.append("DISCORD_BOT_TOKEN is missing or still set to placeholder.")
        if cfg.audit_log_channel_id <= 0:
            errors.append("AUDIT_LOG_CHANNEL_ID must be set to your private server's log channel ID.")
        if not cfg.allowed_user_ids:
            errors.append("ALLOWED_USER_IDS must contain at least your Discord user ID.")
    if require_gemini:
        if not cfg.gemini_api_key or cfg.gemini_api_key == "your_gemini_api_key_here":
            errors.append("GEMINI_API_KEY is missing or still set to placeholder.")

    if errors:
        raise ValueError("Invalid bot configuration:\n- " + "\n- ".join(errors))

    return cfg

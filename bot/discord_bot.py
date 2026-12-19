"""Discord bot with User-Installable App context menu, slash commands, and #queue watcher."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import signal
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord
from discord import app_commands

from bot.auth_login import inspect_auth_state
from bot.browser_manager import BrowserManager
from bot.config import BotConfig, load_config
from bot.elvebredd_client import ElvebreddClient
from bot.embeds import (
    build_ephemeral_summary,
    build_flagged_thread_messages,
    build_summary_embed,
)
from bot.llm_auditor import DailyQuotaExceededError, GeminiAuditor
from bot.pipeline import AuditPipeline, AuditRunResult
from bot.storage import AuditStore
from bot.ticket_fetcher import TicketFetcher, TicketToolAuthExpiredError
from scripts import audit_tools

logger = logging.getLogger(__name__)

TICKETTOOL_URL_RE = re.compile(
    r"https?://(?:www\.)?tickettool\.xyz/[^\s<>()\"'`]+",
    re.IGNORECASE,
)


@dataclass
class ExtractedTicketSource:
    """A single ticket transcript source extracted from a Discord message."""

    url: str
    channel_id: str
    html_attachment: Any | None = None


def extract_urls_from_text(text: str | None) -> list[str]:
    """Extract deduplicated tickettool.xyz URLs from raw text."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in TICKETTOOL_URL_RE.finditer(text):
        cleaned = match.group(0).rstrip(".,;!?)]}>\"'")
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    return found


def extract_ticket_sources_from_message(message: Any) -> list[ExtractedTicketSource]:
    """Extract tickettool.xyz URLs (content, embeds, link buttons) and .html attachments from a Discord message."""
    candidate_urls: list[str] = []
    candidate_urls.extend(extract_urls_from_text(getattr(message, "content", None)))

    # Scan embeds (url, title, description, fields, footer)
    for embed in getattr(message, "embeds", None) or []:
        for attr in ("url", "title", "description"):
            candidate_urls.extend(extract_urls_from_text(getattr(embed, attr, None)))
        for field in getattr(embed, "fields", None) or []:
            candidate_urls.extend(extract_urls_from_text(getattr(field, "name", None)))
            candidate_urls.extend(extract_urls_from_text(getattr(field, "value", None)))
        footer = getattr(embed, "footer", None)
        if footer:
            candidate_urls.extend(extract_urls_from_text(getattr(footer, "text", None)))

    # Scan ActionRow link buttons (`components`) — Ticket Tool frequently puts the URL on a button!
    for row in getattr(message, "components", None) or []:
        children = getattr(row, "children", None) or []
        for child in children:
            btn_url = getattr(child, "url", None)
            if btn_url:
                candidate_urls.extend(extract_urls_from_text(str(btn_url)))

    sources: list[ExtractedTicketSource] = []
    seen_cids: set[str] = set()

    for url in candidate_urls:
        parsed = audit_tools.parse_ticket_url(url)
        cid = parsed["channel_id"]
        if cid not in seen_cids:
            seen_cids.add(cid)
            sources.append(ExtractedTicketSource(url=parsed["url"], channel_id=cid))

    # Also support direct .html transcript attachments!
    for att in getattr(message, "attachments", None) or []:
        fname = str(getattr(att, "filename", "") or "")
        if fname.lower().endswith(".html"):
            att_url = str(getattr(att, "url", "") or f"attachment://{fname}")
            parsed = audit_tools.parse_ticket_url(att_url)
            cid = parsed["channel_id"]
            if cid not in seen_cids:
                seen_cids.add(cid)
                sources.append(
                    ExtractedTicketSource(
                        url=att_url,
                        channel_id=cid,
                        html_attachment=att,
                    )
                )

    return sources


def compute_command_tree_hash(
    tree: app_commands.CommandTree, private_guild_id: int
) -> str:
    """Return a deterministic SHA-256 hash of registered application commands & guild target."""
    serialized: list[dict[str, Any]] = []
    for cmd in tree.get_commands():
        to_dict = getattr(cmd, "to_dict", None)
        if callable(to_dict):
            serialized.append(to_dict(tree))
        else:
            serialized.append({"name": getattr(cmd, "name", str(cmd))})
    serialized.sort(key=lambda item: (str(item.get("name", "")), int(item.get("type", 1))))
    payload = {
        "private_guild_id": int(private_guild_id),
        "commands": serialized,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _format_expiry_hint(auth_info: dict[str, Any]) -> str:
    hours = auth_info.get("hours_until_expiry")
    if hours is None:
        return "session cookies (no fixed expiry timestamp)"
    if hours <= 0:
        return "⚠️ **EXPIRED** — refresh needed"
    if hours < 48:
        return f"⚠️ expires in **{hours:.1f}h** (`{auth_info.get('earliest_expiry_at')}`)"
    days = hours / 24.0
    return f"expires in ~**{days:.1f}d** (`{auth_info.get('earliest_expiry_at')}`)"


@dataclass
class _QueuedJobOutcome:
    result: AuditRunResult | None = None
    log_jump_url: str | None = None
    error: str | None = None
    auth_expired: bool = False


class TicketAuditorBot(discord.Client):
    """Discord bot orchestrating background audit jobs, User-App commands, and private server logs."""

    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # Needed for #queue watcher in your private server
        intents.guilds = True

        super().__init__(intents=intents)
        self.config = config
        self.tree = app_commands.CommandTree(self)

        self.store = AuditStore(
            db_path=config.sqlite_db_path,
            audit_index_path=config.audit_index_path,
            elvebredd_cache_path=config.elvebredd_cache_path,
        )
        self.browser_manager = BrowserManager(config)
        self.fetcher = TicketFetcher(self.browser_manager)
        self.elvebredd = ElvebreddClient(self.store, self.browser_manager)
        self.llm = GeminiAuditor(config, self.store)
        self.pipeline = AuditPipeline(
            config=config,
            store=self.store,
            fetcher=self.fetcher,
            elvebredd=self.elvebredd,
            llm=self.llm,
        )

        self._wake_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._maintenance_task: asyncio.Task[None] | None = None
        self._waiters: dict[int, asyncio.Future[_QueuedJobOutcome]] = {}
        self._auth_alert_sent: bool = False
        self._last_seen_auth_mtime: float | None = self._read_auth_mtime()
        self._temp_dir = Path(tempfile.gettempdir()) / "giveaway_ticket_auditor_html"
        self._temp_dir.mkdir(parents=True, exist_ok=True)

        self._register_commands()

    def _read_auth_mtime(self) -> float | None:
        try:
            if self.config.tickettool_auth_state.exists():
                return self.config.tickettool_auth_state.stat().st_mtime
        except OSError:
            pass
        return None

    async def setup_hook(self) -> None:
        self.store.initialize()
        recovered = self.store.recover_interrupted_jobs()
        if recovered:
            logger.info("Recovered %d interrupted queue job(s) back to pending.", recovered)

        # If auth state exists, also unstick any auth_blocked jobs from a previous run
        if self.config.tickettool_auth_state.exists():
            requeued = self.store.requeue_auth_blocked_jobs()
            if requeued:
                logger.info("Re-queued %d auth_blocked job(s).", requeued)

        # Sync commands only when command signatures changed (or FORCE_SYNC_COMMANDS=true)
        cmd_hash = compute_command_tree_hash(self.tree, self.config.private_guild_id)
        saved_hash = self.store.get_meta("command_tree_hash")
        if self.config.force_sync_commands or saved_hash != cmd_hash:
            logger.info("Syncing Discord application commands (hash=%s)...", cmd_hash[:12])
            await self.tree.sync()
            if self.config.private_guild_id > 0:
                guild_obj = discord.Object(id=self.config.private_guild_id)
                self.tree.copy_global_to(guild=guild_obj)
                await self.tree.sync(guild=guild_obj)
            self.store.set_meta("command_tree_hash", cmd_hash)
        else:
            logger.info(
                "Discord application commands unchanged (hash=%s); skipping sync.",
                cmd_hash[:12],
            )

        self._worker_task = asyncio.create_task(self._queue_worker_loop(), name="audit-queue-worker")
        self._maintenance_task = asyncio.create_task(
            self._maintenance_loop(), name="bot-maintenance-loop"
        )
        self._wake_event.set()
        logger.info("TicketAuditorBot setup complete.")

    async def close(self) -> None:
        for task in (self._maintenance_task, self._worker_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        try:
            if self.config.healthcheck_file.exists():
                self.config.healthcheck_file.unlink()
        except OSError:
            pass
        await self.browser_manager.close()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Logged into Discord as %s (ID: %s)", self.user, getattr(self.user, "id", "?"))

    # --- Helpers ---

    def _is_allowed(self, user_id: int) -> bool:
        return self.config.is_user_allowed(user_id)

    async def _get_log_channel(self) -> discord.abc.Messageable | None:
        ch = self.get_channel(self.config.audit_log_channel_id)
        if ch is None:
            try:
                ch = await self.fetch_channel(self.config.audit_log_channel_id)
            except Exception as exc:
                logger.error("Could not fetch AUDIT_LOG_CHANNEL_ID=%s: %s", self.config.audit_log_channel_id, exc)
                return None
        return ch if isinstance(ch, discord.abc.Messageable) else None

    async def _post_audit_to_log_channel(self, result: AuditRunResult) -> tuple[int | None, int | None, str | None]:
        """Post color-coded embed to #audit-logs and auto-create a thread on FAIL / MINOR_FAIL / UNCLEAR."""
        channel = await self._get_log_channel()
        if channel is None:
            return None, None, None

        embed = build_summary_embed(result)
        msg = await channel.send(embed=embed)
        thread_id: int | None = None

        overall = str(result.record["verdict"]["overall"])
        if overall in {"FAIL", "MINOR_FAIL", "UNCLEAR"} and hasattr(msg, "create_thread"):
            slug = result.record["ticket"].get("slug") or result.channel_id
            thread_name = f"{overall} — {slug}"[:95]
            try:
                thread = await msg.create_thread(name=thread_name, auto_archive_duration=1440)
                thread_id = thread.id
                for chunk in build_flagged_thread_messages(result):
                    await thread.send(chunk)
            except Exception as exc:
                logger.warning("Could not create thread for flagged ticket %s: %s", result.channel_id, exc)

        self.store.update_audit_discord_refs(
            result.channel_id,
            discord_message_id=msg.id,
            discord_thread_id=thread_id,
        )
        return msg.id, thread_id, getattr(msg, "jump_url", None)

    async def _enqueue_and_track(
        self,
        *,
        source: ExtractedTicketSource,
        trigger: str,
        requested_by: int,
        force: bool = False,
        wait_for_result: bool = False,
    ) -> tuple[int, asyncio.Future[_QueuedJobOutcome] | None]:
        html_path_str: str | None = None
        if source.html_attachment is not None:
            local_file = self._temp_dir / f"{source.channel_id}.html"
            await source.html_attachment.save(local_file)
            html_path_str = str(local_file)

        job_id = self.store.enqueue_job(
            channel_id=source.channel_id,
            url=source.url,
            source_trigger=trigger,
            requested_by=requested_by,
            html_path=html_path_str,
            force=force,
        )
        fut: asyncio.Future[_QueuedJobOutcome] | None = None
        if wait_for_result:
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self._waiters[job_id] = fut

        self._wake_event.set()
        return job_id, fut

    async def _queue_worker_loop(self) -> None:
        """Sequentially process queued ticket jobs respecting Playwright + Gemini rate limits."""
        while True:
            job = self.store.claim_next_pending_job()
            if job is None:
                self._wake_event.clear()
                await self._wake_event.wait()
                continue

            job_id = int(job["id"])
            channel_id = str(job["channel_id"])
            url = str(job["url"])
            html_path = Path(job["html_path"]) if job.get("html_path") else None
            outcome = _QueuedJobOutcome()

            try:
                result = await self.pipeline.run_ticket(url=url, html_path=html_path)
                _, _, jump_url = await self._post_audit_to_log_channel(result)
                self.store.mark_job_done(job_id)
                self._auth_alert_sent = False
                outcome = _QueuedJobOutcome(result=result, log_jump_url=jump_url)
            except TicketToolAuthExpiredError as exc:
                logger.error("Auth expired while auditing %s: %s", channel_id, exc)
                self.store.mark_job_auth_blocked(job_id, str(exc))
                self._last_seen_auth_mtime = self._read_auth_mtime()
                outcome = _QueuedJobOutcome(error=str(exc), auth_expired=True)
                if not self._auth_alert_sent:
                    self._auth_alert_sent = True
                    ch = await self._get_log_channel()
                    if ch is not None:
                        await ch.send(
                            "🔐 **Ticket Tool session expired!** Scraping is paused and queued jobs are saved safely.\n"
                            "Refresh cookies from your PC using `scripts/push-auth.ps1` (or run `python -m bot.auth_login` locally) — "
                            "the bot will automatically detect the new file and resume paused jobs."
                        )
            except DailyQuotaExceededError as exc:
                logger.warning("Gemini daily quota hit on %s: %s", channel_id, exc)
                self.store.mark_job_failed(job_id, str(exc))
                outcome = _QueuedJobOutcome(error=str(exc))
                ch = await self._get_log_channel()
                if ch is not None:
                    await ch.send(f"⏳ **Gemini Free Tier daily cap reached:** {exc}")
            except Exception as exc:
                logger.exception("Failed auditing ticket %s (%s)", channel_id, url)
                self.store.mark_job_failed(job_id, str(exc))
                outcome = _QueuedJobOutcome(error=f"{type(exc).__name__}: {exc}")
                ch = await self._get_log_channel()
                if ch is not None:
                    await ch.send(f"❌ **Audit failed** for `{channel_id}` (<{url}>):\n```{str(exc)[:500]}```")
            finally:
                if html_path is not None and html_path.exists():
                    try:
                        html_path.unlink()
                    except OSError:
                        pass
                waiter = self._waiters.pop(job_id, None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(outcome)

    # --- 24/7 Maintenance Loop (Heartbeat, Idle Browser, Auth Auto-Resume, Backups) ---

    def write_heartbeat(self, *, now_ts: float | None = None) -> bool:
        """Write a fresh Unix timestamp to `healthcheck_file` for Docker HEALTHCHECK."""
        worker_alive = self._worker_task is not None and not self._worker_task.done()
        if not (self.is_ready() and not self.is_closed() and worker_alive):
            return False
        ts = time.time() if now_ts is None else now_ts
        try:
            hc_path = self.config.healthcheck_file
            hc_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = hc_path.with_name(f".{hc_path.name}.tmp")
            tmp_path.write_text(f"{ts:.3f}\n", encoding="utf-8")
            tmp_path.replace(hc_path)
            return True
        except OSError as exc:
            logger.warning("Failed to write heartbeat file %s: %s", self.config.healthcheck_file, exc)
            return False

    async def check_auth_file_refresh(self) -> int:
        """Auto-detect updated `tickettool-auth.json` on disk and resume paused `auth_blocked` jobs."""
        current_mtime = self._read_auth_mtime()
        if current_mtime is None:
            return 0
        if self._last_seen_auth_mtime is not None and current_mtime <= self._last_seen_auth_mtime:
            return 0

        auth_info = inspect_auth_state(self.config.tickettool_auth_state)
        if not auth_info.get("exists") or auth_info.get("tickettool_cookies", 0) <= 0:
            return 0
        if auth_info.get("is_expired"):
            return 0

        self._last_seen_auth_mtime = current_mtime
        requeued = self.store.requeue_auth_blocked_jobs()
        if requeued > 0 or self._auth_alert_sent:
            self._auth_alert_sent = False
            self._wake_event.set()
            logger.info(
                "Detected refreshed Ticket Tool cookies (mtime=%s); re-queued %d auth_blocked job(s).",
                current_mtime,
                requeued,
            )
            ch = await self._get_log_channel()
            if ch is not None:
                if requeued > 0:
                    await ch.send(
                        f"✅ **Fresh Ticket Tool cookies detected!** Automatically resuming **{requeued}** paused job(s)."
                    )
                else:
                    await ch.send(
                        "✅ **Fresh Ticket Tool cookies detected!** Session restored and ready for new audits."
                    )
        return requeued

    async def check_cookie_expiry_warning(self, *, now: datetime | None = None) -> bool:
        """Post at most one daily proactive alert in `#audit-logs` if cookies expire within warn window."""
        warn_hours = self.config.cookie_expiry_warn_hours
        if warn_hours <= 0:
            return False

        ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        today_utc = ref_now.strftime("%Y-%m-%d")
        if self.store.get_meta("last_cookie_warning_date_utc") == today_utc:
            return False

        auth_info = inspect_auth_state(self.config.tickettool_auth_state, now=ref_now)
        hours = auth_info.get("hours_until_expiry")
        if not auth_info.get("exists") or hours is None:
            return False

        if 0 < hours <= warn_hours:
            ch = await self._get_log_channel()
            if ch is not None:
                await ch.send(
                    f"⚠️ **Ticket Tool cookies expiring soon!** Earliest cookie expires in **{hours:.1f}h** "
                    f"(`{auth_info.get('earliest_expiry_at')}`).\n"
                    "Run `scripts/push-auth.ps1` from your PC to refresh before scraping pauses."
                )
            self.store.set_meta("last_cookie_warning_date_utc", today_utc, now=ref_now)
            return True
        return False

    async def run_daily_backup_if_due(self, *, now: datetime | None = None) -> Path | None:
        """Create one online SQLite backup per UTC day with retention pruning."""
        if self.config.backup_retention_days <= 0:
            return None
        ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        today_utc = ref_now.strftime("%Y-%m-%d")
        if self.store.get_meta("last_backup_date_utc") == today_utc:
            return None

        backup_path = await asyncio.to_thread(
            self.store.create_backup,
            self.config.backups_dir,
            retention_days=self.config.backup_retention_days,
            now=ref_now,
        )
        logger.info("Created daily SQLite backup: %s", backup_path)
        return backup_path

    async def _maintenance_loop(self) -> None:
        """Periodic 30s background loop for 24/7 health, memory hygiene, auth watching, and backups."""
        while True:
            try:
                self.write_heartbeat()
            except Exception as exc:
                logger.warning("Maintenance heartbeat error: %s", exc)

            try:
                await self.browser_manager.close_if_idle()
            except Exception as exc:
                logger.warning("Maintenance idle-browser check error: %s", exc)

            try:
                await self.check_auth_file_refresh()
            except Exception as exc:
                logger.warning("Maintenance auth-refresh check error: %s", exc)

            try:
                await self.check_cookie_expiry_warning()
            except Exception as exc:
                logger.warning("Maintenance cookie-expiry check error: %s", exc)

            try:
                await self.run_daily_backup_if_due()
            except Exception as exc:
                logger.warning("Maintenance daily backup error: %s", exc)

            await asyncio.sleep(30.0)

    # --- #queue Auto-Watcher ---

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if self.config.queue_channel_id <= 0 or message.channel.id != self.config.queue_channel_id:
            return
        if not self._is_allowed(message.author.id):
            return

        sources = extract_ticket_sources_from_message(message)
        if not sources:
            return

        pending: list[ExtractedTicketSource] = []
        skipped: list[str] = []
        for src in sources:
            existing = self.store.is_audited(src.channel_id)
            if existing:
                skipped.append(f"`{src.channel_id}` ({existing.get('verdict', '?')})")
            else:
                pending.append(src)

        if not pending:
            await message.add_reaction("⏭️")
            await message.reply(
                f"All {len(skipped)} ticket(s) already audited: " + ", ".join(skipped[:10]),
                mention_author=False,
            )
            return

        await message.add_reaction("⏳")
        futures: list[asyncio.Future[_QueuedJobOutcome]] = []
        for src in pending:
            _, fut = await self._enqueue_and_track(
                source=src,
                trigger="queue_channel",
                requested_by=message.author.id,
                force=False,
                wait_for_result=True,
            )
            if fut is not None:
                futures.append(fut)

        if skipped:
            await message.reply(
                f"Queued **{len(pending)}** ticket(s); skipped **{len(skipped)}** already audited.",
                mention_author=False,
            )

        # Track batch completion asynchronously without blocking on_message
        asyncio.create_task(self._finalize_queue_message(message, futures))

    async def _finalize_queue_message(
        self,
        message: discord.Message,
        futures: list[asyncio.Future[_QueuedJobOutcome]],
    ) -> None:
        outcomes = await asyncio.gather(*futures, return_exceptions=True)
        verdicts: list[str] = []
        had_error = False
        for out in outcomes:
            if isinstance(out, Exception) or (isinstance(out, _QueuedJobOutcome) and out.error):
                had_error = True
            elif isinstance(out, _QueuedJobOutcome) and out.result is not None:
                verdicts.append(str(out.result.record["verdict"]["overall"]))

        try:
            await message.remove_reaction("⏳", self.user)  # type: ignore[arg-type]
        except Exception:
            pass

        if had_error or "FAIL" in verdicts:
            emoji = "❌"
        elif "MINOR_FAIL" in verdicts or "UNCLEAR" in verdicts:
            emoji = "⚠️"
        else:
            emoji = "✅"
        try:
            await message.add_reaction(emoji)
        except Exception:
            pass

    # --- App Commands (User-Installable + Guild) ---

    def _register_commands(self) -> None:
        @self.tree.context_menu(name="Audit Ticket")
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def audit_ticket_context(
            interaction: discord.Interaction,
            message: discord.Message,
        ) -> None:
            if not self._is_allowed(interaction.user.id):
                await interaction.response.send_message(
                    "⛔ You are not authorized to run this auditor.", ephemeral=True
                )
                return

            sources = extract_ticket_sources_from_message(message)
            if not sources:
                await interaction.response.send_message(
                    "No `tickettool.xyz` URL, transcript button, or `.html` attachment found on that message.",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            src = sources[0]

            existing = self.store.is_audited(src.channel_id)
            if existing:
                await interaction.followup.send(
                    f"⏭️ Ticket `{src.channel_id}` was already audited as **{existing.get('verdict')}** "
                    f"at `{existing.get('audited_at')}`.\nUse `/audit url:{src.url} force:True` to re-audit.",
                    ephemeral=True,
                )
                return

            _, fut = await self._enqueue_and_track(
                source=src,
                trigger="user_app_context_menu",
                requested_by=interaction.user.id,
                force=False,
                wait_for_result=True,
            )
            assert fut is not None
            try:
                outcome = await asyncio.wait_for(asyncio.shield(fut), timeout=120.0)
            except asyncio.TimeoutError:
                await interaction.followup.send(
                    f"⏳ Ticket `{src.channel_id}` is still processing in the queue — full embed will post in your private `#audit-logs` channel shortly.",
                    ephemeral=True,
                )
                return

            if outcome.error:
                await interaction.followup.send(
                    f"❌ Audit error for `{src.channel_id}`:\n```{outcome.error[:500]}```",
                    ephemeral=True,
                )
            elif outcome.result is not None:
                await interaction.followup.send(
                    build_ephemeral_summary(outcome.result, log_jump_url=outcome.log_jump_url),
                    ephemeral=True,
                )

        @self.tree.command(name="audit", description="Audit a single Ticket Tool transcript URL.")
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        @app_commands.describe(
            url="Full https://tickettool.xyz/transcript/v1/... URL",
            force="Re-audit even if this ticket was already audited",
        )
        async def slash_audit(
            interaction: discord.Interaction,
            url: str,
            force: bool = False,
        ) -> None:
            if not self._is_allowed(interaction.user.id):
                await interaction.response.send_message(
                    "⛔ You are not authorized to run this auditor.", ephemeral=True
                )
                return

            urls = extract_urls_from_text(url)
            if not urls:
                await interaction.response.send_message(
                    "Please provide a valid `https://tickettool.xyz/...` URL.", ephemeral=True
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            parsed = audit_tools.parse_ticket_url(urls[0])
            cid = parsed["channel_id"]

            if not force:
                existing = self.store.is_audited(cid)
                if existing:
                    await interaction.followup.send(
                        f"⏭️ Ticket `{cid}` already audited as **{existing.get('verdict')}** (`{existing.get('audited_at')}`). Pass `force:True` to re-audit.",
                        ephemeral=True,
                    )
                    return

            src = ExtractedTicketSource(url=parsed["url"], channel_id=cid)
            _, fut = await self._enqueue_and_track(
                source=src,
                trigger="slash_audit",
                requested_by=interaction.user.id,
                force=force,
                wait_for_result=True,
            )
            assert fut is not None
            try:
                outcome = await asyncio.wait_for(asyncio.shield(fut), timeout=120.0)
            except asyncio.TimeoutError:
                await interaction.followup.send(
                    f"⏳ Ticket `{cid}` queued — result will appear in `#audit-logs` when finished.",
                    ephemeral=True,
                )
                return

            if outcome.error:
                await interaction.followup.send(
                    f"❌ Audit failed for `{cid}`:\n```{outcome.error[:500]}```", ephemeral=True
                )
            elif outcome.result is not None:
                await interaction.followup.send(
                    build_ephemeral_summary(outcome.result, log_jump_url=outcome.log_jump_url),
                    ephemeral=True,
                )

        @self.tree.command(
            name="audit-batch",
            description="Queue multiple Ticket Tool URLs (pasted text and/or a .txt file) and generate a batch report.",
        )
        @app_commands.allowed_installs(guilds=True, users=False)
        @app_commands.describe(
            urls="Space or newline separated tickettool.xyz URLs",
            file="Optional .txt file with one URL per line",
            force="Re-audit tickets even if already audited",
        )
        async def slash_audit_batch(
            interaction: discord.Interaction,
            urls: str | None = None,
            file: discord.Attachment | None = None,
            force: bool = False,
        ) -> None:
            if not self._is_allowed(interaction.user.id):
                await interaction.response.send_message(
                    "⛔ You are not authorized to run this auditor.", ephemeral=True
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            raw_text = urls or ""
            if file is not None:
                data = await file.read()
                raw_text += "\n" + data.decode("utf-8", errors="replace")

            extracted_urls = extract_urls_from_text(raw_text)
            if not extracted_urls:
                await interaction.followup.send(
                    "No valid `tickettool.xyz` URLs found in text or attachment.", ephemeral=True
                )
                return

            pending_sources: list[ExtractedTicketSource] = []
            skipped_ids: list[str] = []
            seen: set[str] = set()
            for u in extracted_urls:
                parsed = audit_tools.parse_ticket_url(u)
                cid = parsed["channel_id"]
                if cid in seen:
                    continue
                seen.add(cid)
                if not force and self.store.is_audited(cid):
                    skipped_ids.append(cid)
                    continue
                pending_sources.append(ExtractedTicketSource(url=parsed["url"], channel_id=cid))

            if not pending_sources:
                await interaction.followup.send(
                    f"⏭️ All **{len(skipped_ids)}** unique URL(s) were already audited.",
                    ephemeral=True,
                )
                return

            futures: list[asyncio.Future[_QueuedJobOutcome]] = []
            for src in pending_sources:
                _, fut = await self._enqueue_and_track(
                    source=src,
                    trigger="slash_audit_batch",
                    requested_by=interaction.user.id,
                    force=force,
                    wait_for_result=True,
                )
                if fut is not None:
                    futures.append(fut)

            await interaction.followup.send(
                f"📥 Queued **{len(pending_sources)}** ticket(s) (skipped **{len(skipped_ids)}** already audited). "
                "Embeds and the batch Markdown report will post to `#audit-logs` as they complete.",
                ephemeral=True,
            )

            asyncio.create_task(self._finalize_batch_report(futures))

        @self.tree.command(
            name="auth-status",
            description="Check Ticket Tool login cookie status, queue backlog, and today's Gemini Free Tier usage.",
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_auth_status(interaction: discord.Interaction) -> None:
            if not self._is_allowed(interaction.user.id):
                await interaction.response.send_message(
                    "⛔ You are not authorized to run this auditor.", ephemeral=True
                )
                return

            auth_info = inspect_auth_state(self.config.tickettool_auth_state)
            requeued = 0
            if auth_info.get("exists") and auth_info.get("tickettool_cookies", 0) > 0:
                requeued = self.store.requeue_auth_blocked_jobs()
                if requeued > 0:
                    self._auth_alert_sent = False
                    self._wake_event.set()

            stats = self.store.get_stats_summary()
            usage = stats["today_api_usage"]
            q_counts = stats["queue_counts"]

            embed = discord.Embed(
                title="Giveaway Auditor — Status & Quota",
                color=(
                    0x2ECC71
                    if auth_info.get("exists") and not auth_info.get("is_expired")
                    else 0xE74C3C
                ),
            )
            auth_str = (
                f"✅ Present (`{auth_info['tickettool_cookies']}` tickettool cookies, "
                f"updated `{auth_info['modified_at']}`, {_format_expiry_hint(auth_info)})"
                if auth_info.get("exists")
                else "❌ Missing — run `scripts/push-auth.ps1` (or `python -m bot.auth_login` locally)"
            )
            embed.add_field(name="Ticket Tool Session", value=auth_str, inline=False)
            embed.add_field(
                name="Gemini Usage Today (UTC)",
                value=(
                    f"**{usage['requests_count']} / {self.config.gemini_rpd_limit}** reqs "
                    f"(`{usage['tokens_in']:,}` in / `{usage['tokens_out']:,}` out)"
                ),
                inline=True,
            )
            last_backup = self.store.get_meta("last_backup_date_utc") or "pending"
            embed.add_field(
                name="Model & Cache",
                value=f"`{self.config.gemini_model}` • **{stats['cached_items']}** cached pets • backup `{last_backup}`",
                inline=True,
            )
            embed.add_field(
                name="Audits & Queue",
                value=(
                    f"Total audited: **{stats['total_audits']}** • "
                    f"Pending: **{q_counts.get('pending', 0)}** • "
                    f"Auth-blocked: **{q_counts.get('auth_blocked', 0)}**"
                    + (f" (re-queued {requeued})" if requeued else "")
                ),
                inline=False,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.command(
            name="price",
            description="Save or update an Adopt Me item's Elvebredd Shark value in the shared cache.",
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        @app_commands.describe(
            item="Exact Adopt Me item name (e.g. 'Frost Dragon', 'Dragonfruit Fox', 'Fly A Pet Potion Forever')",
            shark_value="Elvebredd Shark value (e.g. 1.25 or 335)",
            variant="Normal, N (Neon), or M (Mega)",
            potions="NP, F, R, or FR",
        )
        @app_commands.choices(
            variant=[
                app_commands.Choice(name="Normal", value="Normal"),
                app_commands.Choice(name="Neon (N)", value="N"),
                app_commands.Choice(name="Mega (M)", value="M"),
            ],
            potions=[
                app_commands.Choice(name="No Potion (NP)", value="NP"),
                app_commands.Choice(name="Fly (F)", value="F"),
                app_commands.Choice(name="Ride (R)", value="R"),
                app_commands.Choice(name="Fly Ride (FR)", value="FR"),
            ],
        )
        async def slash_price(
            interaction: discord.Interaction,
            item: str,
            shark_value: float,
            variant: str = "Normal",
            potions: str = "NP",
        ) -> None:
            if not self._is_allowed(interaction.user.id):
                await interaction.response.send_message(
                    "⛔ You are not authorized to run this auditor.", ephemeral=True
                )
                return
            if shark_value < 0:
                await interaction.response.send_message(
                    "Shark value must be >= 0.", ephemeral=True
                )
                return

            self.store.upsert_cached_items(
                [
                    {
                        "item": item.strip(),
                        "variant": variant,
                        "potions": potions,
                        "shark_value": float(shark_value),
                        "notes": f"Cached via Discord /price by {interaction.user.id}",
                    }
                ]
            )
            await interaction.response.send_message(
                f"💾 Cached **{item.strip()}** (`{variant}` `{potions}`) = **{shark_value}** Shark (synced to SQLite + `data/elvebredd-cache.json`).",
                ephemeral=True,
            )

    async def _finalize_batch_report(
        self, futures: list[asyncio.Future[_QueuedJobOutcome]]
    ) -> None:
        outcomes = await asyncio.gather(*futures, return_exceptions=True)
        completed_ids: list[str] = []
        failed_cnt = 0
        for out in outcomes:
            if isinstance(out, _QueuedJobOutcome) and out.result is not None:
                completed_ids.append(out.result.channel_id)
            else:
                failed_cnt += 1

        if not completed_ids:
            return

        report = audit_tools.render_report(
            self.config.audits_dir,
            self.config.reports_dir,
            ticket_ids=completed_ids,
        )
        ch = await self._get_log_channel()
        if ch is not None:
            counts = report["counts"]
            summary_msg = (
                f"📊 **Batch Complete ({len(completed_ids)} audited, {failed_cnt} failed)** — "
                f"`PASS`: {counts.get('PASS', 0)} | `MINOR_FAIL`: {counts.get('MINOR_FAIL', 0)} | "
                f"`FAIL`: {counts.get('FAIL', 0)} | `UNCLEAR`: {counts.get('UNCLEAR', 0)}"
            )
            await ch.send(
                content=summary_msg,
                file=discord.File(report["report_file"]),
            )


async def _run_bot_async(config: BotConfig) -> None:
    bot = TicketAuditorBot(config)
    loop = asyncio.get_running_loop()
    stop_started = False

    def _request_shutdown(sig_name: str) -> None:
        nonlocal stop_started
        if stop_started:
            return
        stop_started = True
        logger.info("Received %s — shutting down TicketAuditorBot gracefully...", sig_name)
        loop.create_task(bot.close())

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except (NotImplementedError, RuntimeError):
            # Windows event loops do not support add_signal_handler; KeyboardInterrupt handles Ctrl+C.
            pass

    async with bot:
        await bot.start(config.discord_bot_token)


def run_bot() -> None:
    config = load_config(require_discord=True, require_gemini=True)
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(_run_bot_async(config))
    except KeyboardInterrupt:
        logger.info("Interrupted — shutdown complete.")

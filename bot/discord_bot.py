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
from bot.dm_command import register_dm_command
from bot.feedback_command import register_feedback_commands
from bot.elvebredd_client import ElvebreddClient, ElvebreddPricePendingError
from bot.embeds import (
    build_ephemeral_summary,
    build_flagged_thread_messages,
    build_summary_embed,
    build_value_embed,
)
from bot.llm_auditor import DailyQuotaExceededError, GeminiAuditor
from bot.pipeline import AuditPipeline, AuditRunResult
from bot.price_bridge import PriceBridgeServer
from bot.restart_command import announce_restart_if_pending, register_restart_command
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
        "sync_mode": "global_only_v2",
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
    price_pending: bool = False
    missing_items: list[dict[str, str]] | None = None


def _format_missing_items_bullets(missing_items: list[dict[str, str]] | None) -> str:
    if not missing_items:
        return "• (unknown item)"
    return "\n".join(
        f"• **{m['item']}** (`{m['variant']}` `{m['potions']}`)"
        for m in missing_items[:12]
    )


class PriceCandidatePickButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pr_pick:(?P<rowid>\d+):(?P<idx>\d+)",
):
    """Persistent 1-click button to pick an Elvebredd candidate and fetch its live Shark value."""

    def __init__(
        self,
        *,
        rowid: int,
        idx: int,
        label: str,
        row: int | None = None,
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label[:80] or f"Option {idx + 1}",
                style=style,
                custom_id=f"pr_pick:{int(rowid)}:{int(idx)}",
                row=row,
            )
        )
        self.rowid = int(rowid)
        self.idx = int(idx)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "PriceCandidatePickButton":
        del interaction
        return cls(
            rowid=int(match.group("rowid")),
            idx=int(match.group("idx")),
            label=item.label or f"Option {int(match.group('idx')) + 1}",
            row=item.row,
            style=item.style or discord.ButtonStyle.primary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        handler = getattr(interaction.client, "_handle_price_pick_button", None)
        if callable(handler):
            await handler(interaction, self.rowid, self.idx)


class PriceRetryButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pr_retry:(?P<rowid>\d+)",
):
    """Persistent 1-click button to retry a failed Elvebredd lookup via Firefox."""

    def __init__(
        self,
        *,
        rowid: int,
        label: str = "Retry Lookup",
        row: int | None = None,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label[:80] or "Retry Lookup",
                style=style,
                custom_id=f"pr_retry:{int(rowid)}",
                emoji="🔄",
                row=row,
            )
        )
        self.rowid = int(rowid)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "PriceRetryButton":
        del interaction
        return cls(
            rowid=int(match.group("rowid")),
            label=item.label or "Retry Lookup",
            row=item.row,
            style=item.style or discord.ButtonStyle.secondary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        handler = getattr(interaction.client, "_handle_price_retry_button", None)
        if callable(handler):
            await handler(interaction, self.rowid)


class PriceCustomNameModal(discord.ui.Modal):
    """Modal prompting the user for an exact Elvebredd catalog item name."""

    def __init__(
        self,
        *,
        rowid: int,
        raw_item: str,
        variant: str,
        potions: str,
    ) -> None:
        super().__init__(title="Enter Exact Elvebredd Name")
        self.rowid = int(rowid)
        label_text = f"Exact name for {raw_item[:22]} ({variant} {potions})"[:45]
        self.item_input: discord.ui.TextInput[PriceCustomNameModal] = discord.ui.TextInput(
            label=label_text,
            placeholder="e.g. Princess Capuchin Monkey",
            required=True,
            max_length=120,
        )
        self.add_item(self.item_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler = getattr(interaction.client, "_handle_price_custom_name_submit", None)
        if callable(handler):
            await handler(interaction, self.rowid, str(self.item_input.value or "").strip())


class PriceCustomNameButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pr_custom:(?P<rowid>\d+)",
):
    """Persistent 1-click button that opens a modal to type the exact Elvebredd item name."""

    def __init__(
        self,
        *,
        rowid: int,
        label: str = "Exact Name",
        row: int | None = None,
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                label=label[:80] or "Exact Name",
                style=style,
                custom_id=f"pr_custom:{int(rowid)}",
                emoji="✏️",
                row=row,
            )
        )
        self.rowid = int(rowid)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "PriceCustomNameButton":
        del interaction
        return cls(
            rowid=int(match.group("rowid")),
            label=item.label or "Exact Name",
            row=item.row,
            style=item.style or discord.ButtonStyle.secondary,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        handler = getattr(interaction.client, "_handle_price_custom_name_button", None)
        if callable(handler):
            await handler(interaction, self.rowid)


def build_failed_price_view(failed_items: list[dict[str, Any]]) -> discord.ui.View | None:
    """Build a persistent Discord view with up to 3 candidates + Exact Name + Retry per row (<=5 buttons)."""
    view = discord.ui.View(timeout=None)
    added = False
    for row_idx, f in enumerate(failed_items[:4]):
        rowid_val = f.get("rowid")
        if rowid_val is None:
            continue
        rowid = int(rowid_val)
        raw_cands = f.get("candidates_json")
        cands: list[str] = []
        if raw_cands:
            try:
                parsed = json.loads(str(raw_cands))
                if isinstance(parsed, list):
                    for c in parsed[:3]:
                        if isinstance(c, dict):
                            cname = str(c.get("name") or c.get("alt") or "").strip()
                            if cname:
                                cands.append(cname)
            except Exception:
                cands = []
        for idx, cname in enumerate(cands):
            view.add_item(
                PriceCandidatePickButton(
                    rowid=rowid,
                    idx=idx,
                    label=cname[:80],
                    row=row_idx,
                )
            )
            added = True
        view.add_item(
            PriceCustomNameButton(
                rowid=rowid,
                label="Exact Name",
                row=row_idx,
            )
        )
        view.add_item(
            PriceRetryButton(
                rowid=rowid,
                label="Retry Lookup",
                row=row_idx,
            )
        )
        added = True
    return view if added else None


class _ValueSuggestionButton(discord.ui.Button["ValueSuggestionView"]):
    """Button on an ephemeral `/value` Did-You-Mean prompt that posts the chosen item's public embed."""

    def __init__(self, *, item_name: str, row: int = 0) -> None:
        self.item_name = item_name
        super().__init__(
            label=item_name[:80],
            style=discord.ButtonStyle.secondary,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        result = view.store.get_item_all_variations(self.item_name)
        for child in view.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if result["status"] != "HIT":
            await interaction.response.edit_message(
                content=f"❓ **{self.item_name}** is no longer in the cache.",
                view=view,
            )
            return
        embed = build_value_embed(
            result,
            variant=view.variant,
            potions=view.potions,
        )
        await interaction.response.edit_message(
            content=f"✅ Showing **{result['item']}**",
            view=view,
        )
        await interaction.followup.send(embed=embed, ephemeral=False)


class ValueSuggestionView(discord.ui.View):
    """Ephemeral clickable suggestion buttons (max 5) shown when `/value` is ambiguous."""

    def __init__(
        self,
        *,
        store: AuditStore,
        suggestions: list[str],
        variant: str | None = None,
        potions: str | None = None,
    ) -> None:
        super().__init__(timeout=120.0)
        self.store = store
        self.variant = variant
        self.potions = potions
        for name in suggestions[:5]:
            cleaned = str(name).strip()
            if cleaned:
                self.add_item(_ValueSuggestionButton(item_name=cleaned, row=0))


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
            persistent_connection=True,
            transcript_tz_id=config.playwright_timezone_id,
            transcript_tz_offset_hours=config.local_timezone_offset_hours,
        )
        self.browser_manager = BrowserManager(config)
        self.fetcher = TicketFetcher(self.browser_manager)
        self.price_bridge: PriceBridgeServer | None = None
        if config.price_bridge_enabled:
            self.price_bridge = PriceBridgeServer(
                store=self.store,
                host=config.price_bridge_host,
                port=config.price_bridge_port,
                token=config.price_bridge_token,
                on_prices_updated=self._on_bridge_prices_updated,
                on_price_permanently_failed=self._on_bridge_prices_failed,
                on_disambiguate_item=self._disambiguate_bridge_item,
                boundary_ttl_hours=config.elvebredd_boundary_ttl_hours,
                stable_ttl_hours=config.elvebredd_stable_ttl_hours,
            )
        self.elvebredd = ElvebreddClient(
            self.store,
            self.browser_manager,
            price_bridge=self.price_bridge,
            bridge_wait_seconds=config.price_bridge_wait_seconds,
            boundary_ttl_hours=config.elvebredd_boundary_ttl_hours,
            stable_ttl_hours=config.elvebredd_stable_ttl_hours,
        )
        self.llm = GeminiAuditor(config, self.store)
        self.pipeline = AuditPipeline(
            config=config,
            store=self.store,
            fetcher=self.fetcher,
            elvebredd=self.elvebredd,
            llm=self.llm,
        )

        self._wake_event = asyncio.Event()
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._maintenance_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._waiters: dict[int, asyncio.Future[_QueuedJobOutcome]] = {}
        self._auth_alert_sent: bool = False
        self._restart_announced: bool = False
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

        # Resume any price_pending jobs whose missing items are already freshly cached
        ready_price_jobs = self.store.requeue_ready_price_pending_jobs(
            ttl_hours=self.config.elvebredd_boundary_ttl_hours,
            stable_ttl_hours=self.config.elvebredd_stable_ttl_hours,
        )
        if ready_price_jobs:
            logger.info("Re-queued %d ready price_pending job(s).", len(ready_price_jobs))

        # Auto-requeue any expired dependencies (e.g. Frost Dragon FR >24h) for paused price_pending jobs
        expired_deps = self.store.requeue_expired_price_pending_dependencies(
            ttl_hours=self.config.elvebredd_boundary_ttl_hours,
            stable_ttl_hours=self.config.elvebredd_stable_ttl_hours,
        )
        if expired_deps:
            logger.info("Re-queued %d expired price_pending dependency item(s).", len(expired_deps))

        if self.price_bridge is not None:
            await self.price_bridge.start()

        self.add_dynamic_items(PriceCandidatePickButton, PriceCustomNameButton, PriceRetryButton)

        # Sync commands globally ONLY (never duplicate onto private_guild_id) and clear stale guild copies
        cmd_hash = compute_command_tree_hash(self.tree, self.config.private_guild_id)
        saved_hash = self.store.get_meta("command_tree_hash")
        if self.config.force_sync_commands or saved_hash != cmd_hash:
            logger.info("Syncing Discord application commands globally (hash=%s)...", cmd_hash[:12])
            await self.tree.sync()
            if self.config.private_guild_id > 0:
                guild_obj = discord.Object(id=self.config.private_guild_id)
                self.tree.clear_commands(guild=guild_obj)
                await self.tree.sync(guild=guild_obj)
                logger.info(
                    "Cleared stale guild-scoped command duplicates for guild %s.",
                    self.config.private_guild_id,
                )
            self.store.set_meta("command_tree_hash", cmd_hash)
        else:
            logger.info(
                "Discord application commands unchanged (hash=%s); skipping sync.",
                cmd_hash[:12],
            )

        worker_count = max(1, int(self.config.queue_concurrency))
        self._worker_tasks = [
            asyncio.create_task(self._queue_worker_loop(), name=f"audit-queue-worker-{i + 1}")
            for i in range(worker_count)
        ]
        self._maintenance_task = asyncio.create_task(
            self._maintenance_loop(), name="bot-maintenance-loop"
        )
        self._wake_event.set()
        logger.info("TicketAuditorBot setup complete (queue_concurrency=%d).", worker_count)

    async def close(self) -> None:
        all_tasks: list[asyncio.Task[None]] = []
        if self._maintenance_task is not None:
            all_tasks.append(self._maintenance_task)
        all_tasks.extend(self._worker_tasks)
        all_tasks.extend(self._bg_tasks)
        for task in all_tasks:
            if not task.done():
                task.cancel()
        for task in all_tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            if self.config.healthcheck_file.exists():
                self.config.healthcheck_file.unlink()
        except OSError:
            pass
        if self.price_bridge is not None:
            await self.price_bridge.stop()
        await self.fetcher.close()
        await self.browser_manager.close()
        self.store.close()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Logged into Discord as %s (ID: %s)", self.user, getattr(self.user, "id", "?"))
        if not self._restart_announced:
            self._restart_announced = True
            try:
                await announce_restart_if_pending(
                    get_meta=self.store.get_meta,
                    delete_meta=self.store.delete_meta,
                    get_log_channel=self._get_log_channel,
                )
            except Exception as exc:
                logger.warning("Failed to announce completed restart: %s", exc)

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

    async def _get_feedback_log_channel(self) -> discord.abc.Messageable | None:
        cid = int(self.config.feedback_log_channel_id or 0)
        if cid <= 0:
            return None
        ch = self.get_channel(cid)
        if ch is None:
            try:
                ch = await self.fetch_channel(cid)
            except Exception as exc:
                logger.error("Could not fetch FEEDBACK_LOG_CHANNEL_ID=%s: %s", cid, exc)
                return None
        return ch if isinstance(ch, discord.abc.Messageable) else None

    def _track_bg_task(self, coro: Any) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _populate_flagged_thread(self, msg: discord.Message, result: AuditRunResult) -> None:
        """Create and populate the flagged-ticket breakdown thread asynchronously."""
        slug = result.record["ticket"].get("slug") or result.channel_id
        overall = str(result.record["verdict"]["overall"])
        thread_name = f"{overall} — {slug}"[:95]
        try:
            thread = await msg.create_thread(name=thread_name, auto_archive_duration=1440)
            for chunk in build_flagged_thread_messages(result):
                await thread.send(chunk)
            self.store.update_audit_discord_refs(
                result.channel_id,
                discord_message_id=msg.id,
                discord_thread_id=thread.id,
            )
        except Exception as exc:
            logger.warning("Could not create thread for flagged ticket %s: %s", result.channel_id, exc)

    async def _post_audit_to_log_channel(self, result: AuditRunResult) -> tuple[int | None, int | None, str | None]:
        """Post color-coded embed to #audit-logs immediately and populate flagged thread in background."""
        channel = await self._get_log_channel()
        if channel is None:
            return None, None, None

        embed = build_summary_embed(result)
        msg = await channel.send(embed=embed)
        self.store.update_audit_discord_refs(
            result.channel_id,
            discord_message_id=msg.id,
            discord_thread_id=None,
        )

        overall = str(result.record["verdict"]["overall"])
        if overall in {"FAIL", "MINOR_FAIL", "UNCLEAR"} and hasattr(msg, "create_thread"):
            self._track_bg_task(self._populate_flagged_thread(msg, result))

        return msg.id, None, getattr(msg, "jump_url", None)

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
        """Process queued ticket jobs concurrently (Playwright stays concurrency=1 via lock)."""
        while True:
            job = self.store.claim_next_pending_job()
            if job is None:
                self._wake_event.clear()
                # Re-check once after clearing to avoid a lost wakeup between claim and clear
                job = self.store.claim_next_pending_job()
                if job is None:
                    await self._wake_event.wait()
                    continue
            else:
                # Keep sibling workers awake if more pending jobs may be waiting
                self._wake_event.set()

            job_id = int(job["id"])
            channel_id = str(job["channel_id"])
            url = str(job["url"])
            html_path = Path(job["html_path"]) if job.get("html_path") else None
            outcome = _QueuedJobOutcome()

            keep_html_file = False
            try:
                result = await self.pipeline.run_ticket(url=url, html_path=html_path)
                _, _, jump_url = await self._post_audit_to_log_channel(result)
                self.store.mark_job_done(job_id)
                self._auth_alert_sent = False
                outcome = _QueuedJobOutcome(result=result, log_jump_url=jump_url)
            except TicketToolAuthExpiredError as exc:
                keep_html_file = True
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
            except ElvebreddPricePendingError as exc:
                keep_html_file = True
                logger.info("Ticket %s paused waiting for Elvebredd prices: %s", channel_id, exc)
                self.store.mark_job_price_pending(
                    job_id,
                    [m["key"] for m in exc.missing_items],
                    str(exc),
                )
                outcome = _QueuedJobOutcome(
                    price_pending=True,
                    missing_items=exc.missing_items,
                )
                ch = await self._get_log_channel()
                if ch is not None:
                    bridge_hint = (
                        "Your Firefox extension is connected, but it is currently paused."
                        if exc.bridge_connected and not exc.bridge_online
                        else (
                            "Your Firefox extension timed out before finishing all lookups."
                            if exc.bridge_online
                            else "Your Elvebredd Firefox extension is currently offline."
                        )
                    )
                    await ch.send(
                        f"⏸️ **Audit paused for Elvebredd prices** — ticket `{channel_id}` (<{url}>)\n"
                        f"{bridge_hint}\n"
                        f"**Missing Shark value(s):**\n{_format_missing_items_bullets(exc.missing_items)}\n"
                        "Start Firefox with the **Elvebredd Price Bridge** extension connected "
                        "(or run `/price`) — this ticket will **auto-resume** as soon as those prices arrive."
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
                if not keep_html_file and html_path is not None and html_path.exists():
                    try:
                        html_path.unlink()
                    except OSError:
                        pass
                waiter = self._waiters.pop(job_id, None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(outcome)

    async def _on_bridge_prices_updated(
        self,
        resolved_items: list[dict[str, Any]],
        requeued_jobs: list[dict[str, Any]],
    ) -> None:
        if requeued_jobs:
            self._wake_event.set()
            summary = ", ".join(
                f"`{r['item']} ({r['variant']} {r['potions']}) = {r['shark_value']}`"
                for r in resolved_items[:6]
            ) or "catalog sync"
            logger.info(
                "Browser bridge resolved %d price(s); auto-resuming %d ticket(s).",
                len(resolved_items),
                len(requeued_jobs),
            )
            ch = await self._get_log_channel()
            if ch is not None:
                await ch.send(
                    f"🔄 **Elvebredd prices received** ({summary}) — "
                    f"auto-resuming **{len(requeued_jobs)}** paused ticket(s)!"
                )

    async def _disambiguate_bridge_item(
        self,
        *,
        raw_item: str,
        variant: str,
        potions: str,
        candidates: list[dict[str, Any]],
        context_snippet: str = "",
        item_key: str = "",
        source_channel_id: str | None = None,
    ) -> Any:
        """Delegate ambiguous Elvebredd candidate selection to multimodal Layer-2 Gemini disambiguation."""
        proof_images = self.pipeline.get_staged_proof_images(
            item_key, channel_id=source_channel_id
        )
        return await self.llm.disambiguate_item(
            raw_item=raw_item,
            variant=variant,
            potions=potions,
            candidates=candidates,
            context_snippet=context_snippet,
            proof_images=proof_images,
        )

    async def _dispatch_manual_price_requeue(
        self,
        interaction: discord.Interaction,
        row: dict[str, Any],
        target_label: str,
        *,
        action_verb: str,
        disable_rowid: int | None = None,
    ) -> None:
        pushed = 0
        bridge_ready = False
        if self.price_bridge is not None:
            pushed = await self.price_bridge.push_pending_jobs()
            bridge_ready = self.price_bridge.is_ready_for_lookups

        if pushed > 0 or bridge_ready:
            msg = (
                f"🔄 {action_verb} **{target_label}** for `{row['item']}` "
                f"(`{row['variant']}` `{row['potions']}`) — fetching live Shark value via Firefox..."
            )
        else:
            msg = (
                f"📥 Saved **{target_label}** for `{row['item']}` "
                f"(`{row['variant']}` `{row['potions']}`) — Firefox extension is offline, "
                "so it will auto-fetch & resume as soon as Firefox reconnects."
            )

        edited = False
        if disable_rowid is not None and getattr(interaction, "message", None) is not None:
            try:
                view = discord.ui.View.from_message(interaction.message)
                target_prefixes = (
                    f"pr_pick:{disable_rowid}:",
                    f"pr_custom:{disable_rowid}",
                    f"pr_retry:{disable_rowid}",
                )
                for child in view.children:
                    cid = getattr(child, "custom_id", "") or ""
                    if cid.startswith(target_prefixes):
                        child.disabled = True  # type: ignore[attr-defined]
                await interaction.response.edit_message(view=view)
                await interaction.followup.send(msg, ephemeral=True)
                edited = True
            except Exception:
                edited = False
        if not edited:
            await interaction.response.send_message(msg, ephemeral=True)

    async def _handle_price_pick_button(
        self,
        interaction: discord.Interaction,
        rowid: int,
        idx: int,
    ) -> None:
        if not self._is_allowed(interaction.user.id):
            await interaction.response.send_message(
                "⛔ You are not authorized to run this auditor.", ephemeral=True
            )
            return
        row = self.store.get_price_request_by_rowid(rowid)
        if not row:
            await interaction.response.send_message(
                "⚠️ Price request record no longer exists.", ephemeral=True
            )
            return
        raw_cands = row.get("candidates_json")
        cands: list[str] = []
        if raw_cands:
            try:
                parsed = json.loads(str(raw_cands))
                if isinstance(parsed, list):
                    cands = [
                        str(c.get("name") or c.get("alt") or "").strip()
                        for c in parsed[:4]
                        if isinstance(c, dict) and (c.get("name") or c.get("alt"))
                    ]
            except Exception:
                cands = []
        if not (0 <= idx < len(cands)):
            await interaction.response.send_message(
                "⚠️ That candidate option is no longer available.", ephemeral=True
            )
            return
        chosen_name = cands[idx]
        updated = self.store.queue_manual_price_target(
            row["item_key"], resolved_name=chosen_name
        )
        if not updated:
            await interaction.response.send_message(
                "⚠️ Failed to re-queue price request.", ephemeral=True
            )
            return
        await self._dispatch_manual_price_requeue(
            interaction,
            updated,
            chosen_name,
            action_verb="Selected",
            disable_rowid=rowid,
        )

    async def _handle_price_custom_name_button(
        self,
        interaction: discord.Interaction,
        rowid: int,
    ) -> None:
        if not self._is_allowed(interaction.user.id):
            await interaction.response.send_message(
                "⛔ You are not authorized to run this auditor.", ephemeral=True
            )
            return
        row = self.store.get_price_request_by_rowid(rowid)
        if not row:
            await interaction.response.send_message(
                "⚠️ Price request record no longer exists.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            PriceCustomNameModal(
                rowid=rowid,
                raw_item=str(row["item"]),
                variant=str(row["variant"]),
                potions=str(row["potions"]),
            )
        )

    async def _handle_price_custom_name_submit(
        self,
        interaction: discord.Interaction,
        rowid: int,
        exact_name: str,
    ) -> None:
        if not self._is_allowed(interaction.user.id):
            await interaction.response.send_message(
                "⛔ You are not authorized to run this auditor.", ephemeral=True
            )
            return
        cleaned = exact_name.strip()
        if not cleaned:
            await interaction.response.send_message(
                "⚠️ Please enter a non-empty Elvebredd item name.", ephemeral=True
            )
            return
        row = self.store.get_price_request_by_rowid(rowid)
        if not row:
            await interaction.response.send_message(
                "⚠️ Price request record no longer exists.", ephemeral=True
            )
            return
        updated = self.store.queue_manual_price_target(
            row["item_key"], resolved_name=cleaned
        )
        if not updated:
            await interaction.response.send_message(
                "⚠️ Failed to re-queue price request.", ephemeral=True
            )
            return
        await self._dispatch_manual_price_requeue(
            interaction,
            updated,
            cleaned,
            action_verb="Set exact name",
            disable_rowid=None,
        )

    async def _handle_price_retry_button(
        self,
        interaction: discord.Interaction,
        rowid: int,
    ) -> None:
        if not self._is_allowed(interaction.user.id):
            await interaction.response.send_message(
                "⛔ You are not authorized to run this auditor.", ephemeral=True
            )
            return
        row = self.store.get_price_request_by_rowid(rowid)
        if not row:
            await interaction.response.send_message(
                "⚠️ Price request record no longer exists.", ephemeral=True
            )
            return
        updated = self.store.queue_manual_price_target(
            row["item_key"], reset_only=True
        )
        if not updated:
            await interaction.response.send_message(
                "⚠️ Failed to re-queue price request.", ephemeral=True
            )
            return
        target_label = str(updated.get("resolved_name") or updated["item"]).strip()
        await self._dispatch_manual_price_requeue(
            interaction,
            updated,
            target_label,
            action_verb="Retrying",
            disable_rowid=None,
        )

    async def _on_bridge_prices_failed(self, failed_items: list[dict[str, Any]]) -> None:
        if not failed_items:
            return
        lines: list[str] = []
        for f in failed_items[:8]:
            line = f"• **{f['item']}** (`{f['variant']}` `{f['potions']}`): `{f.get('last_error') or 'not found'}`"
            raw_cands = f.get("candidates_json")
            if raw_cands:
                try:
                    cands = json.loads(str(raw_cands))
                    if isinstance(cands, list) and cands:
                        names = [
                            str(c.get("name") or c.get("alt") or "").strip()
                            for c in cands[:5]
                            if isinstance(c, dict) and (c.get("name") or c.get("alt"))
                        ]
                        if names:
                            line += "\n  Closest on Elvebredd: " + ", ".join(f"`{n}`" for n in names)
                except Exception:
                    pass
            lines.append(line)
        view = build_failed_price_view(failed_items)
        msg_text = (
            "⚠️ **Browser bridge couldn't look up item(s) on Elvebredd after retries:**\n"
            + "\n".join(lines)
            + "\nClick a button below to fetch via Firefox & auto-resume (or use `/price` manually if none match)."
        )
        ch = await self._get_log_channel()
        if ch is not None:
            if view is not None:
                try:
                    await ch.send(msg_text, view=view)
                except TypeError:
                    await ch.send(msg_text)
            else:
                await ch.send(msg_text)

    # --- 24/7 Maintenance Loop (Heartbeat, Idle Browser, Auth Auto-Resume, Backups) ---

    def write_heartbeat(self, *, now_ts: float | None = None) -> bool:
        """Write a fresh Unix timestamp to `healthcheck_file` for Docker HEALTHCHECK."""
        worker_alive = any(not t.done() for t in self._worker_tasks)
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
        had_price_pending = False
        for out in outcomes:
            if isinstance(out, Exception) or (isinstance(out, _QueuedJobOutcome) and out.error):
                had_error = True
            elif isinstance(out, _QueuedJobOutcome) and out.price_pending:
                had_price_pending = True
            elif isinstance(out, _QueuedJobOutcome) and out.result is not None:
                verdicts.append(str(out.result.record["verdict"]["overall"]))

        try:
            await message.remove_reaction("⏳", self.user)  # type: ignore[arg-type]
        except Exception:
            pass

        if had_error or "FAIL" in verdicts:
            emoji = "❌"
        elif had_price_pending:
            emoji = "⏸️"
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

            if outcome.price_pending:
                await interaction.followup.send(
                    f"⏸️ Ticket `{src.channel_id}` is paused waiting for Elvebredd prices:\n"
                    f"{_format_missing_items_bullets(outcome.missing_items)}\n"
                    "Start Firefox with the **Elvebredd Price Bridge** extension connected (or run `/price`) — "
                    "it will auto-resume and post the full embed to `#audit-logs`.",
                    ephemeral=True,
                )
            elif outcome.error:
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

            if outcome.price_pending:
                await interaction.followup.send(
                    f"⏸️ Ticket `{cid}` is paused waiting for Elvebredd prices:\n"
                    f"{_format_missing_items_bullets(outcome.missing_items)}\n"
                    "Start Firefox with the **Elvebredd Price Bridge** extension connected (or run `/price`) — "
                    "it will auto-resume and post to `#audit-logs`.",
                    ephemeral=True,
                )
            elif outcome.error:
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
            if self.price_bridge is not None:
                bstatus = self.price_bridge.get_status_dict()
                transport = bstatus.get("transport", "none")
                if bstatus["ready_for_lookups"] and transport == "websocket":
                    tab_note = "tab open" if bstatus["tab_ready"] else "auto-tab ready"
                    bridge_str = f"🟢 Connected via WebSocket ({tab_note})"
                elif bstatus["ready_for_lookups"]:
                    bridge_str = f"🟢 Ready (Elvebredd tab open, ping `{bstatus['last_seen_seconds_ago']}s` ago)"
                elif bstatus["connected"] and bstatus["paused"]:
                    bridge_str = "⏸️ Connected via Firefox (paused)"
                elif bstatus["connected"]:
                    bridge_str = f"🟡 Connected (Elvebredd tab closed, ping `{bstatus['last_seen_seconds_ago']}s` ago)"
                else:
                    last_txt = (
                        f"last seen `{bstatus['last_seen_at']}`"
                        if bstatus["last_seen_at"]
                        else "never connected"
                    )
                    bridge_str = f"🔴 Offline ({last_txt})"
                bridge_str += f" • Pending lookups: **{bstatus['pending_price_count']}**"
                if bstatus.get("catalog_version"):
                    cat_cnt = bstatus.get("catalog_count")
                    cat_txt = f"v{bstatus['catalog_version']}" + (f" ({cat_cnt:,} items)" if cat_cnt else "")
                    bridge_str += f" • Catalog: `{cat_txt}`"
            else:
                bridge_str = "⚪ Disabled (`PRICE_BRIDGE_ENABLED=false`)"
            embed.add_field(name="Elvebredd Price Bridge", value=bridge_str, inline=False)
            embed.add_field(
                name="Audits & Queue",
                value=(
                    f"Total audited: **{stats['total_audits']}** • "
                    f"Pending: **{q_counts.get('pending', 0)}** • "
                    f"Price-pending: **{q_counts.get('price_pending', 0)}** • "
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
            if self.price_bridge is not None:
                self.price_bridge.notify_cache_updated()
            resumed = self.store.requeue_ready_price_pending_jobs(
                ttl_hours=self.config.elvebredd_boundary_ttl_hours,
                stable_ttl_hours=self.config.elvebredd_stable_ttl_hours,
            )
            if resumed:
                self._wake_event.set()
            resumed_note = (
                f"\n🔄 Auto-resumed **{len(resumed)}** paused ticket(s)!"
                if resumed
                else ""
            )
            await interaction.response.send_message(
                f"💾 Cached **{item.strip()}** (`{variant}` `{potions}`) = **{shark_value}** Shark "
                f"(synced to SQLite + `data/elvebredd-cache.json`).{resumed_note}",
                ephemeral=True,
            )

        @self.tree.command(
            name="value",
            description="Look up Elvebredd Shark & Frost values for any Adopt Me item.",
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        @app_commands.describe(
            item="Adopt Me pet or item name (e.g. 'Unicorn', 'Shadow Dragon', 'ssbd', 'ride pot')",
            variant="Optional: highlight Normal, Neon (N), or Mega (M)",
            potions="Optional: highlight No Potion (NP), Fly (F), Ride (R), or Fly Ride (FR)",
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
        async def slash_value(
            interaction: discord.Interaction,
            item: str,
            variant: str | None = None,
            potions: str | None = None,
        ) -> None:
            query = item.strip()
            result = self.store.get_item_all_variations(query)
            if result["status"] == "HIT":
                embed = build_value_embed(result, variant=variant, potions=potions)
                await interaction.response.send_message(embed=embed, ephemeral=False)
                return

            suggestions: list[str] = list(result.get("suggestions") or [])
            if suggestions:
                view = ValueSuggestionView(
                    store=self.store,
                    suggestions=suggestions,
                    variant=variant,
                    potions=potions,
                )
                await interaction.response.send_message(
                    f"❓ Couldn't find an exact match for **{query}** — did you mean one of these?",
                    view=view,
                    ephemeral=True,
                )
                return

            if not self.store.list_all_cached_item_names():
                await interaction.response.send_message(
                    "ℹ️ The Elvebredd catalog hasn't been synced yet. Click **Sync All** in the Firefox extension first.",
                    ephemeral=True,
                )
                return

            await interaction.response.send_message(
                f"❓ No cached Elvebredd item matched **{query}**.",
                ephemeral=True,
            )

        @slash_value.autocomplete("item")
        async def slash_value_autocomplete(
            _interaction: discord.Interaction,
            current: str,
        ) -> list[app_commands.Choice[str]]:
            matches = self.store.search_cached_item_names(current, limit=25)
            return [app_commands.Choice(name=m[:100], value=m[:100]) for m in matches]

        register_dm_command(self.tree)
        register_restart_command(
            self.tree,
            is_allowed=self._is_allowed,
            get_log_channel=self._get_log_channel,
            set_meta=self.store.set_meta,
        )
        register_feedback_commands(
            self.tree,
            store=self.store,
            config=self.config,
            llm=self.llm,
            is_allowed=self._is_allowed,
            get_feedback_log_channel=self._get_feedback_log_channel,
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

"""Unit and integration tests for Stage 2 Discord bot components."""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from bot.auth_login import inspect_auth_state
from bot.browser_manager import BrowserManager
from bot.config import BotConfig
from bot.discord_bot import (
    TicketAuditorBot,
    compute_command_tree_hash,
    extract_ticket_sources_from_message,
    extract_urls_from_text,
)
from bot.embeds import (
    build_ephemeral_summary,
    build_flagged_thread_messages,
    build_summary_embed,
)
from bot.llm_auditor import (
    CloseoutExtract,
    DailyQuotaExceededError,
    DonorExtract,
    EvidenceQuote,
    FormDetailsExtract,
    GeminiRateLimiter,
    HoldProofExtract,
    ImageCheckExtract,
    LLMCallResult,
    ObservedItemExtract,
    PayoutItemExtract,
    QualitativeRuleResult,
    StaffResponseGapExtract,
    TicketAIExtraction,
    WinnerPayoutExtract,
)
from bot.pipeline import AuditPipeline
from bot.storage import AuditStore
from bot.ticket_fetcher import DownloadedAttachment, FetchedTranscript
from bot.transcript_parser import parse_transcript
from scripts import audit_tools

SAMPLE_URL = (
    "https://tickettool.xyz/transcript/v1/1491267538418663434/1589999999999999999/"
    "transcript-demo.html/aaaa1111/bbbb2222/cccc3333"
)

SAMPLE_HTML = """<!DOCTYPE html>
<html>
<body>
  <div class="chatlog">
    <div class="chatlog__message-group">
      <span class="chatlog__author-name">Carl-bot</span>
      <span class="chatlog__bot-tag">BOT</span>
      <span class="chatlog__timestamp">Dec 18, 2026 10:00 AM</span>
      <div class="chatlog__message">
        <div class="chatlog__embed">
          Giveaway Form
          Roles: @Level 25, @Booster
        </div>
      </div>
    </div>
    <div class="chatlog__message-group">
      <span class="chatlog__author-name">donor_user</span>
      <span class="chatlog__timestamp">Dec 18, 2026 10:02 AM</span>
      <div class="chatlog__message">
        <span class="chatlog__edited-timestamp">(edited)</span>
        <div class="chatlog__content"><div class="markdown">Regular Giveaway
Prize: NR Wild Boar
Winners: 1
Duration: 2 days
Claim time: 1 day
Requirements: None</div></div>
        <img src="https://cdn.discordapp.com/attachments/1/2/inv.png" />
        <img src="https://cdn.discordapp.com/attachments/1/2/expired.png" />
      </div>
    </div>
    <div class="chatlog__message-group">
      <span class="chatlog__author-name">staff_mod</span>
      <span class="chatlog__timestamp">Dec 18, 2026 10:15 AM</span>
      <div class="chatlog__message">
        <div class="chatlog__content"><div class="markdown">Started here: https://discord.com/channels/1128017896648491068/1131276440839659580/1589999999999990001</div></div>
      </div>
    </div>
    <div class="chatlog__message-group">
      <span class="chatlog__author-name">staff_mod</span>
      <span class="chatlog__timestamp">Dec 18, 2026 12:00 PM</span>
      <div class="chatlog__message">
        <div class="chatlog__content"><div class="markdown">Proofs posted: https://discord.com/channels/1128017896648491068/1131385166238072883/1589999999999990002 Anything else?</div></div>
      </div>
    </div>
    <div class="chatlog__message-group">
      <span class="chatlog__author-name">donor_user</span>
      <span class="chatlog__timestamp">Dec 18, 2026 12:05 PM</span>
      <div class="chatlog__message">
        <div class="chatlog__content"><div class="markdown">Nope tysm!</div></div>
      </div>
    </div>
    <div class="chatlog__message-group">
      <span class="chatlog__author-name">Ticket Tool</span>
      <span class="chatlog__bot-tag">BOT</span>
      <span class="chatlog__timestamp">Dec 18, 2026 12:06 PM</span>
      <div class="chatlog__message">
        <div class="chatlog__embed">Ticket Closed</div>
      </div>
    </div>
  </div>
</body>
</html>
"""


def _make_png_bytes(width: int = 1600, height: int = 900) -> bytes:
    img = Image.new("RGB", (width, height), color=(40, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_test_config(tmp_root: Path) -> BotConfig:
    return BotConfig(
        project_root=tmp_root,
        discord_bot_token="test-token",
        private_guild_id=123,
        audit_log_channel_id=456,
        queue_channel_id=789,
        allowed_user_ids=frozenset({42}),
        gemini_api_key="test-key",
        gemini_model="gemini-2.5-flash",
        gemini_rpm_limit=10,
        gemini_rpd_limit=250,
        gemini_escalation_model=None,
        enable_context_cache=False,
        tickettool_auth_state=tmp_root / "secrets" / "tickettool-auth.json",
        playwright_headless=True,
        tickettool_cooldown_seconds=0.0,
        elvebredd_cooldown_seconds=0.0,
        sqlite_db_path=tmp_root / "data" / "auditor.db",
        local_timezone_offset_hours=0.0,
        log_level="WARNING",
    )


class TestAuditStorage(unittest.TestCase):
    def test_stage1_sync_cache_and_queue_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            data_dir.mkdir(parents=True, exist_ok=True)

            # Seed Stage 1 JSON files
            audit_tools.atomic_write_json(
                data_dir / "audit-index.json",
                {
                    "schema_version": "1.0.0",
                    "tickets": {
                        "111222333": {
                            "url": "https://tickettool.xyz/transcript/v1/1/111222333/t.html/a/b/c",
                            "slug": "t.html",
                            "verdict": "PASS",
                            "audited_at": "2026-12-18T10:00:00Z",
                            "audit_file": "audits/111222333.json",
                        }
                    },
                },
            )
            audit_tools.cache_set_batch(
                data_dir / "elvebredd-cache.json",
                [{"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 335.0}],
                now=datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc),
            )

            store = AuditStore(
                db_path=data_dir / "auditor.db",
                audit_index_path=data_dir / "audit-index.json",
                elvebredd_cache_path=data_dir / "elvebredd-cache.json",
            )
            store.initialize()

            # Stage 1 audit imported automatically
            existing = store.is_audited("111222333")
            self.assertIsNotNone(existing)
            self.assertEqual(existing["verdict"], "PASS")

            # Stage 1 cache imported + TTL check works
            hit = store.get_cached_item(
                "Frost Dragon",
                "Normal",
                "FR",
                ttl_hours=24,
                now=datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(hit["status"], "HIT")
            self.assertEqual(hit["entry"]["shark_value"], 335.0)

            expired = store.get_cached_item(
                "Frost Dragon",
                "Normal",
                "FR",
                ttl_hours=24,
                now=datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(expired["status"], "EXPIRED")

            # Upsert writes to both SQLite and Stage 1 cache JSON
            store.upsert_cached_items(
                [{"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 7.0}],
                now=datetime(2026, 12, 18, 18, 0, tzinfo=timezone.utc),
            )
            json_hit = audit_tools.cache_get(
                data_dir / "elvebredd-cache.json",
                "Wild Boar",
                "N",
                "R",
                now=datetime(2026, 12, 18, 19, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(json_hit["status"], "HIT")

            # Queue transitions
            jid = store.enqueue_job(
                channel_id="999",
                url=SAMPLE_URL,
                source_trigger="slash_audit",
                requested_by=42,
            )
            claimed = store.claim_next_pending_job()
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["id"], jid)
            self.assertEqual(store.recover_interrupted_jobs(), 1)

            claimed2 = store.claim_next_pending_job()
            self.assertEqual(claimed2["id"], jid)
            store.mark_job_auth_blocked(jid, "expired")
            self.assertEqual(store.requeue_auth_blocked_jobs(), 1)
            claimed3 = store.claim_next_pending_job()
            store.mark_job_done(claimed3["id"])
            self.assertIsNone(store.claim_next_pending_job())

            # Daily API usage
            store.record_api_usage(tokens_in=3000, tokens_out=600)
            usage = store.get_daily_api_usage()
            self.assertEqual(usage["requests_count"], 1)
            self.assertEqual(usage["tokens_in"], 3000)


class TestTranscriptParser(unittest.TestCase):
    def test_parses_chatlog_signals_links_and_images(self) -> None:
        fetched = FetchedTranscript(
            url=SAMPLE_URL,
            channel_id="1589999999999999999",
            bucket_id="1491267538418663434",
            slug="transcript-demo.html",
            html=SAMPLE_HTML,
            source="tickettool_playwright",
            attachments={
                "https://cdn.discordapp.com/attachments/1/2/inv.png": DownloadedAttachment(
                    url="https://cdn.discordapp.com/attachments/1/2/inv.png",
                    filename="inv.png",
                    status="VERIFIED",
                    content_type="image/png",
                    data=_make_png_bytes(1600, 900),
                ),
                "https://cdn.discordapp.com/attachments/1/2/expired.png": DownloadedAttachment(
                    url="https://cdn.discordapp.com/attachments/1/2/expired.png",
                    filename="expired.png",
                    status="EXPIRED_IMAGE",
                    error="HTTP 404",
                ),
            },
        )
        parsed = parse_transcript(fetched)

        self.assertEqual(len(parsed.messages), 6)
        self.assertEqual(parsed.gform2_roles, ["@Level 25", "@Booster"])
        self.assertEqual(parsed.gform2_message_ref, "M1")
        self.assertTrue(parsed.messages[1].is_edited)
        self.assertEqual(len(parsed.launch_links), 1)
        self.assertEqual(parsed.launch_links[0].category, "GIVEAWAY")
        self.assertEqual(len(parsed.proofs_links), 1)
        self.assertEqual(parsed.proofs_links[0].category, "GW_PROOFS")
        self.assertTrue(
            parsed.has_non_bot_message_after(
                parsed.proofs_links[0].message_ref, exclude_authors={"staff_mod"}
            )
        )
        self.assertEqual(parsed.opened_at, "Dec 18, 2026 10:00 AM")
        self.assertEqual(parsed.closed_at, "Dec 18, 2026 12:06 PM")

        # Image resizing & expiry tracking
        self.assertEqual(len(parsed.processed_images), 2)
        live_img = parsed.processed_images[0]
        exp_img = parsed.processed_images[1]
        self.assertEqual(live_img.status, "VERIFIED")
        self.assertEqual(live_img.mime_type, "image/jpeg")
        with Image.open(io.BytesIO(live_img.image_bytes)) as resized:
            self.assertLessEqual(max(resized.size), 1280)
        self.assertEqual(exp_img.status, "EXPIRED_IMAGE")
        self.assertIn("expired_or_unreadable_images:", parsed.compact_text)

    def test_parses_discord_web_components_fallback(self) -> None:
        wc_html = """
        <discord-messages>
          <discord-message author="donor" timestamp="Dec 18, 2026 1:00 PM">
            Regular Giveaway for NR Wild Boar
          </discord-message>
          <discord-message author="staff" timestamp="Dec 18, 2026 1:05 PM">
            https://discord.com/channels/1128017896648491068/1131276440839659580/1589999999999991111
          </discord-message>
        </discord-messages>
        """
        fetched = FetchedTranscript(
            url=SAMPLE_URL,
            channel_id="1589999999999999999",
            bucket_id=None,
            slug="wc.html",
            html=wc_html,
            source="html_attachment",
        )
        parsed = parse_transcript(fetched)
        self.assertEqual(len(parsed.messages), 2)
        self.assertEqual(len(parsed.launch_links), 1)


class TestDiscordMessageExtractor(unittest.TestCase):
    def test_extracts_from_content_embeds_buttons_and_attachments(self) -> None:
        url1 = "https://tickettool.xyz/transcript/v1/1/100001/a.html/1/2/3"
        url2 = "https://tickettool.xyz/transcript/v1/1/100002/b.html/1/2/3"
        url3 = "https://tickettool.xyz/transcript/v1/1/100003/c.html/1/2/3"

        msg = SimpleNamespace(
            content=f"Check {url1} and duplicate {url1}.",
            embeds=[
                SimpleNamespace(
                    url=None,
                    title="Transcript Closed",
                    description=f"Link: {url2}",
                    fields=[],
                    footer=None,
                )
            ],
            components=[
                SimpleNamespace(
                    children=[SimpleNamespace(url=url3)]
                )
            ],
            attachments=[
                SimpleNamespace(
                    filename="transcript-local.html",
                    url="https://cdn.discordapp.com/attachments/1/2/transcript-local.html",
                )
            ],
        )

        sources = extract_ticket_sources_from_message(msg)
        self.assertEqual(len(sources), 4)
        self.assertEqual([s.channel_id for s in sources[:3]], ["100001", "100002", "100003"])
        self.assertIsNotNone(sources[3].html_attachment)
        self.assertEqual(extract_urls_from_text(f"({url1}),"), [url1])


class TestPipelineAndEmbeds(unittest.TestCase):
    def test_end_to_end_pipeline_and_rate_limiter(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                cfg = _make_test_config(root)
                store = AuditStore(
                    db_path=cfg.sqlite_db_path,
                    audit_index_path=cfg.audit_index_path,
                    elvebredd_cache_path=cfg.elvebredd_cache_path,
                )
                store.initialize()
                now = datetime.now(timezone.utc)
                store.upsert_cached_items(
                    [
                        {"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 335.0},
                        {"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 7.0},
                    ],
                    now=now,
                )

                class FakeFetcher:
                    async def fetch_from_tickettool(self, url: str) -> FetchedTranscript:
                        return FetchedTranscript(
                            url=url,
                            channel_id="1589999999999999999",
                            bucket_id="1491267538418663434",
                            slug="transcript-demo.html",
                            html=SAMPLE_HTML,
                            source="tickettool_playwright",
                            attachments={
                                "https://cdn.discordapp.com/attachments/1/2/inv.png": DownloadedAttachment(
                                    url="https://cdn.discordapp.com/attachments/1/2/inv.png",
                                    filename="inv.png",
                                    status="VERIFIED",
                                    content_type="image/png",
                                    data=_make_png_bytes(600, 400),
                                ),
                                "https://cdn.discordapp.com/attachments/1/2/expired.png": DownloadedAttachment(
                                    url="https://cdn.discordapp.com/attachments/1/2/expired.png",
                                    filename="expired.png",
                                    status="EXPIRED_IMAGE",
                                    error="HTTP 404",
                                ),
                            },
                        )

                class FakeElvebredd:
                    async def resolve_items(self, items, include_frost_baseline=True):
                        return {}

                    async def check_value_updates_history(self, item_names):
                        return {"checked": True, "historical_notes": "No change"}

                class FakeLLM:
                    async def analyze_transcript(self, parsed) -> LLMCallResult:
                        ext = TicketAIExtraction(
                            donor=DonorExtract(username="donor_user"),
                            main_staff=["staff_mod"],
                            requested_type="GIVEAWAY",
                            posted_link="https://discord.com/channels/1128017896648491068/1131276440839659580/1589999999999990001",
                            form_details=FormDetailsExtract(
                                item_category="ADOPT_ME",
                                duration_minutes=2880,
                                claim_time_minutes=1440,
                                winner_count=1,
                                bypasser_count=0,
                                total_item_count=1,
                                is_drawing=False,
                                requirements_summary=None,
                            ),
                            per_winner_payouts=[
                                WinnerPayoutExtract(
                                    winner_index=1,
                                    items=[
                                        PayoutItemExtract(
                                            name="Wild Boar", variant="N", potions="R", quantity=1
                                        )
                                    ],
                                )
                            ],
                            image_checks=[
                                ImageCheckExtract(
                                    message_ref="M2 (Attachment 1)",
                                    status="VERIFIED",
                                    proof_type="INVENTORY",
                                    observed_items=[
                                        ObservedItemExtract(
                                            name="Wild Boar", variant="N", potions="R", quantity=1
                                        )
                                    ],
                                    notes="Verified NR Wild Boar in backpack.",
                                )
                            ],
                            hold_proof=HoldProofExtract(),
                            closeout=CloseoutExtract(is_completed_payout=True),
                            staff_response_gaps=[
                                StaffResponseGapExtract(
                                    start_ref="M2",
                                    end_ref="M3",
                                    start_timestamp="bad-timestamp-overridden-by-ref",
                                    end_timestamp="bad-timestamp-overridden-by-ref",
                                    excused=False,
                                    note="launch gap",
                                )
                            ],
                            qualitative_rules=[
                                QualitativeRuleResult(
                                    rule_id="R1",
                                    status="PASS",
                                    evidence=[EvidenceQuote(message_ref="M2", author="donor_user", quote="Regular Giveaway")],
                                    reason="Complete post-edit form.",
                                ),
                                QualitativeRuleResult(
                                    rule_id="R2",
                                    status="PASS",
                                    evidence=[EvidenceQuote(message_ref="M2 (Attachment 1)", author="donor_user", quote="NR Wild Boar")],
                                    reason="Inventory screenshot verified.",
                                ),
                                QualitativeRuleResult(rule_id="R7", status="NOT_APPLICABLE", reason="No requirements."),
                                QualitativeRuleResult(rule_id="R8", status="NOT_APPLICABLE", reason="No ping requirement."),
                                QualitativeRuleResult(rule_id="R10", status="NOT_APPLICABLE", reason="No profile/status requirement."),
                                QualitativeRuleResult(rule_id="R11", status="NOT_APPLICABLE", reason="No appreciation requirement."),
                                QualitativeRuleResult(rule_id="R12", status="NOT_APPLICABLE", reason="No requirements."),
                                QualitativeRuleResult(rule_id="R13", status="NOT_APPLICABLE", reason="No requirements."),
                            ],
                        )
                        return LLMCallResult(
                            extraction=ext,
                            tokens_in=3100,
                            tokens_out=450,
                            model_used="gemini-2.5-flash",
                        )

                pipeline = AuditPipeline(
                    config=cfg,
                    store=store,
                    fetcher=FakeFetcher(),  # type: ignore[arg-type]
                    elvebredd=FakeElvebredd(),  # type: ignore[arg-type]
                    llm=FakeLLM(),  # type: ignore[arg-type]
                )
                res = await pipeline.run_ticket(url=SAMPLE_URL)

                self.assertEqual(res.record["verdict"]["overall"], "PASS")
                self.assertTrue(res.record["verdict"]["summary"].startswith("PASS:"))
                r18 = next(r for r in res.record["rule_results"] if r["rule_id"] == "R18")
                self.assertEqual(r18["status"], "PASS")
                self.assertEqual(res.record["audit_meta"]["auditor_stage"], "stage2-discord-bot")
                # Expired attachment automatically preserved in image_checks
                self.assertEqual(len(res.record["image_checks"]), 2)
                self.assertTrue(res.json_path.exists())
                self.assertIsNotNone(store.get_audit("1589999999999999999"))

                # Embeds & ephemeral formatting
                embed = build_summary_embed(res)
                self.assertIn("PASS", embed.title)
                self.assertIn("3,550 tokens", embed.footer.text)
                eph = build_ephemeral_summary(res, log_jump_url="https://discord.com/channels/1/2/3")
                self.assertIn("PASS", eph)
                chunks = build_flagged_thread_messages(res)
                self.assertTrue(len(chunks) >= 1)

                # Rate limiter enforces RPD cap
                store.record_api_usage(tokens_in=100, tokens_out=20, requests=5)
                limiter = GeminiRateLimiter(store, rpm_limit=10, rpd_limit=5)
                with self.assertRaises(DailyQuotaExceededError):
                    await limiter.acquire()

        asyncio.run(_run())


class TestHostingReadiness(unittest.TestCase):
    def test_storage_meta_and_online_backup_retention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data"
            backups_dir = root / "backups"
            store = AuditStore(
                db_path=data_dir / "auditor.db",
                audit_index_path=data_dir / "audit-index.json",
                elvebredd_cache_path=data_dir / "elvebredd-cache.json",
            )
            store.initialize()

            self.assertIsNone(store.get_meta("command_tree_hash"))
            store.set_meta("command_tree_hash", "abc123")
            self.assertEqual(store.get_meta("command_tree_hash"), "abc123")
            store.set_meta("command_tree_hash", "def456")
            self.assertEqual(store.get_meta("command_tree_hash"), "def456")

            # Seed stale and recent backup files
            backups_dir.mkdir(parents=True, exist_ok=True)
            stale = backups_dir / "auditor-2026-12-01.db"
            recent = backups_dir / "auditor-2026-12-16.db"
            stale.write_bytes(b"old")
            recent.write_bytes(b"recent")

            now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
            created = store.create_backup(backups_dir, retention_days=7, now=now)
            self.assertEqual(created.name, "auditor-2026-12-19.db")
            self.assertTrue(created.exists())
            self.assertFalse(stale.exists())
            self.assertTrue(recent.exists())
            self.assertEqual(store.get_meta("last_backup_date_utc"), "2026-12-19")

            # Verify backup DB is readable and contains bot_meta
            conn = sqlite3.connect(created)
            try:
                val = conn.execute(
                    "SELECT value FROM bot_meta WHERE key = 'command_tree_hash'"
                ).fetchone()[0]
                self.assertEqual(val, "def456")
            finally:
                conn.close()

    def test_inspect_auth_state_cookie_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            auth_file = root / "tickettool-auth.json"
            now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

            missing = inspect_auth_state(auth_file, now=now)
            self.assertFalse(missing["exists"])
            self.assertIsNone(missing["hours_until_expiry"])

            # Expiring in 24h + another cookie in 72h + session cookie (-1)
            exp_24h = (now + timedelta(hours=24)).timestamp()
            exp_72h = (now + timedelta(hours=72)).timestamp()
            auth_file.write_text(
                json.dumps(
                    {
                        "cookies": [
                            {"domain": ".tickettool.xyz", "name": "session", "value": "x", "expires": -1},
                            {"domain": "tickettool.xyz", "name": "auth", "value": "y", "expires": exp_24h},
                            {"domain": "api.tickettool.xyz", "name": "long", "value": "z", "expires": exp_72h},
                            {"domain": "other.example", "name": "ignore", "value": "0", "expires": 1},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            info = inspect_auth_state(auth_file, now=now)
            self.assertTrue(info["exists"])
            self.assertEqual(info["tickettool_cookies"], 3)
            self.assertAlmostEqual(info["hours_until_expiry"], 24.0, places=1)
            self.assertFalse(info["is_expired"])
            self.assertEqual(info["earliest_expiry_at"], "2026-12-20T12:00:00Z")

            # Expired 2h ago
            auth_file.write_text(
                json.dumps(
                    {
                        "cookies": [
                            {
                                "domain": "tickettool.xyz",
                                "name": "auth",
                                "value": "y",
                                "expires": (now - timedelta(hours=2)).timestamp(),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            expired = inspect_auth_state(auth_file, now=now)
            self.assertTrue(expired["is_expired"])
            self.assertLess(expired["hours_until_expiry"], 0)

    def test_browser_manager_idle_shutdown_and_crash_detection(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                cfg = BotConfig(
                    project_root=root,
                    discord_bot_token="t",
                    private_guild_id=1,
                    audit_log_channel_id=2,
                    queue_channel_id=3,
                    allowed_user_ids=frozenset({42}),
                    gemini_api_key="k",
                    gemini_model="gemini-2.5-flash",
                    gemini_rpm_limit=10,
                    gemini_rpd_limit=250,
                    gemini_escalation_model=None,
                    enable_context_cache=False,
                    tickettool_auth_state=root / "secrets" / "tickettool-auth.json",
                    playwright_headless=True,
                    tickettool_cooldown_seconds=0.0,
                    elvebredd_cooldown_seconds=0.0,
                    sqlite_db_path=root / "data" / "auditor.db",
                    local_timezone_offset_hours=0.0,
                    log_level="WARNING",
                    browser_idle_timeout_seconds=60,
                )
                mgr = BrowserManager(cfg)
                closed_flags = {"browser": False, "pw": False}

                class FakeBrowser:
                    def __init__(self, connected: bool = True) -> None:
                        self._connected = connected

                    def is_connected(self) -> bool:
                        return self._connected

                    async def close(self) -> None:
                        closed_flags["browser"] = True

                class FakePlaywright:
                    async def stop(self) -> None:
                        closed_flags["pw"] = True

                mgr._browser = FakeBrowser(connected=True)
                mgr._playwright = FakePlaywright()
                mgr._last_activity_ts = 100.0

                self.assertTrue(mgr._browser_is_alive())
                # Not yet idle
                self.assertFalse(await mgr.close_if_idle(now=130.0))
                self.assertIsNotNone(mgr._browser)

                # Past timeout, but tickettool lock is held -> must NOT close mid-scrape
                async with mgr._tickettool_lock:
                    self.assertFalse(await mgr.close_if_idle(now=200.0))
                    self.assertIsNotNone(mgr._browser)

                # Unlocked and past timeout -> closes cleanly
                self.assertTrue(await mgr.close_if_idle(now=200.0))
                self.assertIsNone(mgr._browser)
                self.assertIsNone(mgr._playwright)
                self.assertTrue(closed_flags["browser"])
                self.assertTrue(closed_flags["pw"])

                # Strict concurrency=1: Ticket Tool and Elvebredd share one operation lock
                self.assertIs(
                    await mgr.acquire_tickettool_slot(),
                    await mgr.acquire_elvebredd_slot(),
                )

                # Disconnected browser reports not alive
                mgr._browser = FakeBrowser(connected=False)
                self.assertFalse(mgr._browser_is_alive())

        asyncio.run(_run())

    def test_pipeline_closes_browser_after_audit_when_configured(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                cfg = BotConfig(
                    project_root=root,
                    discord_bot_token="t",
                    private_guild_id=1,
                    audit_log_channel_id=2,
                    queue_channel_id=3,
                    allowed_user_ids=frozenset({42}),
                    gemini_api_key="k",
                    gemini_model="gemini-2.5-flash",
                    gemini_rpm_limit=10,
                    gemini_rpd_limit=250,
                    gemini_escalation_model=None,
                    enable_context_cache=False,
                    tickettool_auth_state=root / "secrets" / "tickettool-auth.json",
                    playwright_headless=True,
                    tickettool_cooldown_seconds=0.0,
                    elvebredd_cooldown_seconds=0.0,
                    sqlite_db_path=root / "data" / "auditor.db",
                    local_timezone_offset_hours=0.0,
                    log_level="WARNING",
                    browser_close_after_audit=True,
                )
                store = AuditStore(
                    db_path=cfg.sqlite_db_path,
                    audit_index_path=cfg.audit_index_path,
                    elvebredd_cache_path=cfg.elvebredd_cache_path,
                )
                store.initialize()

                close_calls = 0

                class SpyBrowserManager:
                    async def close(self) -> None:
                        nonlocal close_calls
                        close_calls += 1

                class FailingFetcher:
                    browser_manager = SpyBrowserManager()

                    async def fetch_from_tickettool(self, url: str) -> FetchedTranscript:
                        raise RuntimeError("simulated fetch error")

                pipeline = AuditPipeline(
                    config=cfg,
                    store=store,
                    fetcher=FailingFetcher(),  # type: ignore[arg-type]
                    elvebredd=SimpleNamespace(),  # type: ignore[arg-type]
                    llm=SimpleNamespace(),  # type: ignore[arg-type]
                )
                with self.assertRaises(RuntimeError):
                    await pipeline.run_ticket(url=SAMPLE_URL)
                self.assertEqual(close_calls, 1)

        asyncio.run(_run())

    def test_bot_command_hash_heartbeat_auth_auto_resume_and_expiry_warning(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                hc_file = root / "heartbeat"
                auth_file = root / "secrets" / "tickettool-auth.json"
                auth_file.parent.mkdir(parents=True, exist_ok=True)

                cfg = BotConfig(
                    project_root=root,
                    discord_bot_token="test-token",
                    private_guild_id=123,
                    audit_log_channel_id=456,
                    queue_channel_id=789,
                    allowed_user_ids=frozenset({42}),
                    gemini_api_key="test-key",
                    gemini_model="gemini-2.5-flash",
                    gemini_rpm_limit=10,
                    gemini_rpd_limit=250,
                    gemini_escalation_model=None,
                    enable_context_cache=False,
                    tickettool_auth_state=auth_file,
                    playwright_headless=True,
                    tickettool_cooldown_seconds=0.0,
                    elvebredd_cooldown_seconds=0.0,
                    sqlite_db_path=root / "data" / "auditor.db",
                    local_timezone_offset_hours=0.0,
                    log_level="WARNING",
                    healthcheck_file=hc_file,
                    cookie_expiry_warn_hours=48.0,
                    backup_retention_days=7,
                )
                bot = TicketAuditorBot(cfg)
                try:
                    bot.store.initialize()

                    # Command tree hash is deterministic and uses global_only_v2 (no duplicate guild sync)
                    h1 = compute_command_tree_hash(bot.tree, 123)
                    h2 = compute_command_tree_hash(bot.tree, 123)
                    h3 = compute_command_tree_hash(bot.tree, 999)
                    self.assertEqual(h1, h2)
                    self.assertEqual(h1, h3)

                    # Heartbeat only writes when ready + at least one worker alive
                    self.assertFalse(bot.write_heartbeat(now_ts=1000.0))
                    bot.is_ready = lambda: True  # type: ignore[method-assign]
                    bot.is_closed = lambda: False  # type: ignore[method-assign]
                    bot._worker_tasks = [SimpleNamespace(done=lambda: False)]  # type: ignore[list-item]
                    self.assertTrue(bot.write_heartbeat(now_ts=1234.5))
                    self.assertEqual(float(hc_file.read_text(encoding="utf-8").strip()), 1234.5)

                    sent_messages: list[str] = []

                    class FakeChannel:
                        async def send(self, content: str) -> None:
                            sent_messages.append(content)

                    async def _fake_log_channel():
                        return FakeChannel()

                    bot._get_log_channel = _fake_log_channel  # type: ignore[method-assign]

                    # Simulate auth_blocked job + fresh cookie file uploaded via SCP
                    jid = bot.store.enqueue_job(
                        channel_id="555",
                        url=SAMPLE_URL,
                        source_trigger="slash_audit",
                        requested_by=42,
                    )
                    bot.store.mark_job_auth_blocked(jid, "expired")
                    bot._auth_alert_sent = True
                    bot._last_seen_auth_mtime = 1.0

                    now = datetime.now(timezone.utc)
                    auth_file.write_text(
                        json.dumps(
                            {
                                "cookies": [
                                    {
                                        "domain": "tickettool.xyz",
                                        "name": "auth",
                                        "value": "fresh",
                                        "expires": (now + timedelta(hours=20)).timestamp(),
                                    }
                                ]
                            }
                        ),
                        encoding="utf-8",
                    )
                    future_mtime = time.time() + 10.0
                    os.utime(auth_file, (future_mtime, future_mtime))

                    requeued = await bot.check_auth_file_refresh()
                    self.assertEqual(requeued, 1)
                    self.assertFalse(bot._auth_alert_sent)
                    self.assertTrue(bot._wake_event.is_set())
                    self.assertTrue(any("Fresh Ticket Tool cookies detected" in m for m in sent_messages))

                    # Proactive 48h expiry warning fires once per UTC day
                    self.assertTrue(await bot.check_cookie_expiry_warning(now=now))
                    self.assertFalse(await bot.check_cookie_expiry_warning(now=now))
                    self.assertTrue(any("expiring soon" in m for m in sent_messages))

                    # Daily SQLite backup runs once per UTC day
                    b1 = await bot.run_daily_backup_if_due(now=now)
                    self.assertIsNotNone(b1)
                    self.assertTrue(b1.exists())
                    self.assertIsNone(await bot.run_daily_backup_if_due(now=now))
                finally:
                    bot.store.close()

        asyncio.run(_run())

    def test_price_bridge_http_auth_claim_result_and_auto_resume(self) -> None:
        import aiohttp
        from bot.price_bridge import PriceBridgeServer

        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                store = AuditStore(
                    db_path=root / "data" / "auditor.db",
                    audit_index_path=root / "data" / "audit-index.json",
                    elvebredd_cache_path=root / "data" / "elvebredd-cache.json",
                )
                store.initialize()

                updated_events: list[tuple[int, int]] = []
                failed_events: list[int] = []

                async def _on_updated(resolved_items, requeued_jobs) -> None:
                    updated_events.append((len(resolved_items), len(requeued_jobs)))

                async def _on_failed(failed_items) -> None:
                    failed_events.append(len(failed_items))

                bridge = PriceBridgeServer(
                    store=store,
                    host="127.0.0.1",
                    port=0,
                    token="super-secret-token-123",
                    on_prices_updated=_on_updated,
                    on_price_permanently_failed=_on_failed,
                )
                await bridge.start()
                base = f"http://127.0.0.1:{bridge.bound_port}"
                auth_headers = {"Authorization": "Bearer super-secret-token-123"}

                try:
                    async with aiohttp.ClientSession() as session:
                        # Unauthenticated /health works; /api/status requires Bearer token
                        async with session.get(f"{base}/health") as r:
                            self.assertEqual(r.status, 200)
                        async with session.get(f"{base}/api/status") as r:
                            self.assertEqual(r.status, 401)
                        async with session.get(
                            f"{base}/api/status",
                            headers={"Authorization": "Bearer wrong-token"},
                        ) as r:
                            self.assertEqual(r.status, 401)

                        # Pause a ticket awaiting 2 missing items
                        jid = store.enqueue_job(
                            channel_id="999888",
                            url=SAMPLE_URL,
                            source_trigger="slash_audit",
                            requested_by=42,
                        )
                        enq = store.enqueue_price_requests(
                            [
                                {"item": "Frost Dragon", "variant": "Normal", "potions": "FR"},
                                {"item": "Wild Boar", "variant": "N", "potions": "R"},
                            ]
                        )
                        store.mark_job_price_pending(jid, [e["item_key"] for e in enq], "offline")

                        # Heartbeat marks extension connected & ready
                        async with session.post(
                            f"{base}/api/heartbeat",
                            headers=auth_headers,
                            json={"client_id": "ext-1", "tab_ready": True, "paused": False, "version": "1.0.0"},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            hb = await r.json()
                            self.assertEqual(hb["pending_count"], 2)
                            self.assertEqual(hb["price_pending_jobs"], 1)

                        self.assertTrue(bridge.is_connected)
                        self.assertTrue(bridge.is_ready_for_lookups)

                        # Claim both jobs; immediate second claim returns empty due to lease
                        async with session.post(
                            f"{base}/api/jobs/claim",
                            headers=auth_headers,
                            json={"client_id": "ext-1", "limit": 5},
                        ) as r:
                            self.assertEqual(r.status, 200)
                            claimed = (await r.json())["jobs"]
                            self.assertEqual(len(claimed), 2)

                        async with session.post(
                            f"{base}/api/jobs/claim",
                            headers=auth_headers,
                            json={"client_id": "ext-1", "limit": 5},
                        ) as r:
                            self.assertEqual((await r.json())["jobs"], [])

                        # Submit 1st price -> job remains price_pending until 2nd arrives
                        async with session.post(
                            f"{base}/api/jobs/result",
                            headers=auth_headers,
                            json={
                                "client_id": "ext-1",
                                "results": [
                                    {
                                        "item_key": claimed[0]["item_key"],
                                        "item": claimed[0]["item"],
                                        "variant": claimed[0]["variant"],
                                        "potions": claimed[0]["potions"],
                                        "shark_value": 335.0,
                                        "status": "ok",
                                    }
                                ],
                            },
                        ) as r:
                            res1 = await r.json()
                            self.assertEqual(res1["resolved"], 1)
                            self.assertEqual(res1["requeued_jobs"], 0)
                        self.assertEqual(store.count_jobs_by_status().get("price_pending"), 1)

                        # Submit 2nd price -> job auto-resumes back to pending!
                        async with session.post(
                            f"{base}/api/jobs/result",
                            headers=auth_headers,
                            json={
                                "client_id": "ext-1",
                                "results": [
                                    {
                                        "item_key": claimed[1]["item_key"],
                                        "item": claimed[1]["item"],
                                        "variant": claimed[1]["variant"],
                                        "potions": claimed[1]["potions"],
                                        "shark_value": 8.5,
                                        "status": "ok",
                                    }
                                ],
                            },
                        ) as r:
                            res2 = await r.json()
                            self.assertEqual(res2["resolved"], 1)
                            self.assertEqual(res2["requeued_jobs"], 1)

                        self.assertEqual(store.count_jobs_by_status().get("pending"), 1)
                        self.assertEqual(store.count_jobs_by_status().get("price_pending", 0), 0)
                        self.assertEqual(updated_events[-1], (1, 1))
                        self.assertEqual(
                            store.get_cached_item("Frost Dragon", "Normal", "FR")["entry"]["shark_value"],
                            335.0,
                        )

                        # Test permanent failure callback after 3 failed attempts
                        bad = store.enqueue_price_requests(
                            [{"item": "Nonexistent Pet", "variant": "Normal", "potions": "NP"}]
                        )[0]
                        for _ in range(3):
                            async with session.post(
                                f"{base}/api/jobs/result",
                                headers=auth_headers,
                                json={
                                    "client_id": "ext-1",
                                    "results": [
                                        {
                                            "item_key": bad["item_key"],
                                            "status": "error",
                                            "error": "Not found",
                                        }
                                    ],
                                },
                            ) as r:
                                self.assertEqual(r.status, 200)
                        self.assertEqual(failed_events, [1])
                finally:
                    await bridge.stop()

        asyncio.run(_run())

    def test_elvebredd_client_bridge_offline_pause_and_online_live_wait(self) -> None:
        from bot.elvebredd_client import ElvebreddClient, ElvebreddPricePendingError
        from bot.price_bridge import PriceBridgeServer

        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                store = AuditStore(
                    db_path=root / "data" / "auditor.db",
                    audit_index_path=root / "data" / "audit-index.json",
                    elvebredd_cache_path=root / "data" / "elvebredd-cache.json",
                )
                store.initialize()
                bridge = PriceBridgeServer(store=store, token="tok")
                client = ElvebreddClient(
                    store,
                    SimpleNamespace(),  # type: ignore[arg-type]
                    price_bridge=bridge,
                    bridge_wait_seconds=5.0,
                )

                # Offline bridge -> raises ElvebreddPricePendingError immediately & queues request
                with self.assertRaises(ElvebreddPricePendingError) as ctx:
                    await client.resolve_items(
                        [{"name": "Dragonfruit Fox", "variant": "Normal", "potions": "NP"}],
                        include_frost_baseline=True,
                    )
                self.assertFalse(ctx.exception.bridge_online)
                self.assertEqual(len(store.list_pending_price_requests()), 2)

                # Mark bridge online & resolve items asynchronously while resolve_items() waits
                bridge._record_heartbeat(client_id="ext-1", tab_ready=True, paused=False)

                async def _deliver_prices() -> None:
                    await asyncio.sleep(0.15)
                    store.resolve_price_request(
                        item="Frost Dragon", variant="Normal", potions="FR", shark_value=335.0
                    )
                    store.resolve_price_request(
                        item="Dragonfruit Fox", variant="Normal", potions="NP", shark_value=2.5
                    )
                    bridge.notify_cache_updated()

                task = asyncio.create_task(_deliver_prices())
                resolved = await client.resolve_items(
                    [{"name": "Dragonfruit Fox", "variant": "Normal", "potions": "NP"}],
                    include_frost_baseline=True,
                )
                await task
                frost_key = audit_tools.normalize_item_key("Frost Dragon", "Normal", "FR")
                fox_key = audit_tools.normalize_item_key("Dragonfruit Fox", "Normal", "NP")
                self.assertEqual(resolved[frost_key]["shark_value"], 335.0)
                self.assertEqual(resolved[fox_key]["shark_value"], 2.5)

        asyncio.run(_run())

    def test_pipeline_stages_extraction_across_price_pending_resume(self) -> None:
        from bot.elvebredd_client import ElvebreddClient
        from bot.price_bridge import PriceBridgeServer

        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                cfg = BotConfig(
                    project_root=root,
                    discord_bot_token="test-token",
                    private_guild_id=123,
                    audit_log_channel_id=456,
                    queue_channel_id=789,
                    allowed_user_ids=frozenset({42}),
                    gemini_api_key="test-key",
                    gemini_model="gemini-2.5-flash",
                    gemini_rpm_limit=10,
                    gemini_rpd_limit=250,
                    gemini_escalation_model=None,
                    enable_context_cache=False,
                    tickettool_auth_state=root / "secrets" / "auth.json",
                    playwright_headless=True,
                    tickettool_cooldown_seconds=0.0,
                    elvebredd_cooldown_seconds=0.0,
                    sqlite_db_path=root / "data" / "auditor.db",
                    local_timezone_offset_hours=0.0,
                    log_level="WARNING",
                )
                store = AuditStore(
                    db_path=cfg.sqlite_db_path,
                    audit_index_path=cfg.audit_index_path,
                    elvebredd_cache_path=cfg.elvebredd_cache_path,
                )
                store.initialize()

                bridge = PriceBridgeServer(store=store, token="tok")
                elvebredd = ElvebreddClient(
                    store,
                    SimpleNamespace(),  # type: ignore[arg-type]
                    price_bridge=bridge,
                    bridge_wait_seconds=2.0,
                )

                fetch_calls = 0
                llm_calls = 0

                class SpyFetcher:
                    async def fetch_from_tickettool(self, url: str) -> FetchedTranscript:
                        nonlocal fetch_calls
                        fetch_calls += 1
                        return FetchedTranscript(
                            url=url,
                            channel_id="1583306609730519060",
                            bucket_id="1410644140421021757",
                            slug="closed-0001",
                            html=SAMPLE_HTML,
                            source="tickettool",
                            attachments={},
                        )

                class SpyLLM:
                    async def analyze_transcript(self, parsed) -> LLMCallResult:
                        nonlocal llm_calls
                        llm_calls += 1
                        ext = TicketAIExtraction(
                            donor=DonorExtract(username="donor_user"),
                            main_staff=["staff_mod"],
                            requested_type="GIVEAWAY",
                            posted_link="https://discord.com/channels/1128017896648491068/1131276440839659580/1589999999999990001",
                            form_details=FormDetailsExtract(
                                item_category="ADOPT_ME",
                                duration_minutes=2880,
                                claim_time_minutes=1440,
                                winner_count=1,
                                bypasser_count=0,
                                total_item_count=1,
                                is_drawing=False,
                                requirements_summary=None,
                            ),
                            per_winner_payouts=[
                                WinnerPayoutExtract(
                                    winner_index=1,
                                    items=[
                                        PayoutItemExtract(
                                            name="Wild Boar", variant="N", potions="R", quantity=1
                                        )
                                    ],
                                )
                            ],
                            image_checks=[
                                ImageCheckExtract(
                                    message_ref="M2 (Attachment 1)",
                                    status="VERIFIED",
                                    proof_type="INVENTORY",
                                    observed_items=[
                                        ObservedItemExtract(
                                            name="Wild Boar", variant="N", potions="R", quantity=1
                                        )
                                    ],
                                    notes="Verified NR Wild Boar in backpack.",
                                )
                            ],
                            hold_proof=HoldProofExtract(),
                            closeout=CloseoutExtract(is_completed_payout=True),
                            staff_response_gaps=[],
                            qualitative_rules=[
                                QualitativeRuleResult(rule_id="R1", status="PASS", reason="Complete form."),
                                QualitativeRuleResult(rule_id="R2", status="PASS", reason="Verified inventory."),
                                QualitativeRuleResult(rule_id="R7", status="NOT_APPLICABLE", reason="N/A"),
                                QualitativeRuleResult(rule_id="R8", status="NOT_APPLICABLE", reason="N/A"),
                                QualitativeRuleResult(rule_id="R10", status="NOT_APPLICABLE", reason="N/A"),
                                QualitativeRuleResult(rule_id="R11", status="NOT_APPLICABLE", reason="N/A"),
                                QualitativeRuleResult(rule_id="R12", status="NOT_APPLICABLE", reason="N/A"),
                                QualitativeRuleResult(rule_id="R13", status="NOT_APPLICABLE", reason="N/A"),
                            ],
                        )
                        return LLMCallResult(
                            extraction=ext,
                            tokens_in=500,
                            tokens_out=200,
                            model_used="gemini-2.5-flash",
                            escalated=False,
                        )

                pipeline = AuditPipeline(
                    config=cfg,
                    store=store,
                    fetcher=SpyFetcher(),  # type: ignore[arg-type]
                    elvebredd=elvebredd,
                    llm=SpyLLM(),  # type: ignore[arg-type]
                )

                # First run pauses because bridge is offline & cache is empty
                from bot.elvebredd_client import ElvebreddPricePendingError

                with self.assertRaises(ElvebreddPricePendingError):
                    await pipeline.run_ticket(url=SAMPLE_URL)
                self.assertEqual(fetch_calls, 1)
                self.assertEqual(llm_calls, 1)

                # Populate prices (as browser extension or /price would), then resume
                store.upsert_cached_items(
                    [
                        {"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 130.0},
                        {"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 8.5},
                    ]
                )
                res = await pipeline.run_ticket(url=SAMPLE_URL)
                self.assertEqual(res.record["verdict"]["overall"], "PASS")
                # Proves resume reused staged extraction with 0 extra Playwright/Gemini calls!
                self.assertEqual(fetch_calls, 1)
                self.assertEqual(llm_calls, 1)

        asyncio.run(_run())

    def test_setup_hook_clears_guild_duplicates_and_syncs_globally_only(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                cfg = BotConfig(
                    project_root=root,
                    discord_bot_token="test-token",
                    private_guild_id=123456,
                    audit_log_channel_id=456,
                    queue_channel_id=789,
                    allowed_user_ids=frozenset({42}),
                    gemini_api_key="test-key",
                    gemini_model="gemini-2.5-flash",
                    gemini_rpm_limit=10,
                    gemini_rpd_limit=250,
                    gemini_escalation_model=None,
                    enable_context_cache=False,
                    tickettool_auth_state=root / "secrets" / "missing.json",
                    playwright_headless=True,
                    tickettool_cooldown_seconds=0.0,
                    elvebredd_cooldown_seconds=0.0,
                    sqlite_db_path=root / "data" / "auditor.db",
                    local_timezone_offset_hours=0.0,
                    log_level="WARNING",
                    queue_concurrency=2,
                )
                bot = TicketAuditorBot(cfg)
                sync_calls: list[int | None] = []
                cleared_guilds: list[int] = []
                copied_guilds: list[int] = []

                async def _fake_sync(*, guild=None):
                    sync_calls.append(getattr(guild, "id", None) if guild is not None else None)
                    return []

                def _fake_clear(*, guild):
                    cleared_guilds.append(guild.id)

                def _fake_copy(*, guild):
                    copied_guilds.append(guild.id)

                bot.tree.sync = _fake_sync  # type: ignore[method-assign]
                bot.tree.clear_commands = _fake_clear  # type: ignore[method-assign]
                bot.tree.copy_global_to = _fake_copy  # type: ignore[method-assign]

                try:
                    await bot.setup_hook()
                    self.assertEqual(sync_calls, [None, 123456])
                    self.assertEqual(cleared_guilds, [123456])
                    self.assertEqual(copied_guilds, [])
                    self.assertEqual(len(bot._worker_tasks), 2)
                finally:
                    for t in [*bot._worker_tasks, bot._maintenance_task]:
                        if t is not None and not t.done():
                            t.cancel()
                            try:
                                await t
                            except asyncio.CancelledError:
                                pass
                    await bot.fetcher.close()
                    await bot.browser_manager.close()
                    bot.store.close()
                    del bot
                    import gc
                    gc.collect()

        asyncio.run(_run())

    def test_gemini_auditor_passes_thinking_budget(self) -> None:
        from bot.llm_auditor import GeminiAuditor

        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                rubric = root / "bot" / "prompts" / "audit_rubric.md"
                rubric.parent.mkdir(parents=True, exist_ok=True)
                rubric.write_text("Test rubric.", encoding="utf-8")

                cfg = BotConfig(
                    project_root=root,
                    discord_bot_token="t",
                    private_guild_id=1,
                    audit_log_channel_id=1,
                    queue_channel_id=1,
                    allowed_user_ids=frozenset({1}),
                    gemini_api_key="test-key",
                    gemini_model="gemini-2.5-flash",
                    gemini_rpm_limit=10,
                    gemini_rpd_limit=250,
                    gemini_escalation_model=None,
                    enable_context_cache=False,
                    tickettool_auth_state=root / "auth.json",
                    playwright_headless=True,
                    tickettool_cooldown_seconds=0.0,
                    elvebredd_cooldown_seconds=0.0,
                    sqlite_db_path=root / "data" / "auditor.db",
                    local_timezone_offset_hours=0.0,
                    log_level="WARNING",
                    gemini_thinking_budget=256,
                )
                store = AuditStore(
                    db_path=cfg.sqlite_db_path,
                    audit_index_path=cfg.audit_index_path,
                    elvebredd_cache_path=cfg.elvebredd_cache_path,
                )
                store.initialize()
                auditor = GeminiAuditor(cfg, store)

                captured_configs: list[object] = []

                class FakeModels:
                    async def generate_content(self, *, model, contents, config):
                        captured_configs.append(config)
                        ext = TicketAIExtraction(
                            donor=DonorExtract(username="d"),
                            form_details=FormDetailsExtract(),
                        )
                        return SimpleNamespace(
                            parsed=ext,
                            usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=5),
                        )

                auditor._client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
                await auditor._call_model("gemini-2.5-flash", ["hello"])
                self.assertEqual(len(captured_configs), 1)
                tc = getattr(captured_configs[0], "thinking_config", None)
                self.assertIsNotNone(tc)
                self.assertEqual(tc.thinking_budget, 256)

        asyncio.run(_run())

    def test_persistent_sqlite_and_tiered_cache_ttl(self) -> None:
        from bot.storage import effective_cache_ttl_hours

        self.assertEqual(
            effective_cache_ttl_hours("Frost Dragon", "Normal", "FR", 335.0, frost_shark_value=335.0),
            24,
        )
        self.assertEqual(
            effective_cache_ttl_hours("Ant", "Normal", "NP", 0.45, frost_shark_value=335.0),
            24,
        )
        self.assertEqual(
            effective_cache_ttl_hours("Turtle", "N", "FR", 3.6, frost_shark_value=335.0),
            24,
        )
        self.assertEqual(
            effective_cache_ttl_hours("Cow", "Normal", "FR", 33.0, frost_shark_value=335.0),
            24,  # within ±20% of 0.1 * 335 = 33.5
        )
        self.assertEqual(
            effective_cache_ttl_hours("Wild Boar", "N", "R", 15.0, frost_shark_value=335.0),
            72,  # comfortably non-boundary
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = AuditStore(
                db_path=root / "data" / "auditor.db",
                audit_index_path=root / "data" / "audit-index.json",
                elvebredd_cache_path=root / "data" / "elvebredd-cache.json",
                persistent_connection=True,
            )
            try:
                store.initialize()
                t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
                store.upsert_cached_items(
                    [
                        {"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 335.0},
                        {"item": "Ant", "variant": "Normal", "potions": "NP", "shark_value": 0.45},
                        {"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 15.0},
                    ],
                    now=t0,
                )
                # At +48h: Frost Dragon FR and boundary Ant are EXPIRED; non-boundary Wild Boar is HIT
                t48 = t0 + timedelta(hours=48)
                self.assertEqual(
                    store.get_cached_item("Frost Dragon", "Normal", "FR", ttl_hours=24, stable_ttl_hours=72, frost_shark_value=335.0, now=t48)["status"],
                    "EXPIRED",
                )
                self.assertEqual(
                    store.get_cached_item("Ant", "Normal", "NP", ttl_hours=24, stable_ttl_hours=72, frost_shark_value=335.0, now=t48)["status"],
                    "EXPIRED",
                )
                self.assertEqual(
                    store.get_cached_item("Wild Boar", "N", "R", ttl_hours=24, stable_ttl_hours=72, frost_shark_value=335.0, now=t48)["status"],
                    "HIT",
                )
                # At +73h: Wild Boar expires too
                t73 = t0 + timedelta(hours=73)
                self.assertEqual(
                    store.get_cached_item("Wild Boar", "N", "R", ttl_hours=24, stable_ttl_hours=72, frost_shark_value=335.0, now=t73)["status"],
                    "EXPIRED",
                )
            finally:
                store.close()

    def test_price_bridge_websocket_instant_push_and_reconnect_catchup(self) -> None:
        import aiohttp
        from bot.elvebredd_client import ElvebreddClient
        from bot.price_bridge import PriceBridgeServer

        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                store = AuditStore(
                    db_path=root / "data" / "auditor.db",
                    audit_index_path=root / "data" / "audit-index.json",
                    elvebredd_cache_path=root / "data" / "elvebredd-cache.json",
                    persistent_connection=True,
                )
                store.initialize()
                bridge = PriceBridgeServer(
                    store=store,
                    host="127.0.0.1",
                    port=0,
                    token="ws-secret-token",
                )
                client = ElvebreddClient(
                    store,
                    SimpleNamespace(),  # type: ignore[arg-type]
                    price_bridge=bridge,
                    bridge_wait_seconds=5.0,
                )
                await bridge.start()
                base_http = f"http://127.0.0.1:{bridge.bound_port}"
                base_ws = f"ws://127.0.0.1:{bridge.bound_port}"

                try:
                    async with aiohttp.ClientSession() as session:
                        # Reject bad WS token with 401
                        with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
                            await session.ws_connect(f"{base_ws}/api/ws?token=wrong")
                        self.assertEqual(ctx.exception.status, 401)

                        # Queue a paused job while offline (simulates PC off)
                        jid = store.enqueue_job(channel_id="777", url=SAMPLE_URL, source_trigger="queue")
                        enq = store.enqueue_price_requests(
                            [{"item": "Dragonfruit Fox", "variant": "Normal", "potions": "NP"}]
                        )
                        store.mark_job_price_pending(jid, [enq[0]["item_key"]], "offline")

                        # Connect Firefox WS client -> immediately receives hello + queued job catch-up!
                        async with session.ws_connect(
                            f"{base_ws}/api/ws?token=ws-secret-token&client_id=firefox-test"
                        ) as ws:
                            hello = await ws.receive_json(timeout=2.0)
                            self.assertEqual(hello["type"], "hello")
                            pushed = await ws.receive_json(timeout=2.0)
                            self.assertEqual(pushed["type"], "jobs")
                            self.assertEqual(pushed["jobs"][0]["item"], "Dragonfruit Fox")

                            # Ready even with 0 calculator tabs open (auto-tab opens on demand)
                            self.assertTrue(bridge.is_ready_for_lookups)

                            await ws.send_json(
                                {
                                    "type": "results",
                                    "results": [
                                        {
                                            "item_key": pushed["jobs"][0]["item_key"],
                                            "item": "Dragonfruit Fox",
                                            "variant": "Normal",
                                            "potions": "NP",
                                            "shark_value": 2.25,
                                            "status": "ok",
                                        }
                                    ],
                                }
                            )
                            ack = await ws.receive_json(timeout=2.0)
                            self.assertEqual(ack["type"], "ack")
                            self.assertEqual(ack["requeued_jobs"], 1)

                            # Instant push during live resolve_items() call
                            resolve_task = asyncio.create_task(
                                client.resolve_items([], include_frost_baseline=True)
                            )
                            live_push = await ws.receive_json(timeout=2.0)
                            self.assertEqual(live_push["type"], "jobs")
                            self.assertEqual(live_push["jobs"][0]["item"], "Frost Dragon")
                            await ws.send_json(
                                {
                                    "type": "results",
                                    "results": [
                                        {
                                            "item_key": live_push["jobs"][0]["item_key"],
                                            "item": "Frost Dragon",
                                            "variant": "Normal",
                                            "potions": "FR",
                                            "shark_value": 335.0,
                                            "status": "ok",
                                        }
                                    ],
                                }
                            )
                            _ = await ws.receive_json(timeout=2.0)
                            resolved = await asyncio.wait_for(resolve_task, timeout=2.0)
                            self.assertEqual(resolved["frost_dragon|Normal|FR"]["shark_value"], 335.0)

                        # Status endpoint still reports cleanly after disconnect
                        async with session.get(
                            f"{base_http}/api/status",
                            headers={"Authorization": "Bearer ws-secret-token"},
                        ) as r:
                            st = await r.json()
                            self.assertEqual(st["ws_clients"], 0)
                finally:
                    await bridge.stop()
                    store.close()

        asyncio.run(_run())

    def test_ticket_fetcher_downloads_images_in_parallel(self) -> None:
        from bot.ticket_fetcher import DownloadedAttachment, TicketFetcher

        async def _run() -> None:
            fetcher = TicketFetcher(SimpleNamespace())  # type: ignore[arg-type]
            active = 0
            peak = 0

            async def _fake_dl(client, img_url: str) -> DownloadedAttachment:
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.05)
                active -= 1
                return DownloadedAttachment(
                    url=img_url,
                    filename="img.png",
                    status="VERIFIED",
                    content_type="image/png",
                    data=b"png",
                )

            fetcher._download_via_httpx = _fake_dl  # type: ignore[method-assign]
            try:
                urls = [f"https://cdn.discordapp.com/attachments/1/2/img{i}.png" for i in range(6)]
                out = await fetcher._download_images_parallel(urls, max_concurrency=4)
                self.assertEqual(len(out), 6)
                self.assertGreaterEqual(peak, 2)
                self.assertTrue(all(v.status == "VERIFIED" for v in out.values()))
            finally:
                await fetcher.close()

        asyncio.run(_run())

    def test_tickettool_base64_transcript_parser_and_attachments(self) -> None:
        import base64
        from bot.ticket_fetcher import TicketFetcher

        buf = io.BytesIO()
        Image.new("RGB", (32, 32), color=(40, 120, 200)).save(buf, format="PNG")
        inline_b64 = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        messages_payload = [
            {
                "id": "1001",
                "user_id": "557628352828014614",
                "username": "Ticket Tool",
                "nick": "Ticket Tool",
                "bot": True,
                "created": 1796809370000,
                "edited": None,
                "content": "<@1365565611362488340> Welcome <@&1131240920415748188>",
                "discordData": {
                    "1365565611362488340": {"name": "donor_one", "nick": "donor_one"},
                    "1131240920415748188": {"name": "Stocker"},
                },
                "embeds": [{"description": "Please run ?gform2"}],
                "attachments": [],
            },
            {
                "id": "1002",
                "user_id": "1365565611362488340",
                "username": "donor_one",
                "nick": "donor_one",
                "bot": False,
                "created": 1796809907000,
                "edited": 1796809920000,
                "content": "Prize: 1x Classic Trading Stand in <#1128033724638970057>",
                "discordData": {"1128033724638970057": {"name": "chat"}},
                "embeds": [],
                "attachments": [
                    {
                        "name": "proof.png",
                        "url": "",
                        "base64": inline_b64,
                    },
                    {
                        "name": "remote.jpg",
                        "url": "https://cdn.discordapp.com/attachments/1/2/remote.jpg",
                        "base64": "",
                    },
                ],
            },
            {
                "id": "1003",
                "user_id": "1309295502466220192",
                "username": "staff_one",
                "nick": "staff_one",
                "bot": False,
                "created": 1796886457000,
                "edited": None,
                "reference": {"channel": "1", "server": "2", "message": "1002"},
                "content": (
                    "Started: https://discord.com/channels/1128017896648491068/1171493032902787183/1580480809650102317 "
                    "Proof: https://discord.com/channels/1128017896648491068/1131385166238072883/1581946996602966076"
                ),
                "discordData": {},
                "embeds": [],
                "attachments": [],
            },
        ]
        encoded_msgs = base64.b64encode(json.dumps(messages_payload).encode("utf-8")).decode("ascii")
        b64_html = (
            "<Base-Transcript>"
            '<script src="https://tickettool.xyz/transcript/transcript.bundle.min.obv.js"></script>'
            f'<script type="text/javascript">let messages = "{encoded_msgs}";window.Convert(messages)</script>'
        )

        async def _run() -> None:
            fetcher = TicketFetcher(SimpleNamespace())  # type: ignore[arg-type]

            async def _fake_dl(client, img_url: str) -> DownloadedAttachment:
                return DownloadedAttachment(
                    url=img_url,
                    filename="remote.jpg",
                    status="EXPIRED_IMAGE",
                    error="HTTP 404",
                )

            fetcher._download_via_httpx = _fake_dl  # type: ignore[method-assign]
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    html_file = Path(tmp) / "transcript-demo.html"
                    html_file.write_text(b64_html, encoding="utf-8")
                    fetched = await fetcher.fetch_from_html_file(
                        html_file,
                        "https://cdn.discordapp.com/attachments/1/2/transcript-demo.html",
                    )
                    parsed = parse_transcript(fetched)
                    self.assertEqual(len(parsed.messages), 3)
                    self.assertIn("@donor_one", parsed.messages[0].text)
                    self.assertIn("@Stocker", parsed.messages[0].text)
                    self.assertIn("#chat", parsed.messages[1].text)
                    self.assertTrue(parsed.messages[1].is_edited)
                    self.assertEqual(parsed.messages[2].reply_to, "M2")
                    self.assertEqual(len(parsed.launch_links), 1)
                    self.assertEqual(parsed.launch_links[0].category, "DROP")
                    self.assertEqual(len(parsed.proofs_links), 1)
                    self.assertEqual(parsed.proofs_links[0].category, "GW_PROOFS")
                    self.assertEqual(len(parsed.processed_images), 2)
                    statuses = {img.filename: img.status for img in parsed.processed_images}
                    self.assertEqual(statuses["proof.png"], "VERIFIED")
                    self.assertEqual(statuses["remote.jpg"], "EXPIRED_IMAGE")
            finally:
                await fetcher.close()

        asyncio.run(_run())

    def test_item_matcher_fuzzy_scoring_queries_and_alias_safety(self) -> None:
        from bot.item_matcher import (
            evaluate_candidates,
            generate_search_queries,
            is_safe_to_learn_alias,
            resolve_curated_alias,
        )

        self.assertEqual(resolve_curated_alias("ssbd"), "Strawberry Shortcake Bat Dragon")
        self.assertEqual(resolve_curated_alias("Classic Trading Stand"), "Classic Trade Stand")
        self.assertIsNone(resolve_curated_alias("stand"))

        # Multi-query generation breaks non-exact wording into stemmed phrase + sub-phrases + tokens
        queries = generate_search_queries("Deluxe Trading Stand", search_hints=["Deluxe Trade Stand"])
        self.assertIn("Deluxe Trade Stand", queries)
        self.assertTrue(any("trade" in q.lower() for q in queries))
        self.assertLessEqual(len(queries), 6)

        # High-confidence fuzzy match resolves without needing exact catalog wording
        dec = evaluate_candidates(
            "Deluxe Trading Stand",
            [
                {"alt": "Deluxe Trade Stand", "data_type": "toys", "query_used": "trade stand"},
                {"alt": "Lemonade Stand", "data_type": "toys", "query_used": "stand"},
                {"alt": "Hotdog Stand", "data_type": "toys", "query_used": "stand"},
            ],
        )
        self.assertEqual(dec.mode, "high_fuzzy")
        self.assertIsNotNone(dec.winner)
        self.assertEqual(dec.winner.name, "Deluxe Trade Stand")

        # Ambiguous generic word returns "ambiguous" with ranked candidates instead of blind guess
        amb = evaluate_candidates(
            "stand",
            [
                {"alt": "Classic Trade Stand", "data_type": "toys"},
                {"alt": "Lemonade Stand", "data_type": "toys"},
                {"alt": "Hotdog Stand", "data_type": "toys"},
            ],
        )
        self.assertEqual(amb.mode, "ambiguous")
        self.assertIsNone(amb.winner)
        self.assertEqual(len(amb.candidates), 3)

        # Alias learning safety: unambiguous multi-word typo allowed; generic shorthand rejected
        self.assertTrue(
            is_safe_to_learn_alias(
                "Deluxe Trading Stand",
                "Deluxe Trade Stand",
                match_mode="high_fuzzy",
            )
        )
        self.assertFalse(
            is_safe_to_learn_alias(
                "stand",
                "Classic Trade Stand",
                match_mode="gemini_high",
                is_generic_shorthand=True,
            )
        )
        self.assertFalse(is_safe_to_learn_alias("bat", "Bat Dragon", match_mode="gemini_high"))

    def test_price_bridge_ws_disambiguation_roundtrip_and_uncertain_failure(self) -> None:
        import aiohttp
        from bot.llm_auditor import ItemDisambiguationResult
        from bot.price_bridge import PriceBridgeServer

        async def _run() -> None:
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                root = Path(td)
                store = AuditStore(
                    db_path=root / "auditor.db",
                    audit_index_path=root / "audit-index.json",
                    elvebredd_cache_path=root / "elvebredd-cache.json",
                    persistent_connection=True,
                )
                store.initialize()

                disamb_calls: list[dict[str, object]] = []
                failed_alerts: list[dict[str, object]] = []

                async def _fake_disambiguate(
                    *,
                    raw_item: str,
                    variant: str,
                    potions: str,
                    candidates: list[dict[str, object]],
                    context_snippet: str = "",
                ) -> ItemDisambiguationResult:
                    disamb_calls.append({"raw_item": raw_item, "context": context_snippet, "count": len(candidates)})
                    if raw_item.lower() == "choc bat":
                        return ItemDisambiguationResult(
                            selected_name="Chocolate Chip Bat Dragon",
                            confidence="HIGH",
                            is_generic_shorthand=False,
                            reason="Matched from ticket context.",
                        )
                    return ItemDisambiguationResult(
                        selected_name=None,
                        confidence="LOW",
                        is_generic_shorthand=True,
                        reason="Uncertain which stand the donor meant.",
                    )

                async def _on_failed(items: list[dict[str, object]]) -> None:
                    failed_alerts.extend(items)

                bridge = PriceBridgeServer(
                    store=store,
                    host="127.0.0.1",
                    port=0,
                    token="disamb-token",
                    on_disambiguate_item=_fake_disambiguate,
                    on_price_permanently_failed=_on_failed,
                )
                await bridge.start()
                try:
                    base_ws = f"ws://127.0.0.1:{bridge.bound_port}/api/ws?token=disamb-token&client_id=ff-v21"

                    # Enqueue one disambiguatable shorthand + one genuinely uncertain item
                    store.enqueue_price_requests(
                        [
                            {
                                "item": "choc bat",
                                "variant": "Normal",
                                "potions": "FR",
                                "search_hints": ["Chocolate Chip Bat Dragon"],
                                "context_snippet": "M4: giving away fr choc bat dragon",
                            }
                        ]
                    )

                    async with aiohttp.ClientSession() as session:
                        async with session.ws_connect(base_ws) as ws:
                            hello = await ws.receive_json(timeout=2.0)
                            self.assertEqual(hello["type"], "hello")

                            first_push = await ws.receive_json(timeout=2.0)
                            self.assertEqual(first_push["type"], "jobs")
                            job = first_push["jobs"][0]
                            self.assertEqual(job["item"], "choc bat")
                            self.assertEqual(job["search_hints"], ["Chocolate Chip Bat Dragon"])
                            self.assertIsNone(job["exact_target"])

                            # Extension reports ambiguous candidates -> VPS runs Gemini -> immediately pushes exact_target
                            await ws.send_json(
                                {
                                    "type": "results",
                                    "client_id": "ff-v21",
                                    "results": [
                                        {
                                            "item_key": job["item_key"],
                                            "item": "choc bat",
                                            "variant": "Normal",
                                            "potions": "FR",
                                            "status": "ambiguous",
                                            "candidates": [
                                                {"name": "Chocolate Chip Bat Dragon", "type": "pets", "score": 0.72},
                                                {"name": "Strawberry Shortcake Bat Dragon", "type": "pets", "score": 0.61},
                                            ],
                                        }
                                    ],
                                }
                            )
                            ack1 = await ws.receive_json(timeout=2.0)
                            self.assertEqual(ack1["type"], "ack")
                            self.assertEqual(ack1["disambiguated_requeued"], 1)

                            second_push = await ws.receive_json(timeout=2.0)
                            self.assertEqual(second_push["type"], "jobs")
                            self.assertEqual(second_push["jobs"][0]["exact_target"], "Chocolate Chip Bat Dragon")

                            # Extension clicks exact_target and returns price
                            await ws.send_json(
                                {
                                    "type": "results",
                                    "client_id": "ff-v21",
                                    "results": [
                                        {
                                            "item_key": job["item_key"],
                                            "item": "choc bat",
                                            "variant": "Normal",
                                            "potions": "FR",
                                            "shark_value": 12.5,
                                            "matched_name": "Chocolate Chip Bat Dragon",
                                            "match_mode": "gemini_high",
                                            "status": "ok",
                                        }
                                    ],
                                }
                            )
                            ack2 = await ws.receive_json(timeout=2.0)
                            self.assertEqual(ack2["resolved"], 1)

                            # Both requested & canonical keys cached
                            hit_canon = store.get_cached_item("Chocolate Chip Bat Dragon", "Normal", "FR")
                            self.assertEqual(hit_canon["status"], "HIT")
                            self.assertEqual(hit_canon["entry"]["shark_value"], 12.5)

                            # Now test uncertain item -> pauses with candidate suggestions saved
                            store.enqueue_price_requests([{"item": "mystery stand", "variant": "Normal", "potions": "NP"}])
                            await bridge.push_pending_jobs()
                            uncertain_push = await ws.receive_json(timeout=2.0)
                            ujob = uncertain_push["jobs"][0]
                            await ws.send_json(
                                {
                                    "type": "results",
                                    "client_id": "ff-v21",
                                    "results": [
                                        {
                                            "item_key": ujob["item_key"],
                                            "item": "mystery stand",
                                            "variant": "Normal",
                                            "potions": "NP",
                                            "status": "ambiguous",
                                            "candidates": [
                                                {"name": "Classic Trade Stand", "type": "toys", "score": 0.65},
                                                {"name": "Lemonade Stand", "type": "toys", "score": 0.62},
                                            ],
                                        }
                                    ],
                                }
                            )
                            ack3 = await ws.receive_json(timeout=2.0)
                            self.assertEqual(ack3["permanently_failed"], 1)
                            self.assertEqual(len(failed_alerts), 1)
                            self.assertIn("Classic Trade Stand", str(failed_alerts[0].get("candidates_json") or ""))
                finally:
                    await bridge.stop()
                    store.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()

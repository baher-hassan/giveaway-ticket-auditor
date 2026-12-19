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
            with tempfile.TemporaryDirectory() as td:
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
            with tempfile.TemporaryDirectory() as td:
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
            with tempfile.TemporaryDirectory() as td:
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
            with tempfile.TemporaryDirectory() as td:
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
                bot.store.initialize()

                # Command tree hash is deterministic and sensitive to guild target
                h1 = compute_command_tree_hash(bot.tree, 123)
                h2 = compute_command_tree_hash(bot.tree, 123)
                h3 = compute_command_tree_hash(bot.tree, 999)
                self.assertEqual(h1, h2)
                self.assertNotEqual(h1, h3)

                # Heartbeat only writes when ready + worker alive
                self.assertFalse(bot.write_heartbeat(now_ts=1000.0))
                bot.is_ready = lambda: True  # type: ignore[method-assign]
                bot.is_closed = lambda: False  # type: ignore[method-assign]
                bot._worker_task = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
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

                now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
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

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()

"""Unit tests for weekly Cairo staff feedback core logic, storage, templates, and commands."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord import app_commands

from bot.config import BotConfig
from bot.discord_bot import compute_command_tree_hash
from bot.feedback_command import FeedbackDraftState, FeedbackPreviewView, register_feedback_commands
from bot.feedback_core import (
    DEFAULT_FEEDBACK_TEMPLATE,
    build_weekly_leaderboard,
    compute_cairo_week_window,
    parse_giveaway_boat_embed,
    parse_transcript_timestamp_to_utc,
    render_feedback_template,
    templatize_feedback_message,
)
from bot.storage import AuditStore


class TestCairoWeekWindow(unittest.TestCase):
    def test_saturday_night_and_sunday_before_2am_same_week_then_rollover(self) -> None:
        # Saturday 2026-12-26 23:30 Cairo (UTC+2 -> 21:30 UTC)
        sat_night = datetime(2026, 12, 26, 21, 30, tzinfo=timezone.utc)
        # Sunday 2026-12-27 01:00 Cairo (23:00 UTC on Dec 26) — before 2 AM rollover
        sun_1am = datetime(2026, 12, 26, 23, 0, tzinfo=timezone.utc)
        # Sunday 2026-12-27 02:05 Cairo (00:05 UTC on Dec 27) — rolls to next week!
        sun_205am = datetime(2026, 12, 27, 0, 5, tzinfo=timezone.utc)

        w_sat = compute_cairo_week_window(sat_night)
        w_1am = compute_cairo_week_window(sun_1am)
        w_205 = compute_cairo_week_window(sun_205am)

        self.assertEqual(w_sat.week_key, "2026-12-26")
        self.assertEqual(w_sat.period_label, "20/12 - 26/12")
        self.assertEqual(w_sat, w_1am)
        self.assertEqual(w_205.week_key, "2027-01-02")
        self.assertEqual(w_205.period_label, "27/12 - 02/01")
        self.assertEqual(w_sat.end_utc_iso, w_205.start_utc_iso)

    def test_week_offset_and_zero_overlap(self) -> None:
        ref = datetime(2026, 12, 21, 20, 30, tzinfo=timezone.utc)  # Monday Dec 21 22:30 Cairo
        current = compute_cairo_week_window(ref, week_offset=0)
        prev = compute_cairo_week_window(ref, week_offset=-1)
        nxt = compute_cairo_week_window(ref, week_offset=1)

        self.assertEqual(current.week_key, "2026-12-26")
        self.assertEqual(current.period_label, "20/12 - 26/12")
        self.assertEqual(current.start_utc_iso, "2026-12-19T22:00:00Z")
        self.assertEqual(current.end_utc_iso, "2026-12-26T22:00:00Z")
        self.assertEqual(nxt.period_label, "27/12 - 02/01")
        self.assertEqual(prev.end_utc_iso, current.start_utc_iso)
        self.assertEqual(current.end_utc_iso, nxt.start_utc_iso)

    def test_egypt_dst_summer_transition_boundary(self) -> None:
        # Egypt summer time (EEST = UTC+3) in August 2026
        aug_sat = datetime(2026, 8, 1, 20, 30, tzinfo=timezone.utc)  # 23:30 EEST Sat Aug 1
        win = compute_cairo_week_window(aug_sat)
        self.assertEqual(win.week_key, "2026-08-01")
        self.assertEqual(win.period_label, "26/07 - 01/08")
        # End is Sun 2026-08-02 00:00 EEST == Sat 2026-08-01 21:00 UTC
        self.assertEqual(win.end_utc_iso, "2026-08-01T21:00:00Z")


class TestTimestampAndGiveawayBoatParsing(unittest.TestCase):
    def test_parse_transcript_timestamps(self) -> None:
        # Ticket Tool naive timestamp rendered in Playwright UTC
        self.assertEqual(
            parse_transcript_timestamp_to_utc("Dec 13, 2026 12:12 PM", tz_id="UTC"),
            "2026-12-13T12:12:00Z",
        )
        # Fixed offset +2 (Cairo winter)
        self.assertEqual(
            parse_transcript_timestamp_to_utc("Dec 13, 2026 12:12 PM", tz_offset_hours=2),
            "2026-12-13T10:12:00Z",
        )
        # Explicit ISO-8601 Z
        self.assertEqual(
            parse_transcript_timestamp_to_utc("2026-12-15T18:30:00Z"),
            "2026-12-15T18:30:00Z",
        )
        self.assertIsNone(parse_transcript_timestamp_to_utc("not a date"))

    def test_parse_giveaway_boat_embed(self) -> None:
        msg = SimpleNamespace(
            embeds=[
                SimpleNamespace(
                    title=None,
                    author=SimpleNamespace(name="alwaysmars's Messages"),
                    description=(
                        "Messages Sent:\n\n"
                        "Today: **74**\n"
                        "This Week: **151**\n"
                        "This Month: **2,156**\n"
                        "Total: **193,697**"
                    ),
                    fields=[],
                )
            ]
        )
        snap = parse_giveaway_boat_embed(msg)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.staff_display, "alwaysmars")
        self.assertEqual(snap.staff_key, "alwaysmars")
        self.assertEqual(snap.today_count, 74)
        self.assertEqual(snap.week_count, 151)
        self.assertEqual(snap.month_count, 2156)
        self.assertEqual(snap.total_count, 193697)

    def test_parse_giveaway_boat_curly_apostrophe_and_invalid(self) -> None:
        curly_msg = SimpleNamespace(
            embeds=[
                SimpleNamespace(
                    title="Damian’s Messages",
                    author=None,
                    description="This Week: 2,164\nTotal: 50,000",
                    fields=[],
                )
            ]
        )
        snap = parse_giveaway_boat_embed(curly_msg)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.staff_display, "Damian")
        self.assertEqual(snap.week_count, 2164)
        self.assertIsNone(snap.today_count)

        invalid_msg = SimpleNamespace(
            embeds=[SimpleNamespace(title="Giveaway Winner!", author=None, description="Congrats!", fields=[])]
        )
        self.assertIsNone(parse_giveaway_boat_embed(invalid_msg))


class TestLeaderboardAndAttribution(unittest.TestCase):
    def _make_store_and_tmp(self) -> tuple[tempfile.TemporaryDirectory[str], AuditStore, Path]:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        (root / "audits").mkdir(parents=True, exist_ok=True)
        (root / "data").mkdir(parents=True, exist_ok=True)
        store = AuditStore(
            db_path=root / "data" / "auditor.db",
            audit_index_path=root / "data" / "audit-index.json",
            elvebredd_cache_path=root / "data" / "elvebredd-cache.json",
            transcript_tz_id="UTC",
        )
        store.initialize()
        return tmp, store, root

    def test_primary_staff_only_and_relative_scoring_normal_week(self) -> None:
        tmp, store, root = self._make_store_and_tmp()
        try:
            mars = store.upsert_staff_member(display_name="Mars", aliases=["alwaysmars"])
            vani = store.upsert_staff_member(display_name="Vani", aliases=["vaniax"])
            ian = store.upsert_staff_member(display_name="Ian", aliases=["damian"])
            milly = store.upsert_staff_member(display_name="Milly", aliases=["milly_x"])

            # 6 tickets total across 4 active staff => normal week (6 > 4):
            # Mars: 3 (10), Vani: 2 (8.5), Ian: 1 (6.5), Milly: 0 (0)
            # Note: co-staff listed as staff[1] MUST NOT receive credit or mistakes.
            sample_audits = [
                ("101", ["alwaysmars", "milly_x"], 0, 1, "https://discord.com/channels/1/2/101"),
                ("102", ["alwaysmars"], 0, 0, "https://discord.com/channels/1/2/102"),
                ("103", ["alwaysmars"], 0, 0, "https://discord.com/channels/1/2/103"),
                ("104", ["vaniax", "damian"], 1, 0, "https://discord.com/channels/1/2/104"),
                ("105", ["vaniax"], 0, 0, "https://discord.com/channels/1/2/105"),
                ("106", ["damian"], 0, 0, "https://discord.com/channels/1/2/106"),
            ]
            for cid, staff_names, crit, minor, plink in sample_audits:
                jpath = root / "audits" / f"{cid}.json"
                rule_results = []
                if crit:
                    rule_results.append(
                        {"rule_id": "R6", "severity": "CRITICAL", "status": "FAIL", "reason": "Wrong claim time."}
                    )
                if minor:
                    rule_results.append(
                        {"rule_id": "R15", "severity": "MINOR", "status": "FAIL", "reason": "Didn't notify host."}
                    )
                record = {
                    "ticket": {
                        "channel_id": cid,
                        "url": f"https://tickettool.xyz/transcript/{cid}",
                        "slug": f"t-{cid}",
                        "closed_at": "Dec 15, 2026 12:00 PM",
                        "staff": [{"username": u} for u in staff_names],
                        "posted_link": plink,
                    },
                    "verdict": {
                        "overall": "FAIL" if crit else ("MINOR_FAIL" if minor else "PASS"),
                        "critical_fails": crit,
                        "minor_fails": minor,
                    },
                    "audit_meta": {"audited_at": "2026-12-20T00:00:00Z"},
                    "rule_results": rule_results,
                }
                jpath.write_text(json.dumps(record), encoding="utf-8")
                store.record_audit_result(record=record, json_path=jpath)

            window = compute_cairo_week_window(datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc))
            audits = store.get_audits_in_utc_window(window.start_utc_iso, window.end_utc_iso)
            self.assertEqual(len(audits), 6)

            lb = build_weekly_leaderboard(
                audits=audits,
                roster=store.list_staff_members(),
                project_root=root,
            )
            self.assertFalse(lb.is_low_volume)
            self.assertEqual(lb.total_tickets, 6)
            self.assertEqual(lb.max_tickets, 3)

            m_entry = lb.find_entry(staff_id=mars["id"])
            v_entry = lb.find_entry(staff_id=vani["id"])
            i_entry = lb.find_entry(staff_id=ian["id"])
            l_entry = lb.find_entry(staff_id=milly["id"])
            assert m_entry and v_entry and i_entry and l_entry

            self.assertEqual((m_entry.ticket_count, m_entry.tickets_score, m_entry.handling_score), (3, 10.0, 9.0))
            self.assertEqual((v_entry.ticket_count, v_entry.tickets_score, v_entry.handling_score), (2, 8.5, 8.0))
            self.assertEqual((i_entry.ticket_count, i_entry.tickets_score, i_entry.handling_score), (1, 6.5, 10.0))
            self.assertEqual((l_entry.ticket_count, l_entry.tickets_score, l_entry.handling_score), (0, 0.0, "N/A"))

            # Verify inline giveaway links in mistake bullets
            self.assertTrue(any("[Giveaway](https://discord.com/channels/1/2/101)" in b for b in m_entry.mistake_bullets))
            self.assertTrue(any("[Giveaway](https://discord.com/channels/1/2/104)" in b for b in v_entry.mistake_bullets))
            self.assertEqual(i_entry.mistake_bullets, [])
            self.assertEqual(l_entry.mistake_bullets, [])
        finally:
            store.close()
            tmp.cleanup()

    def test_low_volume_week_and_ties(self) -> None:
        roster = [
            {"id": i, "display_name": f"Staff{i}", "aliases": [], "active": 1}
            for i in range(1, 7)
        ]
        # 3 tickets total across 6 active staff -> low-volume week; 3 tied at 1 ticket get 10/10, 3 at 0 get 7/10
        # Include a non-roster staff audit ("tqshh") — must be completely ignored!
        audits = [
            {"channel_id": str(i), "staff_json": json.dumps([f"Staff{i}"]), "critical_fails": 0, "minor_fails": 0}
            for i in (1, 2, 3)
        ] + [
            {"channel_id": "99", "staff_json": json.dumps(["tqshh"]), "critical_fails": 1, "minor_fails": 0}
        ]
        lb = build_weekly_leaderboard(audits=audits, roster=roster)
        self.assertTrue(lb.is_low_volume)
        self.assertEqual(lb.total_tickets, 3)
        self.assertEqual(lb.active_staff_count, 6)
        self.assertIsNone(lb.find_entry(staff_key="tqshh"))
        for i in (1, 2, 3):
            e = lb.find_entry(staff_id=i)
            assert e is not None
            self.assertEqual(e.tickets_score, 10.0)
        for i in (4, 5, 6):
            e = lb.find_entry(staff_id=i)
            assert e is not None
            self.assertEqual(e.tickets_score, 7.0)
            self.assertEqual(e.handling_score, "N/A")

    def test_storage_backfills_closed_at_and_posted_link_from_json(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        audits_dir = root / "audits"
        data_dir = root / "data"
        audits_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        jpath = audits_dir / "999.json"
        jpath.write_text(
            json.dumps(
                {
                    "ticket": {
                        "channel_id": "999",
                        "closed_at": "Dec 15, 2026 12:12 PM",
                        "posted_link": "https://discord.com/channels/1/2/999",
                    }
                }
            ),
            encoding="utf-8",
        )
        # Seed legacy row without ticket_closed_at / posted_link
        import sqlite3

        db_path = data_dir / "auditor.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE audits (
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
            )
            """
        )
        conn.execute(
            """
            INSERT INTO audits (channel_id, url, verdict, staff_json, json_path, audited_at, created_at)
            VALUES ('999', 'https://tickettool.xyz/999', 'PASS', '["alwaysmars"]', ?, '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')
            """,
            (str(jpath),),
        )
        conn.commit()
        conn.close()

        store = AuditStore(
            db_path=db_path,
            audit_index_path=data_dir / "audit-index.json",
            elvebredd_cache_path=data_dir / "elvebredd-cache.json",
            transcript_tz_id="UTC",
        )
        try:
            store.initialize()
            row = store.get_audit("999")
            assert row is not None
            self.assertEqual(row["ticket_closed_at"], "2026-12-15T12:12:00Z")
            self.assertEqual(row["posted_link"], "https://discord.com/channels/1/2/999")
        finally:
            store.close()
            tmp.cleanup()


class TestPasteToTemplate(unittest.TestCase):
    def test_tod_layout_with_custom_emojis_round_trip(self) -> None:
        raw = (
            "# Milly's Stocker Review (18/07 - 01/08) 🍪\n"
            "<:star1:111> **Weekly Giveaway:** ✅\n"
            "<:star2:222> **Weekly Messages:** ~2000 ▸ 10/10\n"
            "<:star3:333> **Weekly Tickets:** 5 ▸ 9/10\n"
            "<:star4:444> **Participation & Teamwork:** 10/10\n"
            "<:star5:555> **Ticket Handling:** 10/10\n"
            "<:star6:666> **Additional Comments:** Good jobb\n"
            "<:star7:777> **Next feedback:** <t:1785628800:R>\n"
            "<@987654321012345678>"
        )
        tpl, detected = templatize_feedback_message(raw)
        for ph in ("name", "date_range", "weekly_giveaway", "messages", "messages_score", "tickets", "tickets_score", "participation_score", "handling_score", "comments", "next_feedback", "mention"):
            self.assertIn(ph, detected, f"Missing detected placeholder {ph} in:\n{tpl}")
        # Preserve custom emojis & separator
        self.assertIn("<:star1:111>", tpl)
        self.assertIn("<:star7:777>", tpl)
        self.assertIn("▸", tpl)

        rendered = render_feedback_template(
            tpl,
            {
                "name": "Ian",
                "date_range": "12/12 - 19/12",
                "weekly_giveaway": "✅",
                "messages": "1,400",
                "messages_score": "10",
                "tickets": "0",
                "tickets_score": "7",
                "participation_score": "10",
                "handling_score": "N/A",
                "comments": "Slow week!",
                "next_feedback": "<t:1798322400:R>",
                "mention": "<@123456789012345678>",
            },
        )
        self.assertIn("# Ian's Stocker Review (12/12 - 19/12) 🍪", rendered)
        self.assertIn("<:star5:555> **Ticket Handling:** N/A", rendered)
        self.assertNotIn("N/A/10", rendered)

    def test_tas_layout_multiline_comments_and_giveaway_link(self) -> None:
        raw = (
            "# Ian’s Stocker Feedback 💀\n"
            "➡ <@555555555555555555> (24/10 - 31/10) 🎃\n\n"
            "<:wstar:999> **Weekly Giveaway:** ✅ [here](https://discord.com/channels/1/2/3)\n"
            "<:wstar:999> **Weekly Messages:** 900 - 10/10\n"
            "<:wstar:999> **Tickets Taken:** 1 - 7/10\n"
            "<:wstar:999> **Ticket Handling:** 5/10\n"
            "<:wstar:999> **Participation & Teamwork:** 8/10\n"
            "<:wstar:999> **Additional Comments:** Hi, please pay close attention to your tickets.\n"
            "This is a second wrapped line of feedback.\n\n"
            "Next feedback: Saturday"
        )
        tpl, detected = templatize_feedback_message(raw)
        self.assertIn("name", detected)
        self.assertIn("mention", detected)
        self.assertIn("date_range", detected)
        self.assertIn("comments", detected)
        self.assertIn("next_feedback", detected)
        self.assertNotIn("second wrapped line", tpl)
        self.assertIn("<:wstar:999>", tpl)
        self.assertIn("{messages} - {messages_score}/10", tpl)
        self.assertIn("{tickets} - {tickets_score}/10", tpl)

    def test_custom_emoji_arrow_separator_replaces_hardcoded_counts(self) -> None:
        saved_tpl = (
            "# {name}'s Stocker Review ({date_range}) 🍪\n"
            "<a:dc_star_orange:1115366324923793560>**Weekly Messages:** ~2000 <:Arrow:1277776308000129065> {messages_score}/10\n"
            "<a:dc_star_pink:1115366320444289055>**Weekly Tickets:** 5 <:Arrow:1277776308000129065> {tickets_score}/10\n"
            "<a:dc_star_yellow:1032667566486851655>**Additional Comments:** {comments}\n"
            "-# {mention}"
        )
        converted, detected = templatize_feedback_message(saved_tpl)
        self.assertIn("messages", detected)
        self.assertIn("tickets", detected)
        self.assertIn("{messages} <:Arrow:1277776308000129065> {messages_score}/10", converted)
        self.assertIn("{tickets} <:Arrow:1277776308000129065> {tickets_score}/10", converted)
        self.assertNotIn("~2000", converted)
        self.assertNotIn(" 5 ", converted)

        rendered = render_feedback_template(
            converted,
            {
                "name": "Vani",
                "date_range": "20/12 - 26/12",
                "messages": "229",
                "messages_score": "8",
                "tickets": "2",
                "tickets_score": "10",
                "comments": "Good job!",
                "mention": "@Vani",
            },
        )
        self.assertIn("229 <:Arrow:1277776308000129065> 8/10", rendered)
        self.assertIn("2 <:Arrow:1277776308000129065> 10/10", rendered)


class TestCommandRegistrationAndLogging(unittest.TestCase):
    def test_commands_register_and_hash_cleanly(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        store = AuditStore(
            db_path=root / "auditor.db",
            audit_index_path=root / "audit-index.json",
            elvebredd_cache_path=root / "elvebredd-cache.json",
        )
        store.initialize()
        cfg = BotConfig(
            project_root=root,
            discord_bot_token="x",
            private_guild_id=123,
            audit_log_channel_id=456,
            queue_channel_id=0,
            allowed_user_ids=frozenset({1}),
            gemini_api_key="x",
            gemini_model="gemini-2.5-flash",
            gemini_rpm_limit=10,
            gemini_rpd_limit=250,
            gemini_escalation_model=None,
            enable_context_cache=False,
            tickettool_auth_state=root / "auth.json",
            playwright_headless=True,
            tickettool_cooldown_seconds=0.0,
            elvebredd_cooldown_seconds=0.0,
            sqlite_db_path=root / "auditor.db",
            local_timezone_offset_hours=0.0,
            log_level="INFO",
            feedback_log_channel_id=1584643046308323482,
        )
        intents = discord.Intents.none()
        client = discord.Client(intents=intents)
        tree = app_commands.CommandTree(client)

        register_feedback_commands(
            tree,
            store=store,
            config=cfg,
            llm=None,
            is_allowed=lambda uid: uid == 1,
            get_feedback_log_channel=AsyncMock(return_value=None),
        )
        names = {c.name for c in tree.get_commands()}
        self.assertTrue({"Capture Messages", "staff", "feedback-template", "feedback", "feedback-config"}.issubset(names))
        staff_cmd = tree.get_command("staff")
        self.assertIsInstance(staff_cmd, app_commands.Command)
        assert staff_cmd is not None
        self.assertEqual(len(staff_cmd._params), 0)
        fb_cmd = tree.get_command("feedback")
        assert fb_cmd is not None
        self.assertNotIn("cairo", fb_cmd.description.lower())
        digest = compute_command_tree_hash(tree, 123)
        self.assertEqual(len(digest), 64)

        # Verify autocomplete returns ONLY roster members (no "(audit)" entries like tqshh)
        async def _check_autocomplete() -> None:
            store.upsert_staff_member(display_name="Vani", aliases=["vaniax"])
            store.upsert_staff_member(display_name="Mars", aliases=["alwaysmars"])
            jpath = root / "audits"
            jpath.mkdir(exist_ok=True)
            for idx, uname in enumerate(("vaniax", "alwaysmars", "tqshh"), start=1):
                rec = {
                    "ticket": {
                        "channel_id": str(idx),
                        "url": f"https://tickettool.xyz/{idx}",
                        "closed_at": "Dec 21, 2026 12:00 PM",
                        "staff": [{"username": uname}],
                    },
                    "verdict": {"overall": "PASS", "critical_fails": 0, "minor_fails": 0},
                    "audit_meta": {"audited_at": "2026-12-21T12:00:00Z"},
                }
                store.record_audit_result(record=rec, json_path=jpath / f"{idx}.json")
            ac_cb = fb_cmd._params["staff"].autocomplete  # type: ignore[attr-defined]
            choices = await ac_cb(MagicMock(), "")
            labels = [c.name for c in choices]
            self.assertEqual(sorted(labels), ["Mars [alwaysmars]", "Vani [vaniax]"])
            self.assertFalse(any("tqshh" in lbl.lower() for lbl in labels), labels)

        asyncio.run(_check_autocomplete())
        store.close()
        tmp.cleanup()

    def test_confirm_and_log_posts_to_feedback_channel_and_persists_history(self) -> None:
        async def _run() -> None:
            tmp = tempfile.TemporaryDirectory()
            root = Path(tmp.name)
            store = AuditStore(
                db_path=root / "auditor.db",
                audit_index_path=root / "audit-index.json",
                elvebredd_cache_path=root / "elvebredd-cache.json",
            )
            store.initialize()
            try:
                window = compute_cairo_week_window(datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc))
                lb = build_weekly_leaderboard(
                    audits=[
                        {"channel_id": "1", "staff_json": '["mars"]', "critical_fails": 0, "minor_fails": 0}
                    ],
                    roster=[{"id": 1, "display_name": "Mars", "aliases": ["mars"], "active": 1}],
                )
                entry = lb.find_entry(staff_id=1)
                assert entry is not None
                state = FeedbackDraftState(
                    staff_id=1,
                    display_name="Mars",
                    discord_user_id=111222333,
                    window=window,
                    leaderboard=lb,
                    entry=entry,
                    template_text=DEFAULT_FEEDBACK_TEMPLATE,
                    weekly_giveaway=True,
                    weekly_giveaway_link=None,
                    messages_count=865,
                    messages_captured_at="2026-12-19T20:00:00Z",
                    messages_score=9.0,
                    tickets_score=10.0,
                    handling_score=10.0,
                    participation_score=10.0,
                    comments="Great work!",
                )
                fake_channel = MagicMock()
                fake_channel.send = AsyncMock(
                    return_value=SimpleNamespace(id=777888, jump_url="https://discord.com/channels/1/1584643046308323482/777888")
                )
                view = FeedbackPreviewView(
                    owner_id=42,
                    state=state,
                    store=store,
                    llm=None,
                    get_feedback_log_channel=AsyncMock(return_value=fake_channel),
                )
                interaction = MagicMock()
                interaction.user = SimpleNamespace(id=42)
                interaction.response.defer = AsyncMock()
                interaction.edit_original_response = AsyncMock()

                await view._on_confirm(interaction)

                fake_channel.send.assert_awaited_once()
                self.assertTrue(state.logged)
                self.assertTrue(view.confirm_btn.disabled)
                self.assertEqual(state.log_jump_url, "https://discord.com/channels/1/1584643046308323482/777888")
                self.assertNotIn("cairo", (state.build_embed().footer.text or "").lower())
            finally:
                store.close()
                tmp.cleanup()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()

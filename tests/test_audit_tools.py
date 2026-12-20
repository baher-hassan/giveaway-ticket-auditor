#!/usr/bin/env python3
"""Unit tests for scripts/audit_tools.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import audit_tools as at  # noqa: E402

SAMPLE_URL = (
    "https://tickettool.xyz/transcript/v1/1491267538418663434/1583306609730519060/"
    "transcript-peewag.html/6b25e8b0/6b249730/eadf89c5704f86f8bcecc4cef8e3b57c91334fbb2adbc4d8f9fd475d2d4d5eb2"
)


def _make_base_record(
    channel_id: str = "1583306609730519060",
    rule_overrides: dict[str, tuple[str, str]] | None = None,
    overall: str = "PASS",
) -> dict:
    statuses = {
        "R1": ("PASS", "Complete form."),
        "R2": ("PASS", "Inventory verified."),
        "R3": ("PASS", "Matches VIP Giveaway."),
        "R4": ("PASS", "Duration 4d within 7d."),
        "R5": ("PASS", "Claim time 24h valid."),
        "R6": ("NOT_VISIBLE_IN_TRANSCRIPT", "Level not shown; computable triggers false."),
        "R7": ("PASS", "No banned requirements."),
        "R8": ("PASS", "Same-day Discord consent verified."),
        "R9": ("NOT_APPLICABLE", "Not a drawing."),
        "R10": ("NOT_APPLICABLE", "No profile/status requirement."),
        "R11": ("NOT_APPLICABLE", "No appreciation requirement."),
        "R12": ("PASS", "Channel and quotes specified."),
        "R13": ("PASS", "Proportionate requirement."),
        "R14": ("PASS", "2 bypassers <= 5."),
        "R15": ("PASS", "Posted in #giveaways."),
    }
    if rule_overrides:
        statuses.update(rule_overrides)

    rule_results = [
        {
            "rule_id": rid,
            "severity": at.RULE_SEVERITIES[rid],
            "status": st,
            "evidence": [{"message_ref": "M1", "author": "vaniax", "quote": "example"}],
            "reason": reason,
        }
        for rid, (st, reason) in statuses.items()
    ]
    rollup = at.compute_verdict_rollup(rule_results)
    rollup["overall"] = overall
    rollup["summary"] = "Sample summary."

    return {
        "schema_version": "1.0.0",
        "ticket": {
            "channel_id": channel_id,
            "bucket_id": "1491267538418663434",
            "slug": "transcript-peewag.html",
            "url": SAMPLE_URL,
            "opened_at": "2026-12-09T04:00:00Z",
            "closed_at": "2026-12-18T04:15:00Z",
            "donor": {
                "username": "1777620020",
                "display_hint": "peewag",
                "level_evidence": "not_visible",
                "level_quote": None,
            },
            "staff": [{"username": "vaniax"}],
            "requested_type": "VIP_GIVEAWAY",
            "posted_link": "https://discord.com/channels/1128017896648491068/1131276440839659580/1580775590766846065",
            "posted_channel_id": "1131276440839659580",
            "posted_channel_category": "GIVEAWAY",
        },
        "form_details": {
            "item_category": "ADOPT_ME",
            "duration_minutes": 5760,
            "claim_time_minutes": 1440,
            "winner_count": 1,
            "bypasser_count": 2,
            "total_item_count": 2,
            "is_drawing": False,
            "requirements_summary": "In #chat ping @lisawooo and say MEOWLISA",
        },
        "image_checks": [
            {
                "message_ref": "M4",
                "status": "VERIFIED",
                "proof_type": "INVENTORY",
                "observed_items": [
                    {"name": "Wild Boar", "variant": "N", "potions": "R", "quantity": 1}
                ],
                "notes": "NR Wild Boar clearly visible.",
            }
        ],
        "valuation": {
            "frost_dragon_shark_value": 130.0,
            "per_winner_payouts": [
                {
                    "winner_index": 1,
                    "items": [
                        {
                            "name": "Wild Boar",
                            "variant": "N",
                            "potions": "R",
                            "quantity": 1,
                            "unit_shark_value": 8.5,
                            "unit_robux": None,
                            "house_item_count": None,
                            "source": "cache",
                            "looked_up_at": "2026-12-18T15:00:00Z",
                        }
                    ],
                    "total_shark_value": 8.5,
                    "total_frost_value": 0.0654,
                    "total_robux": None,
                }
            ],
            "min_winner_shark_value": 8.5,
            "total_shark_value": 8.5,
            "min_winner_frost_value": 0.0654,
            "total_frost_value": 0.0654,
            "computed_category": "GIVEAWAY",
            "value_updates_check": {"checked": False, "historical_notes": None},
        },
        "rule_results": rule_results,
        "verdict": rollup,
        "audit_meta": {
            "audited_at": "2026-12-18T15:10:00Z",
            "auditor_stage": "stage1-antigravity",
        },
    }


class TestQueueAndDeduplication(unittest.TestCase):
    def test_parse_real_ticket_url_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            queue_file = tmp_path / "queue.txt"
            index_file = tmp_path / "audit-index.json"

            other_url = "https://tickettool.xyz/transcript/v1/1491267538418663434/999999999999999999/transcript-other.html/abc/def/123"
            queue_file.write_text(f"# comment\n\n{SAMPLE_URL}\n{other_url}\n", encoding="utf-8")
            index_file.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "tickets": {
                            "1583306609730519060": {
                                "url": SAMPLE_URL,
                                "verdict": "PASS",
                                "audited_at": "2026-12-18T14:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            res = at.parse_queue(urls=[other_url], queue_file=queue_file, index_file=index_file)
            self.assertEqual(len(res["pending"]), 1)
            self.assertEqual(res["pending"][0]["channel_id"], "999999999999999999")
            self.assertEqual(len(res["skipped_already_audited"]), 1)
            self.assertEqual(res["skipped_already_audited"][0]["channel_id"], "1583306609730519060")
            self.assertEqual(len(res["duplicate_in_batch"]), 1)

            res_forced = at.parse_queue(
                urls=[SAMPLE_URL], queue_file=None, index_file=index_file, force=True
            )
            self.assertEqual(len(res_forced["pending"]), 1)
            self.assertEqual(res_forced["pending"][0]["bucket_id"], "1491267538418663434")
            self.assertEqual(res_forced["pending"][0]["slug"], "transcript-peewag.html")


class TestElvebreddCache(unittest.TestCase):
    def test_normalization_hit_and_ttl_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "elvebredd-cache.json"
            t0 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
            at.cache_set(
                cache_file,
                item="  Strawberry   Shortcake Bat Dragon ",
                variant="neon",
                potions="fly/ride",
                shark_value=32.5,
                now=t0,
            )

            hit = at.cache_get(
                cache_file,
                item="strawberry shortcake bat dragon",
                variant="N",
                potions="FR",
                now=t0 + timedelta(hours=23),
            )
            self.assertEqual(hit["status"], "HIT")
            self.assertEqual(hit["key"], "strawberry_shortcake_bat_dragon|N|FR")
            self.assertEqual(hit["entry"]["shark_value"], 32.5)

            expired = at.cache_get(
                cache_file,
                item="Strawberry Shortcake Bat Dragon",
                variant="N",
                potions="FR",
                now=t0 + timedelta(hours=24, seconds=1),
            )
            self.assertEqual(expired["status"], "EXPIRED")

            miss = at.cache_get(cache_file, item="Cow", variant="Normal", potions="NP", now=t0)
            self.assertEqual(miss["status"], "MISS")


class TestValuationAndRulesMath(unittest.TestCase):
    def _base_math_payload(self, **overrides) -> dict:
        payload = {
            "requested_type": "GIVEAWAY",
            "item_category": "ADOPT_ME",
            "duration_minutes": 1440,
            "claim_time_minutes": 1440,
            "winner_count": 1,
            "bypasser_count": 0,
            "is_drawing": False,
            "frost_dragon_shark_value": 100.0,
            "posted_link": "https://discord.com/channels/1128017896648491068/1131276440839659580/1580775590766846065",
            "ticket_age_hours": 12.0,
            "per_winner_payouts": [
                {
                    "winner_index": 1,
                    "items": [{"name": "Pet", "variant": "Normal", "potions": "NP", "quantity": 1, "unit_shark_value": 5.0}],
                }
            ],
        }
        payload.update(overrides)
        return payload

    def test_exact_shark_thresholds(self) -> None:
        # 0.39 strictly disqualified (zero leniency)
        res_039 = at.evaluate_math(
            self._base_math_payload(
                requested_type="DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                posted_link="https://discord.com/channels/1128017896648491068/1171493032902787183/1",
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 0.39}]}],
            )
        )
        self.assertEqual(res_039["computed_category"], "DISQUALIFIED")
        self.assertEqual(res_039["checks"]["R3"]["status"], "FAIL")

        # 0.40 Drop passes
        res_040 = at.evaluate_math(
            self._base_math_payload(
                requested_type="DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                posted_link="https://discord.com/channels/1128017896648491068/1171493032902787183/1",
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 0.40}]}],
            )
        )
        self.assertEqual(res_040["computed_category"], "DROP")
        self.assertEqual(res_040["checks"]["R3"]["status"], "PASS")

        # 4.99 Drop (cannot be regular Giveaway)
        res_499 = at.evaluate_math(
            self._base_math_payload(
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 4.99}]}],
            )
        )
        self.assertEqual(res_499["computed_category"], "DROP")
        self.assertEqual(res_499["checks"]["R3"]["status"], "FAIL")
        self.assertEqual(res_499["checks"]["R15"]["status"], "FAIL")

        # 5.00 Giveaway passes
        res_500 = at.evaluate_math(self._base_math_payload())
        self.assertEqual(res_500["computed_category"], "GIVEAWAY")
        self.assertEqual(res_500["checks"]["R3"]["status"], "PASS")

        # VIP 3.50 is VIP_DROP and passes in VIP channel, 3.49 is DISQUALIFIED for VIP
        vip_link = "https://discord.com/channels/1128017896648491068/1270526322434769087/1"
        res_350 = at.evaluate_math(
            self._base_math_payload(
                requested_type="VIP_GIVEAWAY",
                duration_minutes=1440,
                claim_time_minutes=720,
                posted_link=vip_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 3.50}]}],
            )
        )
        self.assertEqual(res_350["computed_category"], "VIP_DROP")
        self.assertEqual(res_350["checks"]["R3"]["status"], "PASS")
        self.assertEqual(res_350["checks"]["R15"]["status"], "PASS")

        res_349 = at.evaluate_math(
            self._base_math_payload(
                requested_type="VIP_GIVEAWAY",
                posted_link=vip_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 3.49}]}],
            )
        )
        self.assertEqual(res_349["computed_category"], "DISQUALIFIED")
        self.assertEqual(res_349["checks"]["R3"]["status"], "FAIL")

    def test_multi_winner_splits(self) -> None:
        # 2, 3, 4 split across 3 winners -> min 2.0 -> DROP
        drop_link = "https://discord.com/channels/1128017896648491068/1171493032902787183/1"
        split_3 = at.evaluate_math(
            self._base_math_payload(
                requested_type="DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                winner_count=3,
                posted_link=drop_link,
                per_winner_payouts=[
                    {"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 2.0}]},
                    {"winner_index": 2, "items": [{"quantity": 1, "unit_shark_value": 3.0}]},
                    {"winner_index": 3, "items": [{"quantity": 1, "unit_shark_value": 4.0}]},
                ],
            )
        )
        self.assertEqual(split_3["min_winner_shark_value"], 2.0)
        self.assertEqual(split_3["computed_category"], "DROP")
        self.assertEqual(split_3["checks"]["R3"]["status"], "PASS")

        # Bundled 2+3+4 for 1 winner -> 9.0 -> GIVEAWAY
        bundled = at.evaluate_math(
            self._base_math_payload(
                winner_count=1,
                per_winner_payouts=[
                    {
                        "winner_index": 1,
                        "items": [
                            {"quantity": 1, "unit_shark_value": 2.0},
                            {"quantity": 1, "unit_shark_value": 3.0},
                            {"quantity": 1, "unit_shark_value": 4.0},
                        ],
                    }
                ],
            )
        )
        self.assertEqual(bundled["min_winner_shark_value"], 9.0)
        self.assertEqual(bundled["computed_category"], "GIVEAWAY")

        # 6 and 3 across 2 winners -> min 3.0 -> DROP (so GIVEAWAY fails)
        split_6_3 = at.evaluate_math(
            self._base_math_payload(
                winner_count=2,
                per_winner_payouts=[
                    {"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 6.0}]},
                    {"winner_index": 2, "items": [{"quantity": 1, "unit_shark_value": 3.0}]},
                ],
            )
        )
        self.assertEqual(split_6_3["min_winner_shark_value"], 3.0)
        self.assertEqual(split_6_3["computed_category"], "DROP")
        self.assertEqual(split_6_3["checks"]["R3"]["status"], "FAIL")

        # 0.25 and 0.25 -> total 0.50, min 0.25 -> DISQUALIFIED
        split_tiny = at.evaluate_math(
            self._base_math_payload(
                requested_type="DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                winner_count=2,
                posted_link=drop_link,
                per_winner_payouts=[
                    {"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 0.25}]},
                    {"winner_index": 2, "items": [{"quantity": 1, "unit_shark_value": 0.25}]},
                ],
            )
        )
        self.assertEqual(split_tiny["total_shark_value"], 0.5)
        self.assertEqual(split_tiny["computed_category"], "DISQUALIFIED")

    def test_frost_total_vs_per_winner_rules(self) -> None:
        # Frost Dragon = 100 Shark. 2 winners x 6 Shark = 12 Shark total = 0.12 Frost total, 0.06 Frost per winner.
        # -> total >= 0.1 triggers Always Hold (R6), total < 0.3 caps Giveaway at 5d (R4),
        # -> per-winner 0.06 <= 0.1 fails Drawing eligibility (R9)!
        res = at.evaluate_math(
            self._base_math_payload(
                duration_minutes=7200,  # 5 days
                claim_time_minutes=720,  # 12 hours
                winner_count=2,
                is_drawing=True,
                per_winner_payouts=[
                    {"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 6.0}]},
                    {"winner_index": 2, "items": [{"quantity": 1, "unit_shark_value": 6.0}]},
                ],
            )
        )
        self.assertTrue(res["checks"]["R6_computable"]["hold_required"])
        self.assertEqual(res["checks"]["R4"]["status"], "PASS")
        self.assertEqual(res["checks"]["R9"]["status"], "FAIL")

        # 7 days with total < 0.3 Frost fails R4; 7 days with total >= 0.3 Frost passes R4
        res_6d_low = at.evaluate_math(
            self._base_math_payload(
                duration_minutes=10080,  # 7 days
                claim_time_minutes=720,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 29.0}]}],
            )
        )
        self.assertEqual(res_6d_low["checks"]["R4"]["status"], "FAIL")

        res_7d_high = at.evaluate_math(
            self._base_math_payload(
                duration_minutes=10080,
                claim_time_minutes=720,
                is_drawing=True,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 30.0}]}],
            )
        )
        self.assertEqual(res_7d_high["checks"]["R4"]["status"], "PASS")
        self.assertEqual(res_7d_high["checks"]["R9"]["status"], "PASS")

    def test_elvebredd_two_decimal_frost_rounding_and_r9_inclusive(self) -> None:
        # Helper rounding & display checks
        self.assertEqual(at.elvebredd_frost_round(32.55 / 335.0), 0.1)
        self.assertEqual(at.elvebredd_frost_round(0.095), 0.1)
        self.assertEqual(at.elvebredd_frost_round(0.0949), 0.09)
        self.assertEqual(at.elvebredd_frost_round(0.295), 0.3)
        self.assertEqual(at.format_frost_display(32.55 / 335.0), "0.10 Frost (0.0972 exact)")
        self.assertEqual(at.format_frost_display(0.1), "0.10 Frost")

        # Ticket 1584286952839184457: FR Turtle (31.0) + FR Axolotl (1.55) = 32.55 / 335 = 0.097164 -> 0.10 Elvebredd Frost
        # -> R9 (>= 0.1) PASSES, R6 Always Hold (>= 0.1) TRIGGERS!
        res_khip = at.evaluate_math(
            self._base_math_payload(
                duration_minutes=4320,
                claim_time_minutes=1440,
                is_drawing=True,
                frost_dragon_shark_value=335.0,
                per_winner_payouts=[
                    {
                        "winner_index": 1,
                        "items": [
                            {"name": "Turtle", "variant": "Normal", "potions": "FR", "quantity": 1, "unit_shark_value": 31.0},
                            {"name": "Axolotl", "variant": "Normal", "potions": "FR", "quantity": 1, "unit_shark_value": 1.55},
                        ],
                    }
                ],
            )
        )
        self.assertEqual(res_khip["elvebredd_min_winner_frost_value"], 0.1)
        self.assertEqual(res_khip["elvebredd_total_frost_value"], 0.1)
        self.assertEqual(res_khip["checks"]["R9"]["status"], "PASS")
        self.assertIn("0.10 Frost (0.0972 exact)", res_khip["checks"]["R9"]["reason"])
        self.assertTrue(res_khip["checks"]["R6_computable"]["hold_required"])

        # Exact 0.10 Frost passes R9 (>= 0.1), while 0.094 (rounds to 0.09) fails R9 and does not trigger R6 hold
        res_exact_010 = at.evaluate_math(
            self._base_math_payload(
                is_drawing=True,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 10.0}]}],
            )
        )
        self.assertEqual(res_exact_010["checks"]["R9"]["status"], "PASS")

        res_low_0094 = at.evaluate_math(
            self._base_math_payload(
                is_drawing=True,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 9.4}]}],
            )
        )
        self.assertEqual(res_low_0094["checks"]["R9"]["status"], "FAIL")
        self.assertFalse(res_low_0094["checks"]["R6_computable"]["hold_required"])

        # R4 7-day duration boundary: 0.295 rounds to 0.30 (PASS), 0.294 rounds to 0.29 (FAIL)
        res_r4_pass = at.evaluate_math(
            self._base_math_payload(
                duration_minutes=10080,
                claim_time_minutes=720,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 29.5}]}],
            )
        )
        self.assertEqual(res_r4_pass["checks"]["R4"]["status"], "PASS")

        res_r4_fail = at.evaluate_math(
            self._base_math_payload(
                duration_minutes=10080,
                claim_time_minutes=720,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 29.4}]}],
            )
        )
        self.assertEqual(res_r4_fail["checks"]["R4"]["status"], "FAIL")

    def test_robux_house_nitro_and_19_items(self) -> None:
        drop_link = "https://discord.com/channels/1128017896648491068/1171493032902787183/1"
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"

        # Robux 99 Disqualified; 100 Drop; 5000 Giveaway 3d passes; 5000 Giveaway 4d fails; 5001 Giveaway 7d passes
        r_99 = at.evaluate_math(
            self._base_math_payload(
                item_category="ROBUX",
                requested_type="DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                posted_link=drop_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_robux": 99}]}],
            )
        )
        self.assertEqual(r_99["computed_category"], "DISQUALIFIED")

        r_5000_4d = at.evaluate_math(
            self._base_math_payload(
                item_category="ROBUX",
                duration_minutes=5760,  # 4d > 3d cap for <= 5000 Robux
                claim_time_minutes=720,
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_robux": 5000}]}],
            )
        )
        self.assertEqual(r_5000_4d["computed_category"], "GIVEAWAY")
        self.assertEqual(r_5000_4d["checks"]["R4"]["status"], "FAIL")

        r_5001_7d = at.evaluate_math(
            self._base_math_payload(
                item_category="ROBUX",
                duration_minutes=10080,  # 7d <= 7d cap for > 5000 Robux
                claim_time_minutes=720,
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_robux": 5001}]}],
            )
        )
        self.assertEqual(r_5001_7d["checks"]["R4"]["status"], "PASS")

        # Empty house Disqualified; Nitro -> Giveaway + Hold; 19 items -> Hold
        h_empty = at.evaluate_math(
            self._base_math_payload(
                item_category="HOUSE",
                requested_type="DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                posted_link=drop_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "house_item_count": 0}]}],
            )
        )
        self.assertEqual(h_empty["computed_category"], "DISQUALIFIED")

        nitro = at.evaluate_math(
            self._base_math_payload(
                item_category="NITRO_OR_DISCORD_SHOP",
                duration_minutes=1440,
                claim_time_minutes=720,
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1}]}],
            )
        )
        self.assertEqual(nitro["computed_category"], "GIVEAWAY")
        self.assertTrue(nitro["checks"]["R6_computable"]["hold_required"])

        items_19 = at.evaluate_math(
            self._base_math_payload(
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 19, "unit_shark_value": 0.5}]}],
            )
        )
        self.assertTrue(items_19["checks"]["R6_computable"]["hold_required"])

    def test_claim_time_bypassers_and_channel_id_check(self) -> None:
        drop_link = "https://discord.com/channels/1128017896648491068/1171493032902787183/1"
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"

        # Drop 15m requires min 10m claim; 8m fails, 10m passes; bypassers 5 fails Drop (>4)
        res = at.evaluate_math(
            self._base_math_payload(
                requested_type="DROP",
                duration_minutes=15,
                claim_time_minutes=8,
                bypasser_count=5,
                posted_link=drop_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 1.0}]}],
            )
        )
        self.assertEqual(res["checks"]["R5"]["status"], "FAIL")
        self.assertEqual(res["checks"]["R14"]["status"], "FAIL")

        # VIP giveaway (4.0 Shark or 10.0 Shark) posted in #giveaways instead of #vip-giveaways -> R15 FAIL
        vip_wrong_chan = at.evaluate_math(
            self._base_math_payload(
                requested_type="VIP_GIVEAWAY",
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 4.0}]}],
            )
        )
        self.assertEqual(vip_wrong_chan["checks"]["R15"]["status"], "FAIL")

        vip_high_wrong_chan = at.evaluate_math(
            self._base_math_payload(
                requested_type="VIP_GIVEAWAY",
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 10.0}]}],
            )
        )
        self.assertEqual(vip_high_wrong_chan["computed_category"], "VIP_GIVEAWAY")
        self.assertEqual(vip_high_wrong_chan["checks"]["R15"]["status"], "FAIL")

    def test_vip_drop_staff_drop_and_frost_fr_cache(self) -> None:
        vip_link = "https://discord.com/channels/1128017896648491068/1270526322434769087/1"
        staff_link = "https://discord.com/channels/1128017896648491068/1169399065637818378/1"
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"

        # VIP Drop (4.0 Shark) enforces Drop duration (<=1440m) and Drop bypassers (<=4)
        vip_drop_bad = at.evaluate_math(
            self._base_math_payload(
                requested_type="VIP_DROP",
                duration_minutes=2880,
                claim_time_minutes=720,
                bypasser_count=5,
                posted_link=vip_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 4.0}]}],
            )
        )
        self.assertEqual(vip_drop_bad["computed_category"], "VIP_DROP")
        self.assertEqual(vip_drop_bad["checks"]["R4"]["status"], "FAIL")
        self.assertEqual(vip_drop_bad["checks"]["R14"]["status"], "FAIL")
        self.assertEqual(vip_drop_bad["checks"]["R15"]["status"], "PASS")

        # Staff Drop (1.5 Shark) in #staff-giveaways passes Drop limits; in #giveaways fails R15
        staff_drop_ok = at.evaluate_math(
            self._base_math_payload(
                requested_type="STAFF_DROP",
                duration_minutes=60,
                claim_time_minutes=30,
                bypasser_count=4,
                posted_link=staff_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 1.5}]}],
            )
        )
        self.assertEqual(staff_drop_ok["computed_category"], "STAFF_DROP")
        self.assertEqual(staff_drop_ok["checks"]["R3"]["status"], "PASS")
        self.assertEqual(staff_drop_ok["checks"]["R4"]["status"], "PASS")
        self.assertEqual(staff_drop_ok["checks"]["R15"]["status"], "PASS")

        staff_wrong_chan = at.evaluate_math(
            self._base_math_payload(
                requested_type="STAFF_GIVEAWAY",
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 6.0}]}],
            )
        )
        self.assertEqual(staff_wrong_chan["checks"]["R15"]["status"], "FAIL")

        # FR Frost Dragon cache lookup & exact unrounded math + Frost boundary check
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "cache.json"
            at.cache_set(cache_file, "Frost Dragon", "Normal", "FR", 335.0)
            at.cache_set(cache_file, "ride-a-pet-potion", "Normal", "NP", 1.15)
            self.assertEqual(at.cache_get(cache_file, "Ride Pot", "Normal", "NP")["status"], "HIT")
            self.assertEqual(at.normalize_item_key("Fly Potion", "Normal", "NP"), "fly_a_pet_potion_forever|Normal|NP")

            # 33.4 / 335 = 0.099701... -> rounds to 0.10 on Elvebredd -> SHOULD trigger R6 + needs_value_updates_check
            near_hold_010 = at.evaluate_math(
                self._base_math_payload(
                    frost_dragon_shark_value=None,
                    ticket_age_hours=48.0,
                    per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 33.4}]}],
                ),
                cache_file=cache_file,
            )
            self.assertEqual(near_hold_010["frost_dragon_shark_value"], 335.0)
            self.assertTrue(near_hold_010["checks"]["R6_computable"]["hold_required"])
            self.assertTrue(near_hold_010["needs_value_updates_check"])

            # 31.0 / 335 = 0.092537... -> rounds to 0.09 on Elvebredd -> should NOT trigger R6, still near boundary
            near_hold_009 = at.evaluate_math(
                self._base_math_payload(
                    frost_dragon_shark_value=None,
                    ticket_age_hours=48.0,
                    per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 31.0}]}],
                ),
                cache_file=cache_file,
            )
            self.assertFalse(near_hold_009["checks"]["R6_computable"]["hold_required"])
            self.assertTrue(near_hold_009["needs_value_updates_check"])

    def test_roles_robux_gc_usd_and_closeout_rules(self) -> None:
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"
        vip_link = "https://discord.com/channels/1128017896648491068/1270526322434769087/1"
        proofs_link = "https://discord.com/channels/1128017896648491068/1131385166238072883/999"

        # Level 10 clears <10 check; Level 5 triggers host_below_level_10; non-VIP triggers no_vip_access
        lvl10_ok = at.evaluate_math(
            self._base_math_payload(
                donor_roles=["@Members", "@Level 10", "@Booster"],
                requested_type="VIP_GIVEAWAY",
                posted_link=vip_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 6.0}]}],
            )
        )
        self.assertFalse(lvl10_ok["checks"]["R6_computable"]["hold_required"])
        self.assertTrue(lvl10_ok["checks"]["R6_computable"]["roles_visible"])

        lvl5_non_vip = at.evaluate_math(
            self._base_math_payload(
                donor_roles=["@Members", "@Level 5"],
                requested_type="VIP_GIVEAWAY",
                posted_link=vip_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 6.0}]}],
            )
        )
        triggers = lvl5_non_vip["checks"]["R6_computable"]["triggers"]
        self.assertTrue(any("host_below_level_10" in t for t in triggers))
        self.assertIn("no_vip_access", triggers)

        # $5 Robux GC = 500 Robux (GIVEAWAY); denied for @Members, allowed for @Senior Admin
        gc_denied = at.evaluate_math(
            self._base_math_payload(
                item_category="ROBUX",
                is_robux_gift_card_or_pass=True,
                donor_roles=["@Members", "@Level 50"],
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_usd": 5}]}],
            )
        )
        self.assertEqual(gc_denied["min_winner_robux"], 500.0)
        self.assertEqual(gc_denied["computed_category"], "GIVEAWAY")
        self.assertEqual(gc_denied["checks"]["R3"]["status"], "FAIL")

        gc_allowed = at.evaluate_math(
            self._base_math_payload(
                item_category="ROBUX",
                is_robux_gift_card_or_pass=True,
                donor_roles=["@Members", "@Level 100", "@Senior Admin"],
                posted_link=gw_link,
                per_winner_payouts=[{"winner_index": 1, "items": [{"quantity": 1, "unit_usd": 5}]}],
            )
        )
        self.assertEqual(gc_allowed["checks"]["R3"]["status"], "PASS")

        # R16 & R17 closeout checks
        missing_proofs = at.evaluate_math(
            self._base_math_payload(is_completed_payout=True, gw_proofs_link=None)
        )
        self.assertEqual(missing_proofs["checks"]["R16"]["status"], "FAIL")

        early_close = at.evaluate_math(
            self._base_math_payload(
                is_completed_payout=True,
                gw_proofs_link=proofs_link,
                gw_proofs_posted_at="2026-12-18T10:00:00Z",
                closed_at="2026-12-18T12:00:00Z",
                host_replied_after_proofs=False,
            )
        )
        self.assertEqual(early_close["checks"]["R16"]["status"], "PASS")
        self.assertEqual(early_close["checks"]["R17"]["status"], "FAIL")

        wait_10h_ok = at.evaluate_math(
            self._base_math_payload(
                is_completed_payout=True,
                gw_proofs_link=proofs_link,
                gw_proofs_posted_at="2026-12-18T00:00:00Z",
                closed_at="2026-12-18T10:30:00Z",
                host_replied_after_proofs=False,
            )
        )
        self.assertEqual(wait_10h_ok["checks"]["R17"]["status"], "PASS")

        host_replied_ok = at.evaluate_math(
            self._base_math_payload(
                is_completed_payout=True,
                gw_proofs_link=proofs_link,
                gw_proofs_posted_at="2026-12-18T10:00:00Z",
                closed_at="2026-12-18T10:05:00Z",
                host_replied_after_proofs=True,
            )
        )
        self.assertEqual(host_replied_ok["checks"]["R17"]["status"], "PASS")


class TestValidationRollupAndReporting(unittest.TestCase):
    def test_verdict_rollup_strictness_and_recording(self) -> None:
        # MINOR fail -> overall MINOR_FAIL (not FAIL)
        rec_minor_fail = _make_base_record(
            rule_overrides={"R12": ("FAIL", "Missing quotes.")},
            overall="MINOR_FAIL",
        )
        at.validate_audit_record(rec_minor_fail)

        # CRITICAL fail -> overall FAIL
        rec_crit_fail = _make_base_record(
            rule_overrides={"R15": ("FAIL", "Wrong channel.")},
            overall="FAIL",
        )
        at.validate_audit_record(rec_crit_fail)

        # Mismatched verdict rejected
        rec_bad_verdict = _make_base_record(
            rule_overrides={"R12": ("FAIL", "Missing quotes.")},
            overall="PASS",
        )
        with self.assertRaises(at.ValidationError):
            at.validate_audit_record(rec_bad_verdict)

        # CRITICAL UNCLEAR -> overall UNCLEAR
        rec_unclear = _make_base_record(
            rule_overrides={"R2": ("UNCLEAR", "EXPIRED_IMAGE")},
            overall="UNCLEAR",
        )
        at.validate_audit_record(rec_unclear)

        # Optional donor.roles field validates cleanly
        rec_pass = _make_base_record(overall="PASS")
        rec_pass["ticket"]["donor"]["roles"] = ["@Members", "@Level 10"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scratch = tmp_path / "scratch.json"
            audits_dir = tmp_path / "audits"
            index_file = tmp_path / "audit-index.json"
            report_file = tmp_path / "report.md"

            scratch.write_text(json.dumps(rec_pass), encoding="utf-8")
            recorded = at.validate_and_record(scratch, audits_dir, index_file, autofill_verdict=True)
            self.assertEqual(recorded["verdict"], "PASS")
            self.assertTrue((audits_dir / "1583306609730519060.json").exists())

            index_data = json.loads(index_file.read_text(encoding="utf-8"))
            self.assertIn("1583306609730519060", index_data["tickets"])

            md = at.render_report([rec_pass, rec_minor_fail, rec_crit_fail, rec_unclear], report_file)
            self.assertIn("`PASS`: 1 | `MINOR_FAIL`: 1 | `FAIL`: 1 | `UNCLEAR`: 1", md)
            self.assertIn("MINOR_FAIL (1)", md)
            self.assertIn("## Minor Issues (`MINOR_FAIL`)", md)
            self.assertIn("R12", md)
            self.assertIn("EXPIRED_IMAGE", md)

    def test_existing_audits_remain_valid(self) -> None:
        audits_dir = Path(__file__).resolve().parent.parent / "audits"
        for path in sorted(audits_dir.glob("*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            at.validate_audit_record(record)


class TestOptimizationsAndBuildAndRecord(unittest.TestCase):
    def test_human_timestamp_parsing_and_r17_wait_window(self) -> None:
        cairo_tz = timezone(timedelta(hours=2))
        dt_utc = at.parse_timestamp("Dec 18, 2026 4:15 AM", default_tz=cairo_tz)
        self.assertEqual(dt_utc, datetime(2026, 12, 18, 2, 15, tzinfo=timezone.utc))

        # Single-digit day & comma variant
        dt_single = at.parse_timestamp("Dec 9, 2026, 4:00 AM", default_tz=cairo_tz)
        self.assertEqual(dt_single, datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc))

        # ISO string with Z still parses cleanly regardless of default_tz
        dt_iso = at.parse_timestamp("2026-12-18T10:00:00Z", default_tz=cairo_tz)
        self.assertEqual(dt_iso, datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc))

        # R17 closeout math with human Ticket Tool timestamps (11h gap passes, 2h gap fails)
        proofs_link = "https://discord.com/channels/1128017896648491068/1131385166238072883/999"
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"
        base = {
            "requested_type": "GIVEAWAY",
            "item_category": "ADOPT_ME",
            "duration_minutes": 1440,
            "claim_time_minutes": 1440,
            "winner_count": 1,
            "frost_dragon_shark_value": 130.0,
            "posted_link": gw_link,
            "timezone_offset_hours": 2,
            "is_completed_payout": True,
            "gw_proofs_link": proofs_link,
            "host_replied_after_proofs": False,
            "per_winner_payouts": [
                {"winner_index": 1, "items": [{"name": "Wild Boar", "quantity": 1, "unit_shark_value": 7.0}]}
            ],
        }
        now_utc = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
        res_ok = at.evaluate_math(
            {
                **base,
                "gw_proofs_posted_at": "Dec 18, 2026 5:00 AM",
                "closed_at": "Dec 18, 2026 4:00 PM",
            },
            now=now_utc,
        )
        self.assertEqual(res_ok["checks"]["R17"]["status"], "PASS")
        # 4:00 PM Cairo (14:00 UTC) vs 15:00 UTC = 1.0 hour old -> auto-computed < 24h!
        self.assertEqual(res_ok["computed_ticket_age_hours"], 1.0)

        res_early = at.evaluate_math(
            {
                **base,
                "gw_proofs_posted_at": "Dec 18, 2026 2:00 PM",
                "closed_at": "Dec 18, 2026 4:00 PM",
            },
            now=now_utc,
        )
        self.assertEqual(res_early["checks"]["R17"]["status"], "FAIL")

    def test_tightened_needs_value_updates_check(self) -> None:
        drop_link = "https://discord.com/channels/1128017896648491068/1171493032902787183/1"
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"
        vip_link = "https://discord.com/channels/1128017896648491068/1270526322434769087/1"
        now_utc = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)

        # 1) Regular DROP at 3.43 Shark should NOT trigger VIP 3.5 boundary check
        reg_drop = at.evaluate_math(
            {
                "requested_type": "DROP",
                "item_category": "ADOPT_ME",
                "duration_minutes": 1440,
                "claim_time_minutes": 720,
                "winner_count": 1,
                "frost_dragon_shark_value": 130.0,
                "posted_link": drop_link,
                "ticket_age_hours": 72.0,
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Gumball Caterpillar", "quantity": 1, "unit_shark_value": 3.43}]}
                ],
            }
        )
        self.assertFalse(reg_drop["needs_value_updates_check"])

        # 2) VIP request at 3.43 Shark SHOULD trigger VIP 3.5 boundary check
        vip_req = at.evaluate_math(
            {
                "requested_type": "VIP_DROP",
                "item_category": "ADOPT_ME",
                "duration_minutes": 1440,
                "claim_time_minutes": 720,
                "winner_count": 1,
                "frost_dragon_shark_value": 130.0,
                "posted_link": vip_link,
                "ticket_age_hours": 72.0,
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Gumball Caterpillar", "quantity": 1, "unit_shark_value": 3.43}]}
                ],
            }
        )
        self.assertTrue(vip_req["needs_value_updates_check"])

        # 3) R4 FAIL caused by winner_count > 10 (not 0.3 Frost cap) should NOT trigger Value Updates
        r4_winners = at.evaluate_math(
            {
                "requested_type": "GIVEAWAY",
                "item_category": "ADOPT_ME",
                "duration_minutes": 1440,
                "claim_time_minutes": 720,
                "winner_count": 12,
                "frost_dragon_shark_value": 130.0,
                "posted_link": gw_link,
                "ticket_age_hours": 72.0,
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Wild Boar", "quantity": 1, "unit_shark_value": 7.0}]}
                ],
            }
        )
        self.assertEqual(r4_winners["checks"]["R4"]["status"], "FAIL")
        self.assertFalse(r4_winners["needs_value_updates_check"])

        # 4) R4 FAIL caused by 6-day duration with < 0.3 Frost SHOULD trigger Value Updates
        r4_6d = at.evaluate_math(
            {
                "requested_type": "GIVEAWAY",
                "item_category": "ADOPT_ME",
                "duration_minutes": 8640,  # 6 days
                "claim_time_minutes": 720,
                "winner_count": 1,
                "frost_dragon_shark_value": 100.0,
                "posted_link": gw_link,
                "ticket_age_hours": 72.0,
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Pet", "quantity": 1, "unit_shark_value": 25.0}]}
                ],
            }
        )
        self.assertEqual(r4_6d["checks"]["R4"]["status"], "FAIL")
        self.assertTrue(r4_6d["needs_value_updates_check"])

        # 5) 0.28 Frost with 3-day duration (<= 5d) should NOT trigger 0.3 Frost boundary check
        frost_3d = at.evaluate_math(
            {
                "requested_type": "GIVEAWAY",
                "item_category": "ADOPT_ME",
                "duration_minutes": 4320,  # 3 days
                "claim_time_minutes": 720,
                "winner_count": 1,
                "frost_dragon_shark_value": 100.0,
                "posted_link": gw_link,
                "ticket_age_hours": 72.0,
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Pet", "quantity": 1, "unit_shark_value": 28.0}]}
                ],
            }
        )
        self.assertFalse(frost_3d["needs_value_updates_check"])

        # 6) Fresh ticket (< 24h via closed_at) at boundary 4.9 Shark stays False
        fresh_boundary = at.evaluate_math(
            {
                "requested_type": "DROP",
                "item_category": "ADOPT_ME",
                "duration_minutes": 60,
                "claim_time_minutes": 30,
                "winner_count": 1,
                "frost_dragon_shark_value": 130.0,
                "posted_link": drop_link,
                "closed_at": "Dec 18, 2026 3:00 PM",
                "timezone_offset_hours": 2,
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Pet", "quantity": 1, "unit_shark_value": 4.9}]}
                ],
            },
            now=now_utc,
        )
        self.assertFalse(fresh_boundary["needs_value_updates_check"])

    def test_batch_cache_and_evaluate_math_auto_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "elvebredd-cache.json"
            t0 = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)

            set_res = at.cache_set_batch(
                cache_file,
                [
                    {"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 130.0},
                    {"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 7.0},
                    {"item": "Ride Pot", "variant": "Normal", "potions": "NP", "value": 1.15},
                ],
                now=t0,
            )
            self.assertEqual(set_res["count"], 3)

            get_res = at.cache_get_batch(
                cache_file,
                [
                    {"item": "Frost Dragon", "variant": "Normal", "potions": "FR"},
                    {"item": "ride-a-pet-potion", "variant": "Normal", "potions": "NP"},
                    {"item": "Shadow Dragon", "variant": "Normal", "potions": "FR"},
                ],
                now=t0 + timedelta(hours=1),
            )
            self.assertEqual(len(get_res["hits"]), 2)
            self.assertEqual(len(get_res["misses"]), 1)
            self.assertEqual(get_res["misses"][0]["key"], "shadow_dragon|Normal|FR")

            # evaluate_math auto-resolves Wild Boar + Ride Potion (even with NA/NA) + Frost Dragon FR
            gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/1"
            math_res = at.evaluate_math(
                {
                    "requested_type": "GIVEAWAY",
                    "item_category": "ADOPT_ME",
                    "duration_minutes": 1440,
                    "claim_time_minutes": 720,
                    "winner_count": 1,
                    "posted_link": gw_link,
                    "ticket_age_hours": 5.0,
                    "per_winner_payouts": [
                        {
                            "winner_index": 1,
                            "items": [
                                {"name": "Wild Boar", "variant": "N", "potions": "R", "quantity": 1},
                                {"name": "Ride Potion", "variant": "NA", "potions": "NA", "quantity": 1},
                            ],
                        }
                    ],
                },
                cache_file=cache_file,
                now=t0 + timedelta(hours=1),
            )
            self.assertEqual(math_res["frost_dragon_shark_value"], 130.0)
            self.assertEqual(math_res["min_winner_shark_value"], 8.15)
            self.assertEqual(math_res["computed_category"], "GIVEAWAY")
            self.assertEqual(math_res["missing_cache_items"], [])
            self.assertEqual(math_res["resolved_per_winner_payouts"][0]["items"][0]["source"], "cache")

            # Missing item is reported cleanly in missing_cache_items
            miss_res = at.evaluate_math(
                {
                    "requested_type": "GIVEAWAY",
                    "item_category": "ADOPT_ME",
                    "duration_minutes": 1440,
                    "claim_time_minutes": 720,
                    "winner_count": 1,
                    "posted_link": gw_link,
                    "per_winner_payouts": [
                        {
                            "winner_index": 1,
                            "items": [{"name": "Cow", "variant": "N", "potions": "FR", "quantity": 1}],
                        }
                    ],
                },
                cache_file=cache_file,
                now=t0 + timedelta(hours=1),
            )
            self.assertEqual(len(miss_res["missing_cache_items"]), 1)
            self.assertEqual(miss_res["missing_cache_items"][0]["key"], "cow|N|FR")

    def test_build_and_record_end_to_end_with_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache_file = tmp_path / "elvebredd-cache.json"
            audits_dir = tmp_path / "audits"
            index_file = tmp_path / "audit-index.json"
            t0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

            at.cache_set_batch(
                cache_file,
                [
                    {"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 130.0},
                    {"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 7.0},
                ],
                now=t0,
            )

            compact = {
                "url": SAMPLE_URL,
                "opened_at": "Dec 17, 2026 10:00 AM",
                "closed_at": "Dec 18, 2026 1:00 PM",
                "timezone_offset_hours": 2,
                "donor": {
                    "username": "peewag",
                    "display_hint": "peewag",
                    "roles": ["@Members", "@Level 20", "@Booster"],
                },
                "staff": ["vaniax"],
                "requested_type": "GIVEAWAY",
                "posted_link": "https://discord.com/channels/1128017896648491068/1131276440839659580/1580775590766846065",
                "form_details": {
                    "item_category": "ADOPT_ME",
                    "duration_minutes": 1440,
                    "claim_time_minutes": 720,
                    "winner_count": 1,
                    "bypasser_count": 1,
                    "is_drawing": False,
                    "requirements_summary": 'Say "hi" in #chat',
                },
                "image_checks": [
                    {
                        "message_ref": "M4",
                        "status": "VERIFIED",
                        "proof_type": "INVENTORY",
                        "observed_items": [{"name": "Wild Boar", "variant": "N", "potions": "R", "quantity": 1}],
                        "notes": "NR Wild Boar verified.",
                    }
                ],
                "per_winner_payouts": [
                    {
                        "winner_index": 1,
                        "items": [{"name": "Wild Boar", "variant": "N", "potions": "R", "quantity": 1}],
                    }
                ],
                "closeout": {
                    "is_completed_payout": True,
                    "gw_proofs_link": "https://discord.com/channels/1128017896648491068/1131385166238072883/999",
                    "gw_proofs_posted_at": "Dec 18, 2026 1:00 AM",
                    "host_replied_after_proofs": False,
                    "evidence": [{"message_ref": "M30", "author": "vaniax", "quote": "Proof link"}],
                },
                "staff_response_gaps": [
                    {
                        "label": "Draft after form",
                        "started_at": "Dec 17, 2026 10:30 AM",
                        "responded_at": "Dec 17, 2026 11:15 AM",
                    }
                ],
                "qualitative_rules": {
                    "R1": {"status": "PASS", "evidence": [], "reason": "Complete form."},
                    "R2": {"status": "PASS", "evidence": [], "reason": "Inventory screenshot verified."},
                    "R7": {"status": "PASS", "evidence": [], "reason": "No banned requirements."},
                    "R8": {"status": "NOT_APPLICABLE", "evidence": [], "reason": "No ping requirement."},
                    "R10": {"status": "NOT_APPLICABLE", "evidence": [], "reason": "No profile requirement."},
                    "R11": {"status": "NOT_APPLICABLE", "evidence": [], "reason": "No appreciation requirement."},
                    "R12": {"status": "PASS", "evidence": [], "reason": "Channel and quotes valid."},
                    "R13": {"status": "PASS", "evidence": [], "reason": "Proportionate."},
                },
                "rule_overrides": {
                    "R3": {
                        "status": "PASS",
                        "reason": "Verified via Value Updates history on ticket date.",
                        "evidence": [{"message_ref": "M4", "author": "peewag", "quote": "NR Wild Boar"}],
                    }
                },
                "summary": "PASS: NR Wild Boar giveaway fully verified.",
            }

            res = at.build_and_record(
                compact,
                cache_file=cache_file,
                audits_dir=audits_dir,
                index_file=index_file,
                now=t0 + timedelta(minutes=30),
            )
            self.assertEqual(res["status"], "RECORDED")
            self.assertEqual(res["verdict"], "PASS")
            self.assertEqual(res["computed_category"], "GIVEAWAY")

            saved_path = audits_dir / "1583306609730519060.json"
            self.assertTrue(saved_path.exists())
            saved = json.loads(saved_path.read_text(encoding="utf-8"))
            at.validate_audit_record(saved)
            self.assertEqual(len(saved["rule_results"]), 18)
            self.assertEqual([r["rule_id"] for r in saved["rule_results"]], list(at.RULE_ORDER))
            self.assertEqual(saved["ticket"]["donor"]["level_evidence"], ">=10")
            r6 = next(r for r in saved["rule_results"] if r["rule_id"] == "R6")
            self.assertEqual(r6["status"], "PASS")
            r3 = next(r for r in saved["rule_results"] if r["rule_id"] == "R3")
            self.assertIn("Value Updates history", r3["reason"])
            r17 = next(r for r in saved["rule_results"] if r["rule_id"] == "R17")
            self.assertEqual(r17["status"], "PASS")
            r18 = next(r for r in saved["rule_results"] if r["rule_id"] == "R18")
            self.assertEqual(r18["status"], "PASS")
            self.assertEqual(r18["severity"], "MINOR")

    def test_r16_category_specific_proofs_channels(self) -> None:
        reg_proofs = "https://discord.com/channels/1128017896648491068/1131385166238072883/10"
        vip_proofs = "https://discord.com/channels/1128017896648491068/1287769842237313054/20"
        staff_proofs = "https://discord.com/channels/1128017896648491068/1256697803925749860/30"

        drop_link = "https://discord.com/channels/1128017896648491068/1171493032902787183/1"
        gw_link = "https://discord.com/channels/1128017896648491068/1131276440839659580/2"
        vip_link = "https://discord.com/channels/1128017896648491068/1270526322434769087/3"
        staff_link = "https://discord.com/channels/1128017896648491068/1169399065637818378/4"

        def _check(requested_type: str, shark: float, launch: str, proofs: str) -> dict[str, object]:
            return at.evaluate_math(
                {
                    "requested_type": requested_type,
                    "item_category": "ADOPT_ME",
                    "duration_minutes": 1440,
                    "claim_time_minutes": 720,
                    "winner_count": 1,
                    "frost_dragon_shark_value": 335.0,
                    "posted_link": launch,
                    "is_completed_payout": True,
                    "gw_proofs_link": proofs,
                    "host_replied_after_proofs": True,
                    "per_winner_payouts": [
                        {"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": shark}]}
                    ],
                }
            )

        cases = [
            ("DROP", 1.0, drop_link, reg_proofs, vip_proofs, staff_proofs, "1131385166238072883"),
            ("GIVEAWAY", 6.0, gw_link, reg_proofs, vip_proofs, staff_proofs, "1131385166238072883"),
            ("VIP_DROP", 4.0, vip_link, vip_proofs, reg_proofs, staff_proofs, "1287769842237313054"),
            ("VIP_GIVEAWAY", 6.0, vip_link, vip_proofs, reg_proofs, staff_proofs, "1287769842237313054"),
            ("STAFF_DROP", 1.0, staff_link, staff_proofs, reg_proofs, vip_proofs, "1256697803925749860"),
            ("STAFF_GIVEAWAY", 6.0, staff_link, staff_proofs, reg_proofs, vip_proofs, "1256697803925749860"),
        ]
        for req_type, shark, launch, good, bad1, bad2, expected_id in cases:
            ok = _check(req_type, shark, launch, good)
            self.assertEqual(ok["expected_proofs_channel_id"], expected_id)
            self.assertEqual(ok["checks"]["R15"]["status"], "PASS")
            self.assertEqual(ok["checks"]["R16"]["status"], "PASS")
            self.assertEqual(ok["checks"]["R17"]["status"], "PASS")
            for bad in (bad1, bad2):
                fail = _check(req_type, shark, launch, bad)
                self.assertEqual(fail["checks"]["R16"]["status"], "FAIL")
                self.assertEqual(fail["checks"]["R17"]["status"], "NOT_APPLICABLE")

        # Strict end-to-end mismatch: requested GIVEAWAY, launched in STAFF_GIVEAWAY, proof in #staff-gw-proofs
        mismatch = _check("GIVEAWAY", 6.0, staff_link, staff_proofs)
        self.assertEqual(mismatch["checks"]["R15"]["status"], "FAIL")
        self.assertEqual(mismatch["checks"]["R16"]["status"], "FAIL")
        self.assertEqual(mismatch["expected_proofs_channel_id"], "1131385166238072883")

    def test_r18_staff_response_timeliness(self) -> None:
        base = {
            "requested_type": "GIVEAWAY",
            "item_category": "ADOPT_ME",
            "duration_minutes": 1440,
            "claim_time_minutes": 720,
            "winner_count": 1,
            "frost_dragon_shark_value": 335.0,
            "posted_link": "https://discord.com/channels/1128017896648491068/1131276440839659580/1",
            "timezone_offset_hours": 2,
            "is_completed_payout": True,
            "gw_proofs_link": "https://discord.com/channels/1128017896648491068/1131385166238072883/9",
            "host_replied_after_proofs": True,
            "per_winner_payouts": [
                {"winner_index": 1, "items": [{"quantity": 1, "unit_shark_value": 6.0}]}
            ],
        }

        # Empty gaps list -> PASS
        empty = at.evaluate_math({**base, "staff_response_gaps": []})
        self.assertEqual(empty["checks"]["R18"]["status"], "PASS")

        # Just under 24h (23.95h) and 7.98h -> PASS
        under = at.evaluate_math(
            {
                **base,
                "staff_response_gaps": [
                    {"label": "Draft after form", "elapsed_hours": 7.98},
                    {"label": "Launch after approval", "elapsed_hours": 23.95},
                ],
            }
        )
        self.assertEqual(under["checks"]["R18"]["status"], "PASS")
        self.assertIn("23.95h", under["checks"]["R18"]["reason"])

        # Exact 24.0h -> FAIL (MINOR)
        exact = at.evaluate_math(
            {
                **base,
                "staff_response_gaps": [
                    {
                        "label": "Exact 24h wait",
                        "started_at": "Dec 13, 2026 12:00 PM",
                        "responded_at": "Dec 14, 2026 12:00 PM",
                    }
                ],
            }
        )
        self.assertEqual(exact["checks"]["R18"]["status"], "FAIL")

        # Placeholder ack does not reset clock: Dec 13 12:39 PM -> Dec 14 1:36 PM = 24.95h -> FAIL
        slow = at.evaluate_math(
            {
                **base,
                "staff_response_gaps": [
                    {
                        "label": "Draft after theme reply",
                        "started_at": "Dec 13, 2026 12:39 PM",
                        "responded_at": "Dec 14, 2026 1:36 PM",
                    }
                ],
            }
        )
        self.assertEqual(slow["checks"]["R18"]["status"], "FAIL")
        self.assertIn("24.95h", slow["checks"]["R18"]["reason"])

        # Excused >= 24h gap -> PASS
        excused = at.evaluate_math(
            {
                **base,
                "staff_response_gaps": [
                    {
                        "label": "Scheduled start",
                        "elapsed_hours": 30.0,
                        "excused": True,
                        "excuse_reason": "Host requested start tomorrow",
                    }
                ],
            }
        )
        self.assertEqual(excused["checks"]["R18"]["status"], "PASS")
        self.assertIn("Excused gap(s)", excused["checks"]["R18"]["reason"])

        # Cancelled without launch: no stall -> NOT_APPLICABLE; unexcused >=24h stall -> FAIL
        cancelled_clean = at.evaluate_math(
            {
                **base,
                "ticket_cancelled_without_launch": True,
                "staff_response_gaps": [{"label": "Quick reply", "elapsed_hours": 2.0}],
            }
        )
        self.assertEqual(cancelled_clean["checks"]["R18"]["status"], "NOT_APPLICABLE")

        cancelled_stalled = at.evaluate_math(
            {
                **base,
                "ticket_cancelled_without_launch": True,
                "staff_response_gaps": [{"label": "Abandoned after stall", "elapsed_hours": 28.0}],
            }
        )
        self.assertEqual(cancelled_stalled["checks"]["R18"]["status"], "FAIL")

        # Omitted on non-cancelled ticket -> UNCLEAR
        omitted = at.evaluate_math(base)
        self.assertEqual(omitted["checks"]["R18"]["status"], "UNCLEAR")

        # Invalid or negative timestamps -> UNCLEAR
        bad_ts = at.evaluate_math(
            {
                **base,
                "staff_response_gaps": [
                    {
                        "label": "Negative gap",
                        "started_at": "Dec 14, 2026 2:00 PM",
                        "responded_at": "Dec 14, 2026 1:00 PM",
                    }
                ],
            }
        )
        self.assertEqual(bad_ts["checks"]["R18"]["status"], "UNCLEAR")

        # build_and_record rollup: only R18 FAIL -> MINOR_FAIL
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache_file = tmp_path / "elvebredd-cache.json"
            audits_dir = tmp_path / "audits"
            index_file = tmp_path / "audit-index.json"
            t0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
            at.cache_set_batch(
                cache_file,
                [
                    {"item": "Frost Dragon", "variant": "Normal", "potions": "FR", "shark_value": 335.0},
                    {"item": "Wild Boar", "variant": "N", "potions": "R", "shark_value": 7.0},
                ],
                now=t0,
            )
            compact = {
                "url": SAMPLE_URL,
                "opened_at": "Dec 13, 2026 9:37 AM",
                "closed_at": "Dec 18, 2026 5:42 PM",
                "timezone_offset_hours": 2,
                "donor": {"username": "hamter", "roles": ["@Members", "@Level 10"]},
                "staff": ["alwaysmars"],
                "requested_type": "GIVEAWAY",
                "posted_link": "https://discord.com/channels/1128017896648491068/1131276440839659580/1582448674095501345",
                "form_details": {
                    "item_category": "ADOPT_ME",
                    "duration_minutes": 1440,
                    "claim_time_minutes": 1440,
                    "winner_count": 1,
                    "bypasser_count": 1,
                    "total_item_count": 1,
                    "is_drawing": False,
                    "requirements_summary": "Send image in #chat",
                },
                "per_winner_payouts": [
                    {"winner_index": 1, "items": [{"name": "Wild Boar", "variant": "N", "potions": "R", "quantity": 1}]}
                ],
                "closeout": {
                    "is_completed_payout": True,
                    "gw_proofs_link": "https://discord.com/channels/1128017896648491068/1131385166238072883/999",
                    "gw_proofs_posted_at": "Dec 18, 2026 5:25 PM",
                    "host_replied_after_proofs": True,
                },
                "staff_response_gaps": [
                    {
                        "label": "Draft after theme reply",
                        "started_at": "Dec 13, 2026 12:39 PM",
                        "responded_at": "Dec 14, 2026 1:36 PM",
                    }
                ],
                "qualitative_rules": {
                    "R1": {"status": "PASS", "evidence": [], "reason": "Complete form."},
                    "R2": {"status": "PASS", "evidence": [], "reason": "Proof verified."},
                    "R7": {"status": "PASS", "evidence": [], "reason": "Clean."},
                    "R8": {"status": "NOT_APPLICABLE", "evidence": [], "reason": "No ping."},
                    "R10": {"status": "NOT_APPLICABLE", "evidence": [], "reason": "No profile req."},
                    "R11": {"status": "NOT_APPLICABLE", "evidence": [], "reason": "No appreciation."},
                    "R12": {"status": "PASS", "evidence": [], "reason": "Formatted."},
                    "R13": {"status": "PASS", "evidence": [], "reason": "Proportionate."},
                },
            }
            rec = at.build_and_record(
                compact,
                cache_file=cache_file,
                audits_dir=audits_dir,
                index_file=index_file,
                now=t0 + timedelta(minutes=30),
            )
            self.assertEqual(rec["verdict"], "MINOR_FAIL")
            saved = json.loads((audits_dir / "1583306609730519060.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["verdict"]["minor_fails"], 1)
            self.assertEqual(saved["verdict"]["critical_fails"], 0)
            r18 = next(r for r in saved["rule_results"] if r["rule_id"] == "R18")
            self.assertEqual(r18["status"], "FAIL")
            self.assertEqual(r18["severity"], "MINOR")


if __name__ == "__main__":
    unittest.main()

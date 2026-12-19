"""Color-coded Discord embeds & detailed flagged-ticket thread formatters."""

from __future__ import annotations

from typing import Any

import discord

from bot.pipeline import AuditRunResult

_VERDICT_COLORS: dict[str, int] = {
    "PASS": 0x2ECC71,        # Green
    "MINOR_FAIL": 0xF39C12,  # Amber
    "FAIL": 0xE74C3C,        # Red
    "UNCLEAR": 0x3498DB,     # Blue
}

_VERDICT_BADGES: dict[str, str] = {
    "PASS": "✅ PASS",
    "MINOR_FAIL": "⚠️ MINOR_FAIL",
    "FAIL": "❌ FAIL",
    "UNCLEAR": "🔎 UNCLEAR",
}


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def build_summary_embed(result: AuditRunResult) -> discord.Embed:
    """Build the compact color-coded embed posted in `#audit-logs`."""
    rec = result.record
    ticket = rec["ticket"]
    verdict = rec["verdict"]
    valuation = rec["valuation"]
    overall = str(verdict["overall"])

    badge = _VERDICT_BADGES.get(overall, overall)
    color = _VERDICT_COLORS.get(overall, 0x95A5A6)
    slug = ticket.get("slug") or f"ticket-{ticket['channel_id']}"

    embed = discord.Embed(
        title=_truncate(f"{badge} — {slug}", 256),
        url=ticket["url"] if str(ticket["url"]).startswith("http") else None,
        description=_truncate(str(verdict.get("summary") or "No summary."), 4096),
        color=color,
    )

    staff_names = ", ".join(s["username"] for s in (ticket.get("staff") or [])) or "Unknown"
    donor_name = ticket.get("donor", {}).get("username") or "Unknown"
    embed.add_field(name="Main Staff", value=f"`{staff_names}`", inline=True)
    embed.add_field(name="Donor", value=f"`{donor_name}`", inline=True)
    embed.add_field(name="Ticket ID", value=f"`{ticket['channel_id']}`", inline=True)

    cat_str = (
        f"{ticket.get('requested_type', 'UNKNOWN')} → "
        f"{valuation.get('computed_category', 'UNCLEAR')} "
        f"(Posted: {ticket.get('posted_channel_category', 'MISSING')})"
    )
    embed.add_field(name="Category", value=_truncate(cat_str, 1024), inline=True)

    min_shark = valuation.get("min_winner_shark_value")
    tot_frost = valuation.get("total_frost_value")
    val_parts: list[str] = []
    if min_shark is not None:
        val_parts.append(f"Min: **{min_shark:.2f}** Shark")
    if tot_frost is not None:
        val_parts.append(f"Total: **{tot_frost:.4f}** Frost")
    if not val_parts:
        val_parts.append(rec.get("form_details", {}).get("item_category", "N/A"))
    embed.add_field(name="Valuation", value=" • ".join(val_parts), inline=True)

    flagged = [
        f"**{r['rule_id']}** (`{r['status']}`)"
        for r in rec.get("rule_results", [])
        if r["status"] in {"FAIL", "UNCLEAR"}
    ]
    embed.add_field(
        name="Flagged Rules",
        value=", ".join(flagged) if flagged else "None",
        inline=True,
    )

    not_vis = verdict.get("not_visible_rules") or []
    if not_vis:
        embed.add_field(
            name="Not Visible in Transcript",
            value=", ".join(f"`{r}`" for r in not_vis),
            inline=False,
        )

    total_tokens = result.tokens_in + result.tokens_out
    secs = result.latency_ms / 1000.0
    esc_tag = " (escalated)" if result.escalated else ""
    embed.set_footer(
        text=f"{secs:.1f}s • {total_tokens:,} tokens ({result.tokens_in:,} in / {result.tokens_out:,} out) • {result.model_used}{esc_tag}"
    )
    return embed


def build_flagged_thread_messages(result: AuditRunResult) -> list[str]:
    """Build detailed breakdown message(s) posted inside the auto-created thread for flagged tickets."""
    rec = result.record
    ticket = rec["ticket"]
    valuation = rec["valuation"]
    lines: list[str] = []

    flagged_rules = [
        r for r in rec.get("rule_results", []) if r["status"] in {"FAIL", "UNCLEAR"}
    ]
    if flagged_rules:
        lines.append("### Flagged Rules Breakdown")
        for rule in flagged_rules:
            lines.append(
                f"- **{rule['rule_id']}** (`{rule['severity']}` — **{rule['status']}**): {rule['reason']}"
            )
            for ev in rule.get("evidence") or []:
                quote = _truncate(str(ev.get("quote") or "").replace("\n", " "), 220)
                lines.append(f"  > `{ev.get('message_ref', '?')}` by `{ev.get('author', '?')}`: {quote}")

    payouts = valuation.get("per_winner_payouts") or []
    if payouts:
        lines.append("\n### Per-Winner Valuation")
        for wp in payouts:
            item_strs = []
            for it in wp.get("items") or []:
                val_part = (
                    f"{it['unit_shark_value']} Shark"
                    if it.get("unit_shark_value") is not None
                    else (
                        f"{it['unit_robux']} Robux"
                        if it.get("unit_robux") is not None
                        else "N/A"
                    )
                )
                item_strs.append(
                    f"{it['quantity']}x {it['name']} ({it['variant']} {it['potions']}) [{val_part}]"
                )
            lines.append(f"- **Winner {wp['winner_index']}:** " + ", ".join(item_strs))

    vu = valuation.get("value_updates_check") or {}
    if vu.get("checked") and vu.get("historical_notes"):
        lines.append(f"\n### Value Updates History\n- {_truncate(str(vu['historical_notes']), 400)}")

    img_checks = rec.get("image_checks") or []
    if img_checks:
        lines.append("\n### Image Checks")
        for ic in img_checks:
            lines.append(
                f"- `{ic['message_ref']}` [**{ic['proof_type']}** / **{ic['status']}**]: "
                f"{_truncate(str(ic.get('notes') or ''), 220)}"
            )

    if ticket.get("posted_link"):
        lines.append(f"\n**Launch Link:** {ticket['posted_link']}")

    full_text = "\n".join(lines).strip()
    if not full_text:
        return []

    # Chunk cleanly under Discord's 2,000 character limit
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in full_text.splitlines():
        add_len = len(line) + 1
        if current and (current_len + add_len) > 1900:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += add_len
    if current:
        chunks.append("\n".join(current))
    return chunks


def build_ephemeral_summary(
    result: AuditRunResult,
    *,
    log_jump_url: str | None = None,
) -> str:
    """Short ephemeral status reply shown to the user after right-clicking a message."""
    verdict = result.record["verdict"]
    overall = str(verdict["overall"])
    badge = _VERDICT_BADGES.get(overall, overall)
    flagged = [
        f"{r['rule_id']}({r['status']})"
        for r in result.record.get("rule_results", [])
        if r["status"] in {"FAIL", "UNCLEAR"}
    ]
    total_tokens = result.tokens_in + result.tokens_out
    secs = result.latency_ms / 1000.0

    parts = [
        f"**{badge}** — `{result.channel_id}` ({secs:.1f}s • {total_tokens:,} tokens)",
        f"**Flagged:** {', '.join(flagged) if flagged else 'None'}",
        _truncate(str(verdict.get("summary") or ""), 450),
    ]
    if log_jump_url:
        parts.append(f"📋 **Full Log:** {log_jump_url}")
    return "\n".join(parts)

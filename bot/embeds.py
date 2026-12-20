"""Color-coded Discord embeds & detailed flagged-ticket thread formatters."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import discord

from bot.pipeline import AuditRunResult
from scripts import audit_tools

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
        elve_frost = audit_tools.elvebredd_frost_round(tot_frost)
        if elve_frost is not None and abs(elve_frost - float(tot_frost)) >= 0.00005:
            val_parts.append(f"Total: **{elve_frost:.2f}** Frost ({float(tot_frost):.4f} exact)")
        elif elve_frost is not None:
            val_parts.append(f"Total: **{elve_frost:.2f}** Frost")
        else:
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


def _format_shark(value: float) -> str:
    """Format a Shark value compactly without trailing zeros."""
    v = float(value)
    if v >= 1000:
        formatted = f"{v:,.2f}"
    elif v >= 1:
        formatted = f"{v:.4f}"
    else:
        formatted = f"{v:.4f}"
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    return formatted


def _format_frost(shark: float, frost_baseline: float | None) -> str:
    """Format the Frost equivalent (`shark / frost_baseline`), or empty string if unavailable."""
    if frost_baseline is None or frost_baseline <= 0:
        return ""
    f_val = float(shark) / float(frost_baseline)
    if f_val <= 0:
        return "0"
    if f_val >= 10:
        txt = f"{f_val:,.2f}".rstrip("0").rstrip(".")
    elif f_val >= 1:
        txt = f"{f_val:.2f}".rstrip("0").rstrip(".")
    elif f_val >= 0.01:
        txt = f"{f_val:.3f}".rstrip("0").rstrip(".")
    elif f_val >= 0.0001:
        txt = f"{f_val:.4f}".rstrip("0").rstrip(".")
    else:
        return "<0.0001"
    return txt


def _format_relative_age(updated_iso: str | None) -> str:
    """Return a concise relative age string (e.g. `2d ago`) when an entry is >24h old."""
    if not updated_iso:
        return ""
    try:
        dt = audit_tools.parse_iso_dt(updated_iso)
    except Exception:
        return ""
    hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    if hours <= 24.0:
        return ""
    if hours < 48.0:
        return f"cached {int(hours)}h ago"
    days = int(hours // 24)
    return f"cached {days}d ago"


def build_value_embed(
    result: dict[str, Any],
    *,
    variant: str | None = None,
    potions: str | None = None,
) -> discord.Embed:
    """Build a clean Shark + Frost valuation embed for `/value`."""
    item_name = str(result.get("item") or result.get("query") or "Unknown Item").strip()
    raw_query = str(result.get("query") or "").strip()
    matched_via = result.get("matched_via")
    variations: dict[tuple[str, str], float] = dict(result.get("variations") or {})
    frost_baseline: float | None = result.get("frost_baseline")
    catalog_meta: dict[str, Any] = dict(result.get("catalog_meta") or {})

    sel_var = audit_tools.canonicalize_variant(variant) if variant else None
    sel_pot = audit_tools.canonicalize_potions(potions) if potions else None
    var_labels = {"Normal": "Normal", "N": "Neon", "M": "Mega"}
    pot_labels = {"NP": "No Potion", "R": "Ride", "F": "Fly", "FR": "Fly Ride"}

    desc_lines: list[str] = []
    if matched_via in {"alias", "fuzzy"} and raw_query and raw_query.lower() != item_name.lower():
        desc_lines.append(f"*Matched from `{raw_query}`*")

    # Highlight banner if user passed variant and/or potions filter
    if sel_var and sel_pot:
        sel_val = variations.get((sel_var, sel_pot))
        label = f"{var_labels.get(sel_var, sel_var)} {pot_labels.get(sel_pot, sel_pot)} ({sel_var} {sel_pot})"
        if sel_val is not None:
            frost_txt = _format_frost(sel_val, frost_baseline)
            frost_suffix = f" • **{frost_txt}** Frost" if frost_txt else ""
            desc_lines.append(f"▸ **{label}:** **{_format_shark(sel_val)}** Shark{frost_suffix}")
        else:
            desc_lines.append(f"▸ **{label}:** Not listed on Elvebredd")
    elif sel_var:
        row_parts: list[str] = []
        for p in ("NP", "R", "F", "FR"):
            v = variations.get((sel_var, p))
            if v is not None:
                row_parts.append(f"{p}: **{_format_shark(v)}**")
        if row_parts:
            desc_lines.append(f"▸ **{var_labels.get(sel_var, sel_var)}:** " + " • ".join(row_parts))
    elif sel_pot:
        col_parts: list[str] = []
        for vr in ("Normal", "N", "M"):
            v = variations.get((vr, sel_pot))
            if v is not None:
                col_parts.append(f"{var_labels[vr]}: **{_format_shark(v)}**")
        if col_parts:
            desc_lines.append(f"▸ **{pot_labels.get(sel_pot, sel_pot)} ({sel_pot}):** " + " • ".join(col_parts))

    embed = discord.Embed(
        title=_truncate(item_name, 256),
        description="\n".join(desc_lines) if desc_lines else None,
        color=0x0EA5E9,
    )

    non_default_keys = [k for k in variations if k != ("Normal", "NP")]
    if not non_default_keys and ("Normal", "NP") in variations:
        # Single-variation item (potion, egg, toy, vehicle, pet wear, etc.)
        base_val = variations[("Normal", "NP")]
        frost_txt = _format_frost(base_val, frost_baseline)
        val_str = f"**{_format_shark(base_val)}** Shark"
        if frost_txt:
            val_str += f" • **{frost_txt}** Frost"
        embed.add_field(name="Value", value=val_str, inline=False)
    else:
        for vr, title in (("Normal", "Normal"), ("N", "Neon"), ("M", "Mega")):
            lines: list[str] = []
            has_any = False
            for p in ("NP", "R", "F", "FR"):
                val = variations.get((vr, p))
                is_selected = (sel_var is None or sel_var == vr) and (sel_pot is None or sel_pot == p) and (
                    sel_var is not None or sel_pot is not None
                )
                prefix = "▸ " if is_selected else ""
                if val is not None:
                    has_any = True
                    frost_txt = _format_frost(val, frost_baseline)
                    frost_part = f" ({frost_txt} F)" if frost_txt else ""
                    lines.append(f"{prefix}`{p:<2}` **{_format_shark(val)}**{frost_part}")
                else:
                    lines.append(f"{prefix}`{p:<2}` —")
            if has_any or vr == "Normal":
                embed.add_field(name=title, value="\n".join(lines), inline=True)

    footer_parts: list[str] = []
    ver = catalog_meta.get("version")
    footer_parts.append(f"Elvebredd v{ver}" if ver else "Elvebredd Cache")
    if frost_baseline is not None:
        footer_parts.append(f"Frost = {_format_shark(frost_baseline)} Shark")
        if non_default_keys:
            footer_parts.append("F = Frost")
    age_note = _format_relative_age(result.get("updated_at"))
    if age_note:
        footer_parts.append(age_note)
    embed.set_footer(text=" • ".join(footer_parts))
    return embed

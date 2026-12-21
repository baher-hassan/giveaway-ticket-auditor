"""Discord commands and interactive UI for automated weekly staff feedback."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import discord
from discord import app_commands

from bot.config import BotConfig
from bot.feedback_core import (
    DEFAULT_FEEDBACK_CONFIG,
    DEFAULT_FEEDBACK_TEMPLATE,
    KNOWN_PLACEHOLDERS,
    CairoWeekWindow,
    StaffWeeklyStats,
    WeeklyLeaderboard,
    build_sample_values,
    build_template_values,
    build_weekly_leaderboard,
    compute_cairo_week_window,
    format_score,
    format_score_with_denom,
    normalize_feedback_config,
    parse_aliases_csv,
    parse_giveaway_boat_embed,
    parse_score_value,
    render_feedback_template,
    roster_entry_keys,
    templatize_feedback_message,
)
from bot.llm_auditor import DailyQuotaExceededError, GeminiAuditor
from bot.storage import AuditStore

logger = logging.getLogger(__name__)

FEEDBACK_CONFIG_META_KEY = "feedback_config_v1"
_MAX_CONTENT_LEN = 1990
_UNAUTHORIZED_MSG = "⛔ You are not authorized to use staff feedback commands."


def _truncate_content(text: str, limit: int = _MAX_CONTENT_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 2].rstrip() + "…"


def _format_copy_block(rendered: str) -> str:
    fence = "```"
    if "```" in rendered:
        fence = "````"
    overhead = len(fence) * 2 + 2
    body = _truncate_content(rendered, _MAX_CONTENT_LEN - overhead)
    return f"{fence}\n{body}\n{fence}"


def _load_feedback_config(store: AuditStore) -> dict[str, Any]:
    raw = store.get_meta_json(FEEDBACK_CONFIG_META_KEY, DEFAULT_FEEDBACK_CONFIG)
    return normalize_feedback_config(raw)


def _get_effective_template(store: AuditStore, user_id: int) -> tuple[str, bool]:
    row = store.get_reviewer_template(user_id)
    if row and str(row.get("template_text") or "").strip():
        return str(row["template_text"]), True
    return DEFAULT_FEEDBACK_TEMPLATE, False


def _build_template_embed(
    *,
    template_text: str,
    is_custom: bool,
    detected: list[str] | None = None,
    period_label: str,
    next_unix: int,
    title: str = "📝 Your Feedback Template",
) -> discord.Embed:
    sample_vals = build_sample_values(period_label=period_label, next_unix=next_unix)
    preview = render_feedback_template(template_text, sample_vals)
    embed = discord.Embed(
        title=title,
        color=discord.Color.blurple(),
        description=(
            f"**Status:** {'Custom saved template' if is_custom else 'Default template (not customized yet)'}\n"
            f"**Supported placeholders:** " + ", ".join(f"`{{{p}}}`" for p in KNOWN_PLACEHOLDERS)
        ),
    )
    if detected is not None:
        missing = [p for p in ("name", "date_range", "messages", "tickets", "handling_score", "comments") if p not in detected]
        det_str = ", ".join(f"`{{{p}}}`" for p in detected) if detected else "(none auto-detected)"
        if missing:
            det_str += "\n⚠️ Not auto-detected: " + ", ".join(f"`{{{p}}}`" for p in missing)
        embed.add_field(name="Detected Fields", value=det_str[:1024], inline=False)

    embed.add_field(
        name="Raw Template",
        value=f"```\n{_truncate_content(template_text, 980)}\n```",
        inline=False,
    )
    embed.add_field(
        name="Sample Preview",
        value=_truncate_content(preview, 1020),
        inline=False,
    )
    return embed


class _RawTemplateModal(discord.ui.Modal, title="Edit Raw Feedback Template"):
    template_input = discord.ui.TextInput(
        label="Template (keep {placeholders} and emojis)",
        style=discord.TextStyle.paragraph,
        max_length=1800,
        required=True,
    )

    def __init__(self, view: "TemplateManagerView", current_template: str) -> None:
        super().__init__()
        self._parent_view = view
        self.template_input.default = current_template[:1800]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        new_tpl = str(self.template_input.value).strip()
        if not new_tpl:
            await interaction.response.send_message("Template cannot be empty.", ephemeral=True)
            return
        self._parent_view.draft_template = new_tpl
        self._parent_view.is_draft = True
        self._parent_view.enable_save()
        embed = _build_template_embed(
            template_text=new_tpl,
            is_custom=False,
            period_label=self._parent_view.window.period_label,
            next_unix=self._parent_view.window.next_feedback_unix,
            title="📝 Template Draft (Unsaved)",
        )
        await interaction.response.edit_message(embed=embed, view=self._parent_view)


class _PasteTemplateModal(discord.ui.Modal, title="Paste Old Feedback Message"):
    raw_input = discord.ui.TextInput(
        label="Paste a past Discord feedback message as-is",
        style=discord.TextStyle.paragraph,
        max_length=1800,
        required=True,
        placeholder="Paste your previous review here including custom emojis & text...",
    )

    def __init__(self, view: "TemplateManagerView") -> None:
        super().__init__()
        self._parent_view = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_text = str(self.raw_input.value).strip()
        converted, detected = templatize_feedback_message(raw_text)
        self._parent_view.last_raw_source = raw_text
        self._parent_view.draft_template = converted
        self._parent_view.is_draft = True
        self._parent_view.enable_save()
        self._parent_view.ai_btn.disabled = False
        embed = _build_template_embed(
            template_text=converted,
            is_custom=False,
            detected=detected,
            period_label=self._parent_view.window.period_label,
            next_unix=self._parent_view.window.next_feedback_unix,
            title="📝 Converted Template Draft (Click Save)",
        )
        await interaction.response.edit_message(embed=embed, view=self._parent_view)


class TemplateManagerView(discord.ui.View):
    """Interactive view for pasting, editing, AI-detecting, saving, and resetting reviewer templates."""

    def __init__(
        self,
        *,
        owner_id: int,
        store: AuditStore,
        llm: GeminiAuditor | None,
        window: CairoWeekWindow,
        current_template: str,
        is_custom: bool,
    ) -> None:
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.store = store
        self.llm = llm
        self.window = window
        self.draft_template = current_template
        self.last_raw_source: str | None = None
        self.is_custom = is_custom
        self.is_draft = False

        self.save_btn = discord.ui.Button(
            label="Save Template",
            style=discord.ButtonStyle.success,
            disabled=True,
            row=0,
        )
        self.save_btn.callback = self._on_save

        self.paste_btn = discord.ui.Button(
            label="Paste Old Feedback",
            style=discord.ButtonStyle.primary,
            row=0,
        )
        self.paste_btn.callback = self._on_paste

        self.edit_btn = discord.ui.Button(
            label="Edit Raw",
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        self.edit_btn.callback = self._on_edit

        self.ai_btn = discord.ui.Button(
            label="Try AI Detect",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            row=1,
        )
        self.ai_btn.callback = self._on_ai_detect

        self.reset_btn = discord.ui.Button(
            label="Reset to Default",
            style=discord.ButtonStyle.danger,
            disabled=not is_custom,
            row=1,
        )
        self.reset_btn.callback = self._on_reset

        self.add_item(self.paste_btn)
        self.add_item(self.edit_btn)
        self.add_item(self.save_btn)
        self.add_item(self.ai_btn)
        self.add_item(self.reset_btn)

    def enable_save(self) -> None:
        self.save_btn.disabled = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the user who opened this template editor can modify it.", ephemeral=True
            )
            return False
        return True

    async def _on_paste(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(_PasteTemplateModal(self))

    async def _on_edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(_RawTemplateModal(self, self.draft_template))

    async def _on_ai_detect(self, interaction: discord.Interaction) -> None:
        if not self.last_raw_source:
            await interaction.response.send_message("Paste an old feedback message first.", ephemeral=True)
            return
        if self.llm is None:
            await interaction.response.send_message("Gemini is not configured.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            ai_tpl = await self.llm.templatize_feedback_example(self.last_raw_source)
        except DailyQuotaExceededError:
            await interaction.followup.send("Daily Gemini quota reached. Use **Edit Raw** to adjust placeholders.", ephemeral=True)
            return
        except Exception as exc:
            await interaction.followup.send(f"AI template detection failed: `{exc}`", ephemeral=True)
            return

        self.draft_template = ai_tpl
        self.is_draft = True
        self.enable_save()
        embed = _build_template_embed(
            template_text=ai_tpl,
            is_custom=False,
            period_label=self.window.period_label,
            next_unix=self.window.next_feedback_unix,
            title="🤖 AI-Detected Template Draft (Click Save)",
        )
        await interaction.edit_original_response(embed=embed, view=self)

    async def _on_save(self, interaction: discord.Interaction) -> None:
        self.store.save_reviewer_template(
            self.owner_id,
            self.draft_template,
            sample_source=self.last_raw_source,
        )
        self.is_custom = True
        self.is_draft = False
        self.save_btn.disabled = True
        self.reset_btn.disabled = False
        embed = _build_template_embed(
            template_text=self.draft_template,
            is_custom=True,
            period_label=self.window.period_label,
            next_unix=self.window.next_feedback_unix,
            title="✅ Feedback Template Saved",
        )
        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_reset(self, interaction: discord.Interaction) -> None:
        self.store.delete_reviewer_template(self.owner_id)
        self.draft_template = DEFAULT_FEEDBACK_TEMPLATE
        self.is_custom = False
        self.is_draft = False
        self.save_btn.disabled = True
        self.reset_btn.disabled = True
        self.ai_btn.disabled = True
        embed = _build_template_embed(
            template_text=DEFAULT_FEEDBACK_TEMPLATE,
            is_custom=False,
            period_label=self.window.period_label,
            next_unix=self.window.next_feedback_unix,
            title="↩️ Reset to Default Template",
        )
        await interaction.response.edit_message(embed=embed, view=self)


@dataclass
class FeedbackDraftState:
    """Mutable state behind an interactive `/feedback` preview message."""

    staff_id: int | None
    display_name: str
    discord_user_id: int | None
    window: CairoWeekWindow
    leaderboard: WeeklyLeaderboard
    entry: StaffWeeklyStats
    template_text: str
    weekly_giveaway: bool
    weekly_giveaway_link: str | None
    messages_count: int | None
    messages_captured_at: str | None
    messages_score: float | str | None
    tickets_score: float | str | None
    handling_score: float | str | None
    participation_score: float | str | None
    comments: str
    extra_note: str | None = None
    logged: bool = False
    log_jump_url: str | None = None

    def render(self) -> str:
        values = build_template_values(
            display_name=self.display_name,
            discord_user_id=self.discord_user_id,
            period_label=self.window.period_label,
            weekly_giveaway=self.weekly_giveaway,
            weekly_giveaway_link=self.weekly_giveaway_link,
            messages_count=self.messages_count,
            messages_score=self.messages_score,
            ticket_count=self.entry.ticket_count,
            tickets_score=self.tickets_score,
            handling_score=self.handling_score,
            participation_score=self.participation_score,
            comments=self.comments,
            next_feedback_unix=self.window.next_feedback_unix,
        )
        return render_feedback_template(self.template_text, values)

    def build_embed(self) -> discord.Embed:
        color = discord.Color.green() if self.logged else discord.Color.gold() if self.leaderboard.is_low_volume else discord.Color.blurple()
        title = f"📊 Weekly Feedback Preview — {self.display_name} ({self.window.period_label})"
        if self.logged:
            title = f"✅ Feedback Logged — {self.display_name} ({self.window.period_label})"

        embed = discord.Embed(title=title, color=color)

        lb_lines: list[str] = []
        for idx, e in enumerate(self.leaderboard.entries[:20], start=1):
            marker = " ◀" if (e.staff_id == self.staff_id and self.staff_id is not None) or (e.key == self.entry.key) else ""
            lb_lines.append(
                f"`{idx}.` **{e.display_name}**: **{e.ticket_count}** ticket(s) → `{format_score_with_denom(e.tickets_score)}`{marker}"
            )
        if not lb_lines:
            lb_lines.append("(No staff or tickets found for this week.)")

        lb_header = (
            f"Total week tickets: **{self.leaderboard.total_tickets}** | "
            f"Active staff: **{self.leaderboard.active_staff_count}** | "
            f"Top count: **{self.leaderboard.max_tickets}**"
        )
        if self.leaderboard.is_low_volume:
            lb_header += "\n⚠️ **Low-volume week** (`total ≤ active staff`): 0-ticket scores softened."

        embed.add_field(
            name=f"Weekly Ticket Leaderboard ({self.window.week_key})",
            value=_truncate_content(f"{lb_header}\n" + "\n".join(lb_lines), 1020),
            inline=False,
        )

        if self.messages_count is not None:
            cap_note = f" (captured `{self.messages_captured_at[:16].replace('T', ' ')}Z`)" if self.messages_captured_at else " (manual override)"
            msg_line = f"**{self.messages_count:,}**{cap_note} → score: `{format_score_with_denom(self.messages_score)}`"
        else:
            msg_line = "No Giveaway Boat capture found for this week. Use **Capture Messages** or `messages_override`."
        embed.add_field(name="Weekly Messages", value=msg_line[:1024], inline=False)

        tkt_summary = (
            f"Tickets: **{self.entry.ticket_count}** (`{format_score_with_denom(self.tickets_score)}`) | "
            f"Handling: `{format_score_with_denom(self.handling_score)}` | "
            f"Participation: `{format_score_with_denom(self.participation_score)}`\n"
            f"Fails: **{self.entry.critical_fails}** critical, **{self.entry.minor_fails}** minor"
        )
        embed.add_field(name="Scores & Handling", value=tkt_summary[:1024], inline=False)

        if self.log_jump_url:
            embed.add_field(name="Logged", value=f"[Jump to #feedback-logs message]({self.log_jump_url})", inline=False)

        embed.set_footer(text=f"Window: {self.window.period_label} | Copy block below")
        return embed


class _EditFeedbackModal(discord.ui.Modal, title="Edit Scores & Comments"):
    messages_score_input = discord.ui.TextInput(
        label="Messages Score (0-10 or N/A)",
        max_length=12,
        required=False,
    )
    tickets_score_input = discord.ui.TextInput(
        label="Tickets Score (0-10 or N/A)",
        max_length=12,
        required=False,
    )
    handling_score_input = discord.ui.TextInput(
        label="Handling Score (0-10 or N/A)",
        max_length=12,
        required=False,
    )
    participation_score_input = discord.ui.TextInput(
        label="Participation Score (0-10 or N/A)",
        max_length=12,
        required=False,
    )
    comments_input = discord.ui.TextInput(
        label="Additional Comments",
        style=discord.TextStyle.paragraph,
        max_length=1200,
        required=False,
    )

    def __init__(self, view: "FeedbackPreviewView") -> None:
        super().__init__()
        self._parent_view = view
        st = view.state
        self.messages_score_input.default = format_score(st.messages_score) if st.messages_score is not None else ""
        self.tickets_score_input.default = format_score(st.tickets_score) if st.tickets_score is not None else ""
        self.handling_score_input.default = format_score(st.handling_score) if st.handling_score is not None else ""
        self.participation_score_input.default = format_score(st.participation_score) if st.participation_score is not None else ""
        self.comments_input.default = st.comments[:1200]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        st = self._parent_view.state
        parsed_msg = parse_score_value(self.messages_score_input.value)
        parsed_tkt = parse_score_value(self.tickets_score_input.value)
        parsed_hnd = parse_score_value(self.handling_score_input.value)
        parsed_prt = parse_score_value(self.participation_score_input.value)
        if parsed_msg is not None:
            st.messages_score = parsed_msg
        if parsed_tkt is not None:
            st.tickets_score = parsed_tkt
        if parsed_hnd is not None:
            st.handling_score = parsed_hnd
        if parsed_prt is not None:
            st.participation_score = parsed_prt
        st.comments = str(self.comments_input.value).strip() or "Good job!"

        rendered = st.render()
        await interaction.response.edit_message(
            content=_format_copy_block(rendered),
            embed=st.build_embed(),
            view=self._parent_view,
        )


class FeedbackPreviewView(discord.ui.View):
    """Interactive controls on `/feedback` ephemeral preview."""

    def __init__(
        self,
        *,
        owner_id: int,
        state: FeedbackDraftState,
        store: AuditStore,
        llm: GeminiAuditor | None,
        get_feedback_log_channel: Callable[[], Awaitable[discord.abc.Messageable | None]],
    ) -> None:
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.state = state
        self.store = store
        self.llm = llm
        self.get_feedback_log_channel = get_feedback_log_channel

        self.edit_btn = discord.ui.Button(label="Edit Scores & Comments", style=discord.ButtonStyle.secondary)
        self.edit_btn.callback = self._on_edit

        self.polish_btn = discord.ui.Button(label="Polish with AI", style=discord.ButtonStyle.primary)
        self.polish_btn.callback = self._on_polish

        self.confirm_btn = discord.ui.Button(label="Confirm & Log", style=discord.ButtonStyle.success)
        self.confirm_btn.callback = self._on_confirm

        self.add_item(self.edit_btn)
        self.add_item(self.polish_btn)
        self.add_item(self.confirm_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the reviewer who generated this feedback can edit or log it.", ephemeral=True
            )
            return False
        return True

    async def _on_edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(_EditFeedbackModal(self))

    async def _on_polish(self, interaction: discord.Interaction) -> None:
        if self.llm is None:
            await interaction.response.send_message("Gemini is not configured.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            polished = await self.llm.polish_feedback_comments(
                staff_name=self.state.display_name,
                ticket_count=self.state.entry.ticket_count,
                mistake_bullets=self.state.entry.mistake_bullets,
                existing_note=self.state.extra_note or (
                    self.state.comments if not self.state.entry.mistake_bullets else None
                ),
            )
        except DailyQuotaExceededError:
            await interaction.followup.send("Daily Gemini quota reached; edit comments manually instead.", ephemeral=True)
            return
        except Exception as exc:
            await interaction.followup.send(f"Could not polish comments: `{exc}`", ephemeral=True)
            return

        self.state.comments = polished
        rendered = self.state.render()
        await interaction.edit_original_response(
            content=_format_copy_block(rendered),
            embed=self.state.build_embed(),
            view=self,
        )

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        if self.state.logged:
            await interaction.response.send_message("This feedback is already logged.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rendered = self.state.render()

        log_msg_id: int | None = None
        log_jump_url: str | None = None
        channel = await self.get_feedback_log_channel()
        log_warning = ""
        if channel is not None:
            try:
                meta_embed = discord.Embed(
                    title=f"Weekly Feedback — {self.state.display_name} ({self.state.window.period_label})",
                    color=discord.Color.green(),
                    description=(
                        f"Reviewer: <@{interaction.user.id}>\n"
                        f"Messages: **{self.state.messages_count:,}** (`{format_score_with_denom(self.state.messages_score)}`)"
                        if self.state.messages_count is not None
                        else f"Reviewer: <@{interaction.user.id}>\nMessages: **?** (`{format_score_with_denom(self.state.messages_score)}`)"
                    ),
                )
                meta_embed.add_field(
                    name="Tickets",
                    value=(
                        f"**{self.state.entry.ticket_count}** of max **{self.state.leaderboard.max_tickets}** "
                        f"(`{format_score_with_denom(self.state.tickets_score)}`)"
                        + (" · Low-volume week" if self.state.leaderboard.is_low_volume else "")
                    ),
                    inline=True,
                )
                meta_embed.add_field(
                    name="Handling",
                    value=(
                        f"`{format_score_with_denom(self.state.handling_score)}` "
                        f"({self.state.entry.critical_fails} crit / {self.state.entry.minor_fails} minor)"
                    ),
                    inline=True,
                )
                sent = await channel.send(
                    content=_truncate_content(rendered, _MAX_CONTENT_LEN),
                    embed=meta_embed,
                )
                log_msg_id = int(getattr(sent, "id", 0) or 0) or None
                log_jump_url = getattr(sent, "jump_url", None)
            except Exception as exc:
                logger.exception("Failed to post feedback to #feedback-logs: %s", exc)
                log_warning = f"\n⚠️ Saved to DB, but failed to post to `#feedback-logs`: `{exc}`"
        else:
            log_warning = "\n⚠️ Saved to DB, but `FEEDBACK_LOG_CHANNEL_ID` is not set or unreachable."

        self.store.record_feedback_history(
            staff_id=self.state.staff_id,
            staff_display=self.state.display_name,
            week_key=self.state.window.week_key,
            period_label=self.state.window.period_label,
            week_messages=self.state.messages_count,
            ticket_count=self.state.entry.ticket_count,
            critical_fails=self.state.entry.critical_fails,
            minor_fails=self.state.entry.minor_fails,
            rendered_text=rendered,
            created_by=interaction.user.id,
            log_message_id=log_msg_id,
        )
        self.state.logged = True
        self.state.log_jump_url = log_jump_url
        self.confirm_btn.disabled = True
        self.confirm_btn.label = "Logged"

        content = _format_copy_block(rendered)
        if log_warning and len(content) + len(log_warning) <= _MAX_CONTENT_LEN:
            content += log_warning

        await interaction.edit_original_response(
            content=content,
            embed=self.state.build_embed(),
            view=self,
        )


def register_feedback_commands(
    tree: app_commands.CommandTree,
    *,
    store: AuditStore,
    config: BotConfig,
    llm: GeminiAuditor | None,
    is_allowed: Callable[[int], bool],
    get_feedback_log_channel: Callable[[], Awaitable[discord.abc.Messageable | None]],
) -> None:
    """Register `Capture Messages`, `/staff`, `/feedback-template`, `/feedback`, and `/feedback-config`."""

    # --- 1. Right-click Context Menu: Capture Messages (Giveaway Boat embed) ---

    @tree.context_menu(name="Capture Messages")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def capture_messages_context(
        interaction: discord.Interaction,
        message: discord.Message,
    ) -> None:
        if not is_allowed(interaction.user.id):
            await interaction.response.send_message(_UNAUTHORIZED_MSG, ephemeral=True)
            return

        snap = parse_giveaway_boat_embed(message)
        if snap is None:
            await interaction.response.send_message(
                "No Giveaway Boat `/messages` embed found on that message.\n"
                "Expected title like `<name>'s Messages` with a `This Week:` count.",
                ephemeral=True,
            )
            return

        window = compute_cairo_week_window(tz_name=config.feedback_timezone)
        matched = store.find_staff_member(snap.staff_display)
        store.record_message_snapshot(
            week_key=window.week_key,
            staff_id=int(matched["id"]) if matched else None,
            staff_key=snap.staff_key,
            staff_display=snap.staff_display,
            today_count=snap.today_count,
            week_count=snap.week_count,
            month_count=snap.month_count,
            total_count=snap.total_count,
            source_message_id=int(getattr(message, "id", 0) or 0) or None,
            captured_by=interaction.user.id,
        )
        roster_note = (
            f"Linked to roster member **{matched['display_name']}**"
            if matched
            else "Not matched to `/staff` roster yet (add alias with `/staff edit`)"
        )
        lines = [
            f"✅ Captured Giveaway Boat messages for **{snap.staff_display}** (`{window.period_label}`)",
            f"• **This Week:** **{snap.week_count:,}**",
        ]
        if snap.today_count is not None:
            lines.append(f"• Today: {snap.today_count:,}")
        if snap.month_count is not None:
            lines.append(f"• This Month: {snap.month_count:,}")
        if snap.total_count is not None:
            lines.append(f"• Total: {snap.total_count:,}")
        lines.append(f"• {roster_note}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    # --- 2. /staff Roster Panel (single parameterless command with sleek buttons) ---

    def _build_roster_embed(*, status_note: str | None = None) -> discord.Embed:
        roster = store.list_staff_members(active_only=False)
        window = compute_cairo_week_window(tz_name=config.feedback_timezone)
        active_cnt = sum(1 for r in roster if r.get("active", True))
        lines: list[str] = []
        for r in roster:
            badge = "🟢" if r.get("active") else "⚪"
            uid_txt = f"<@{r['discord_user_id']}>" if r.get("discord_user_id") else "no @user"
            alias_txt = ", ".join(r.get("aliases") or []) or "—"
            snap = store.get_latest_message_snapshot(
                window.week_key,
                staff_id=int(r["id"]),
                staff_keys=roster_entry_keys(r),
            )
            msg_txt = f"**{int(snap['week_count']):,}** msgs" if snap else "no capture"
            lines.append(f"{badge} **{r['display_name']}** · {uid_txt} · `{alias_txt}` · {msg_txt}")

        desc = _truncate_content("\n".join(lines), 3800) if lines else "No staff yet. Click **Add Staff** to get started."
        if status_note:
            desc = f"{status_note}\n\n{desc}"
        embed = discord.Embed(
            title=f"👥 Staff Roster · {window.period_label}",
            description=desc,
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"{active_cnt} active · {len(roster)} total")
        return embed

    class _AddStaffModal(discord.ui.Modal, title="Add Staff Member"):
        display_name_input = discord.ui.TextInput(
            label="Display Name (shown in feedback title)",
            max_length=60,
            required=True,
        )
        aliases_input = discord.ui.TextInput(
            label="Aliases (comma-separated usernames)",
            max_length=200,
            required=False,
        )
        role_title_input = discord.ui.TextInput(
            label="Role Title",
            max_length=40,
            required=False,
            default="Stocker",
        )

        def __init__(self, panel_view: "StaffRosterView", selected_user: discord.User | discord.Member) -> None:
            super().__init__()
            self._panel_view = panel_view
            self._selected_user = selected_user
            self.display_name_input.default = (getattr(selected_user, "display_name", None) or selected_user.name)[:60]
            self.aliases_input.default = selected_user.name[:200]

        async def on_submit(self, interaction: discord.Interaction) -> None:
            alias_list = parse_aliases_csv(str(self.aliases_input.value))
            if self._selected_user.name and self._selected_user.name.lower() not in {a.lower() for a in alias_list}:
                alias_list.append(self._selected_user.name)
            member = store.upsert_staff_member(
                display_name=str(self.display_name_input.value),
                discord_user_id=int(self._selected_user.id),
                aliases=alias_list,
                role_title=str(self.role_title_input.value).strip() or "Stocker",
                active=True,
            )
            self._panel_view.show_main()
            await interaction.response.edit_message(
                embed=_build_roster_embed(status_note=f"✅ Added **{member['display_name']}** (<@{self._selected_user.id}>)."),
                view=self._panel_view,
            )

    class _EditStaffModal(discord.ui.Modal, title="Edit Staff Member"):
        display_name_input = discord.ui.TextInput(
            label="Display Name",
            max_length=60,
            required=True,
        )
        aliases_input = discord.ui.TextInput(
            label="Aliases (comma-separated usernames)",
            max_length=200,
            required=False,
        )
        role_title_input = discord.ui.TextInput(
            label="Role Title",
            max_length=40,
            required=False,
        )
        active_input = discord.ui.TextInput(
            label="Active? (yes / no)",
            max_length=10,
            required=True,
        )

        def __init__(self, panel_view: "StaffRosterView", member: dict[str, Any]) -> None:
            super().__init__()
            self._panel_view = panel_view
            self._member_id = int(member["id"])
            self.display_name_input.default = str(member.get("display_name") or "")[:60]
            self.aliases_input.default = ", ".join(member.get("aliases") or [])[:200]
            self.role_title_input.default = str(member.get("role_title") or "Stocker")[:40]
            self.active_input.default = "yes" if member.get("active", True) else "no"

        async def on_submit(self, interaction: discord.Interaction) -> None:
            active_raw = str(self.active_input.value).strip().lower()
            is_active = active_raw not in {"no", "false", "0", "n", "loa", "inactive"}
            updated = store.update_staff_member(
                self._member_id,
                display_name=str(self.display_name_input.value),
                aliases=parse_aliases_csv(str(self.aliases_input.value)),
                role_title=str(self.role_title_input.value).strip() or "Stocker",
                active=is_active,
            )
            self._panel_view.show_main()
            note = (
                f"✅ Updated **{updated['display_name']}** (`{'Active' if updated.get('active') else 'Inactive/LOA'}`)."
                if updated
                else "⚠️ Member not found."
            )
            await interaction.response.edit_message(
                embed=_build_roster_embed(status_note=note),
                view=self._panel_view,
            )

    class StaffRosterView(discord.ui.View):
        """Sleek button-driven staff roster manager."""

        def __init__(self, *, owner_id: int) -> None:
            super().__init__(timeout=900)
            self.owner_id = owner_id
            self.show_main()

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id != self.owner_id:
                await interaction.response.send_message(
                    "Only the reviewer who opened `/staff` can use these buttons.", ephemeral=True
                )
                return False
            return True

        def show_main(self) -> None:
            self.clear_items()
            has_roster = bool(store.list_staff_members(active_only=False))

            add_btn = discord.ui.Button(label="Add Staff", style=discord.ButtonStyle.success, row=0)
            add_btn.callback = self._on_add_click

            edit_btn = discord.ui.Button(label="Edit", style=discord.ButtonStyle.primary, disabled=not has_roster, row=0)
            edit_btn.callback = self._on_edit_click

            remove_btn = discord.ui.Button(label="Remove", style=discord.ButtonStyle.danger, disabled=not has_roster, row=0)
            remove_btn.callback = self._on_remove_click

            self.add_item(add_btn)
            self.add_item(edit_btn)
            self.add_item(remove_btn)

        def _add_back_button(self) -> None:
            back_btn = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, row=1)
            back_btn.callback = self._on_back
            self.add_item(back_btn)

        async def _on_back(self, interaction: discord.Interaction) -> None:
            self.show_main()
            await interaction.response.edit_message(embed=_build_roster_embed(), view=self)

        async def _on_add_click(self, interaction: discord.Interaction) -> None:
            self.clear_items()
            user_select = discord.ui.UserSelect(
                placeholder="Select the Discord user to add...",
                min_values=1,
                max_values=1,
                row=0,
            )

            async def _on_user_picked(pick_ix: discord.Interaction) -> None:
                selected = user_select.values[0]
                await pick_ix.response.send_modal(_AddStaffModal(self, selected))

            user_select.callback = _on_user_picked
            self.add_item(user_select)
            self._add_back_button()
            await interaction.response.edit_message(
                embed=_build_roster_embed(status_note="Select a Discord user to add to the roster:"),
                view=self,
            )

        async def _on_edit_click(self, interaction: discord.Interaction) -> None:
            roster = store.list_staff_members(active_only=False)[:25]
            if not roster:
                self.show_main()
                await interaction.response.edit_message(embed=_build_roster_embed(), view=self)
                return
            self.clear_items()
            options = [
                discord.SelectOption(
                    label=str(r["display_name"])[:100],
                    description=(", ".join(r.get("aliases") or []) or str(r.get("role_title") or "Stocker"))[:100],
                    value=str(r["id"]),
                    emoji="🟢" if r.get("active", True) else "⚪",
                )
                for r in roster
            ]
            member_select = discord.ui.Select(placeholder="Choose a staff member to edit...", options=options, row=0)

            async def _on_member_picked(pick_ix: discord.Interaction) -> None:
                member = store.get_staff_member(int(member_select.values[0]))
                if member is None:
                    self.show_main()
                    await pick_ix.response.edit_message(embed=_build_roster_embed(status_note="⚠️ Member not found."), view=self)
                    return
                await pick_ix.response.send_modal(_EditStaffModal(self, member))

            member_select.callback = _on_member_picked
            self.add_item(member_select)
            self._add_back_button()
            await interaction.response.edit_message(
                embed=_build_roster_embed(status_note="Choose a staff member to edit:"),
                view=self,
            )

        async def _on_remove_click(self, interaction: discord.Interaction) -> None:
            roster = store.list_staff_members(active_only=False)[:25]
            if not roster:
                self.show_main()
                await interaction.response.edit_message(embed=_build_roster_embed(), view=self)
                return
            self.clear_items()
            options = [
                discord.SelectOption(
                    label=str(r["display_name"])[:100],
                    description=(", ".join(r.get("aliases") or []) or "Remove from roster")[:100],
                    value=str(r["id"]),
                    emoji="🗑️",
                )
                for r in roster
            ]
            member_select = discord.ui.Select(placeholder="Choose a staff member to remove...", options=options, row=0)

            async def _on_member_picked(pick_ix: discord.Interaction) -> None:
                member = store.get_staff_member(int(member_select.values[0]))
                if member is not None:
                    store.remove_staff_member(int(member["id"]))
                    note = f"🗑️ Removed **{member['display_name']}**."
                else:
                    note = "⚠️ Member not found."
                self.show_main()
                await pick_ix.response.edit_message(embed=_build_roster_embed(status_note=note), view=self)

            member_select.callback = _on_member_picked
            self.add_item(member_select)
            self._add_back_button()
            await interaction.response.edit_message(
                embed=_build_roster_embed(status_note="Choose a staff member to remove:"),
                view=self,
            )

    async def _staff_autocomplete(
        _interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for r in store.list_staff_members(active_only=False):
            name = str(r["display_name"])
            status = "" if r.get("active", True) else " (inactive)"
            aliases = ", ".join(r.get("aliases") or [])
            label = f"{name}{status}" + (f" [{aliases}]" if aliases else "")
            if needle and needle not in label.lower():
                continue
            choices.append(app_commands.Choice(name=label[:100], value=name[:100]))
            if len(choices) >= 25:
                break
        return choices

    @tree.command(
        name="staff",
        description="View and manage the staff roster.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def slash_staff(interaction: discord.Interaction) -> None:
        if not is_allowed(interaction.user.id):
            await interaction.response.send_message(_UNAUTHORIZED_MSG, ephemeral=True)
            return
        await interaction.response.send_message(
            embed=_build_roster_embed(),
            view=StaffRosterView(owner_id=interaction.user.id),
            ephemeral=True,
        )

    # --- 3. /feedback-template ---

    @tree.command(
        name="feedback-template",
        description="Paste an old feedback message to save or update your personal template.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def slash_feedback_template(interaction: discord.Interaction) -> None:
        if not is_allowed(interaction.user.id):
            await interaction.response.send_message(_UNAUTHORIZED_MSG, ephemeral=True)
            return
        tpl, is_custom = _get_effective_template(store, interaction.user.id)
        window = compute_cairo_week_window(tz_name=config.feedback_timezone)
        embed = _build_template_embed(
            template_text=tpl,
            is_custom=is_custom,
            period_label=window.period_label,
            next_unix=window.next_feedback_unix,
        )
        view = TemplateManagerView(
            owner_id=interaction.user.id,
            store=store,
            llm=llm,
            window=window,
            current_template=tpl,
            is_custom=is_custom,
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # --- 4. /feedback ---

    @tree.command(
        name="feedback",
        description="Generate weekly Sat→Sat feedback with leaderboard ranking and mistake links.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        staff="Staff member (display name, alias, or Discord ID)",
        messages_score="Weekly Messages score (/10, manual for now — e.g. 10 or 8.5)",
        participation_score="Participation & Teamwork score (/10, default 10)",
        weekly_giveaway="Completed weekly giveaway?",
        weekly_giveaway_link="Optional Discord link to weekly giveaway (renders ✅ [here](url))",
        messages_override="Optional override for Weekly Messages count",
        week_offset="0 = current/latest Sat week, -1 = previous week",
        extra_comment="Optional note added alongside mistake links",
    )
    @app_commands.autocomplete(staff=_staff_autocomplete)
    async def slash_feedback(
        interaction: discord.Interaction,
        staff: str,
        messages_score: str | None = None,
        participation_score: str | None = "10",
        weekly_giveaway: bool = True,
        weekly_giveaway_link: str | None = None,
        messages_override: app_commands.Range[int, 0, 1000000] | None = None,
        week_offset: app_commands.Range[int, -12, 1] = 0,
        extra_comment: str | None = None,
    ) -> None:
        if not is_allowed(interaction.user.id):
            await interaction.response.send_message(_UNAUTHORIZED_MSG, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        window = compute_cairo_week_window(week_offset=int(week_offset), tz_name=config.feedback_timezone)
        roster = store.list_staff_members(active_only=False)
        matched = store.find_staff_member(staff)
        audits = store.get_audits_in_utc_window(window.start_utc_iso, window.end_utc_iso)
        fb_cfg = _load_feedback_config(store)

        leaderboard = build_weekly_leaderboard(
            audits=audits,
            roster=roster,
            config=fb_cfg,
            project_root=config.project_root,
        )

        entry = leaderboard.find_entry(
            staff_id=int(matched["id"]) if matched else None,
            staff_key=str(matched["display_name"]) if matched else staff,
            aliases=roster_entry_keys(matched) if matched else [staff],
        )
        if entry is None:
            display_name = str(matched["display_name"]) if matched else staff.strip()
            low_zero = parse_score_value(fb_cfg["low_volume_zero_score"]) or 7.0
            norm_zero = parse_score_value(fb_cfg["normal_zero_score"]) or 0.0
            entry = StaffWeeklyStats(
                staff_id=int(matched["id"]) if matched else None,
                key=display_name.lower(),
                display_name=display_name,
                discord_user_id=int(matched["discord_user_id"]) if matched and matched.get("discord_user_id") else None,
                tickets_score="N/A" if leaderboard.max_tickets == 0 else (low_zero if leaderboard.is_low_volume else norm_zero),
                handling_score="N/A",
            )

        lookup_keys = roster_entry_keys(matched) if matched else [staff, entry.display_name]
        snap = store.get_latest_message_snapshot(
            window.week_key,
            staff_id=entry.staff_id,
            staff_keys=lookup_keys,
        )
        if messages_override is not None:
            msg_count: int | None = int(messages_override)
            msg_captured_at: str | None = None
        elif snap is not None:
            msg_count = int(snap["week_count"])
            msg_captured_at = str(snap.get("captured_at") or "")
        else:
            msg_count = None
            msg_captured_at = None

        comment_parts: list[str] = []
        if entry.mistake_bullets:
            comment_parts.extend(entry.mistake_bullets)
        if extra_comment and extra_comment.strip():
            comment_parts.append(extra_comment.strip())
        initial_comments = "\n".join(comment_parts) if comment_parts else "Good job!"

        template_text, _is_custom = _get_effective_template(store, interaction.user.id)

        state = FeedbackDraftState(
            staff_id=entry.staff_id,
            display_name=entry.display_name,
            discord_user_id=entry.discord_user_id,
            window=window,
            leaderboard=leaderboard,
            entry=entry,
            template_text=template_text,
            weekly_giveaway=bool(weekly_giveaway),
            weekly_giveaway_link=(weekly_giveaway_link or "").strip() or None,
            messages_count=msg_count,
            messages_captured_at=msg_captured_at,
            messages_score=parse_score_value(messages_score),
            tickets_score=entry.tickets_score,
            handling_score=entry.handling_score,
            participation_score=parse_score_value(participation_score) if participation_score is not None else 10.0,
            comments=initial_comments,
            extra_note=(extra_comment or "").strip() or None,
        )

        view = FeedbackPreviewView(
            owner_id=interaction.user.id,
            state=state,
            store=store,
            llm=llm,
            get_feedback_log_channel=get_feedback_log_channel,
        )
        rendered = state.render()
        await interaction.followup.send(
            content=_format_copy_block(rendered),
            embed=state.build_embed(),
            view=view,
            ephemeral=True,
        )

    # --- 5. /feedback-config ---

    @tree.command(
        name="feedback-config",
        description="View or update configurable weekly feedback scoring parameters.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        ticket_floor="Minimum score baseline for >0 tickets below top (default 5.0)",
        low_volume_zero_score="Score for 0 tickets in a slow week (number or N/A, default 7)",
        normal_zero_score="Score for 0 tickets in a normal week (number or N/A, default 0)",
        critical_penalty="Handling penalty per critical fail (default 2.0)",
        minor_penalty="Handling penalty per minor fail (default 1.0)",
    )
    async def slash_feedback_config(
        interaction: discord.Interaction,
        ticket_floor: app_commands.Range[float, 0.0, 10.0] | None = None,
        low_volume_zero_score: str | None = None,
        normal_zero_score: str | None = None,
        critical_penalty: app_commands.Range[float, 0.0, 10.0] | None = None,
        minor_penalty: app_commands.Range[float, 0.0, 10.0] | None = None,
    ) -> None:
        if not is_allowed(interaction.user.id):
            await interaction.response.send_message(_UNAUTHORIZED_MSG, ephemeral=True)
            return

        cfg = _load_feedback_config(store)
        changed = False
        if ticket_floor is not None:
            cfg["ticket_floor"] = float(ticket_floor)
            changed = True
        if low_volume_zero_score is not None:
            parsed = parse_score_value(low_volume_zero_score)
            if parsed is None:
                await interaction.response.send_message("Invalid `low_volume_zero_score`. Use `0–10` or `N/A`.", ephemeral=True)
                return
            cfg["low_volume_zero_score"] = format_score(parsed)
            changed = True
        if normal_zero_score is not None:
            parsed = parse_score_value(normal_zero_score)
            if parsed is None:
                await interaction.response.send_message("Invalid `normal_zero_score`. Use `0–10` or `N/A`.", ephemeral=True)
                return
            cfg["normal_zero_score"] = format_score(parsed)
            changed = True
        if critical_penalty is not None:
            cfg["critical_penalty"] = float(critical_penalty)
            changed = True
        if minor_penalty is not None:
            cfg["minor_penalty"] = float(minor_penalty)
            changed = True

        if changed:
            store.set_meta_json(FEEDBACK_CONFIG_META_KEY, cfg)

        embed = discord.Embed(
            title="⚙️ Feedback Scoring Config" + (" (Updated)" if changed else ""),
            color=discord.Color.green() if changed else discord.Color.blurple(),
        )
        embed.add_field(name="Ticket Floor (>0 tickets)", value=f"`{format_score(cfg['ticket_floor'])}`", inline=True)
        embed.add_field(name="0 Tickets (Low-Volume Week)", value=f"`{cfg['low_volume_zero_score']}`", inline=True)
        embed.add_field(name="0 Tickets (Normal Week)", value=f"`{cfg['normal_zero_score']}`", inline=True)
        embed.add_field(name="Critical Fail Penalty", value=f"`-{format_score(cfg['critical_penalty'])}`", inline=True)
        embed.add_field(name="Minor Fail Penalty", value=f"`-{format_score(cfg['minor_penalty'])}`", inline=True)
        embed.add_field(name="Log Channel", value=f"<#{config.feedback_log_channel_id}>", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

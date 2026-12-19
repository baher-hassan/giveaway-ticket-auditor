"""Zero-token deterministic HTML transcript parser & Pillow image optimizer."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup, Tag
from PIL import Image

from bot.ticket_fetcher import DownloadedAttachment, FetchedTranscript
from scripts import audit_tools

logger = logging.getLogger(__name__)

_DISCORD_MSG_LINK_RE = re.compile(
    r"https?://(?:canary\.|ptb\.)?discord(?:app)?\.com/channels/(\d+)/(\d+)/(\d+)",
    re.IGNORECASE,
)
_ROLES_LINE_RE = re.compile(r"(?:^|\n)\s*roles\s*:\s*(.+)", re.IGNORECASE)
_SKIP_IMG_SUBSTRINGS = (
    "/avatars/",
    "/emojis/",
    "/icons/",
    "/role-icons/",
    "/embed/avatars/",
    "twemoji.maxcdn.com",
)
_REPLY_ID_RE = re.compile(r"reply\s+to\s+message\s*\((\d+)\)", re.IGNORECASE)


@dataclass
class ExtractedDiscordLink:
    """A Discord channel/message link extracted deterministically from a message."""

    message_ref: str
    author: str
    timestamp: str | None
    url: str
    guild_id: str
    channel_id: str
    message_id: str
    category: str  # DROP, GIVEAWAY, VIP_GIVEAWAY, STAFF_GIVEAWAY, GW_PROOFS, VIP_GW_PROOFS, STAFF_GW_PROOFS, UNKNOWN


@dataclass
class ProcessedImage:
    """Attachment image preprocessed for low-token Gemini vision or flagged expired."""

    message_ref: str
    author: str
    url: str
    filename: str
    status: str  # "VERIFIED" | "EXPIRED_IMAGE" | "UNREADABLE"
    mime_type: str = "image/jpeg"
    image_bytes: bytes | None = None
    notes: str = ""


@dataclass
class TranscriptMessage:
    """Structured representation of one transcript message (M1..Mn)."""

    ref: str
    author: str
    is_bot: bool
    timestamp: str | None
    is_edited: bool
    reply_to: str | None
    text: str
    embeds: list[str] = field(default_factory=list)
    attachment_refs: list[str] = field(default_factory=list)


@dataclass
class ParsedTranscript:
    """All deterministic signals + compact prompt text + optimized proof images."""

    url: str
    channel_id: str
    bucket_id: str | None
    slug: str | None
    messages: list[TranscriptMessage]
    opened_at: str | None
    closed_at: str | None
    gform2_roles: list[str] | None
    gform2_message_ref: str | None
    discord_links: list[ExtractedDiscordLink]
    launch_links: list[ExtractedDiscordLink]
    proofs_links: list[ExtractedDiscordLink]
    processed_images: list[ProcessedImage]
    compact_text: str

    def has_non_bot_message_after(self, message_ref: str, *, exclude_authors: set[str] | None = None) -> bool:
        """Check whether a non-bot user (e.g. donor/host) replied after a given message ref."""
        excl = {a.lower() for a in (exclude_authors or set())}
        found = False
        for msg in self.messages:
            if msg.ref == message_ref:
                found = True
                continue
            if not found:
                continue
            if msg.is_bot:
                continue
            if msg.author.lower() in excl:
                continue
            if msg.text.strip() or msg.attachment_refs:
                return True
        return False


def _clean_text(raw: str) -> str:
    lines = [line.rstrip() for line in raw.replace("\r\n", "\n").splitlines()]
    collapsed: list[str] = []
    blank_run = 0
    for line in lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1:
                collapsed.append("")
        else:
            blank_run = 0
            collapsed.append(line.strip())
    return "\n".join(collapsed).strip()


def _classify_discord_link(guild_id: str, channel_id: str) -> str:
    if guild_id != audit_tools.GUILD_ID:
        return "UNKNOWN"
    if channel_id in audit_tools.CHANNEL_ID_TO_CATEGORY:
        return audit_tools.CHANNEL_ID_TO_CATEGORY[channel_id]
    if channel_id == audit_tools.GW_PROOFS_CHANNEL_ID:
        return "GW_PROOFS"
    if channel_id == audit_tools.VIP_GW_PROOFS_CHANNEL_ID:
        return "VIP_GW_PROOFS"
    if channel_id == audit_tools.STAFF_GW_PROOFS_CHANNEL_ID:
        return "STAFF_GW_PROOFS"
    return "UNKNOWN"


def _optimize_image_bytes(raw_bytes: bytes, *, max_edge: int = 1280, quality: int = 85) -> tuple[bytes, str]:
    """Downscale oversized screenshots cleanly to save vision tokens while keeping badges sharp."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            longest = max(w, h)
            if longest > max_edge:
                scale = max_edge / float(longest)
                new_size = (max(1, int(w * scale)), max(1, int(h * scale)))
                img = img.resize(new_size, Image.Resampling.LANCZOS)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception as exc:
        logger.warning("Pillow optimization failed, sending original image bytes: %s", exc)
        return raw_bytes, "image/png"


def _parse_roles_from_text(text: str) -> list[str] | None:
    match = _ROLES_LINE_RE.search(text)
    if not match:
        return None
    raw_line = match.group(1).strip()
    if not raw_line:
        return None
    # Split on commas, pipes, or @mentions
    if "," in raw_line:
        parts = [p.strip() for p in raw_line.split(",")]
    elif "|" in raw_line:
        parts = [p.strip() for p in raw_line.split("|")]
    elif "@" in raw_line:
        parts = [f"@{p.strip()}" for p in raw_line.split("@") if p.strip()]
    else:
        parts = [raw_line]
    cleaned = [p.strip(" •·`") for p in parts if p.strip(" •·`")]
    return cleaned or None


def _extract_img_srcs_from_tag(tag: Tag) -> list[str]:
    srcs: list[str] = []
    seen: set[str] = set()
    for img in tag.find_all("img"):
        src = (img.get("src") or "").strip()
        if not src or src in seen:
            continue
        lower = src.lower()
        if any(skip in lower for skip in _SKIP_IMG_SUBSTRINGS):
            continue
        cls = " ".join(img.get("class") or []).lower()
        if "avatar" in cls or "emoji" in cls or "icon" in cls:
            continue
        seen.add(src)
        srcs.append(src)
    # Also capture direct attachment links (<a href="https://cdn.discordapp.com/attachments/...">)
    for a in tag.find_all("a", href=True):
        href = str(a["href"]).strip()
        if href in seen:
            continue
        lower = href.lower()
        if ("cdn.discordapp.com/attachments/" in lower or "media.discordapp.net/attachments/" in lower) and (
            any(lower.split("?")[0].endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"))
        ):
            seen.add(href)
            srcs.append(href)
    return srcs


def _parse_chatlog_groups(soup: BeautifulSoup) -> list[dict[str, Any]]:
    """Parse DiscordChatExporter / Ticket Tool v1 `.chatlog__message-group` DOM."""
    raw_messages: list[dict[str, Any]] = []
    groups = soup.select(".chatlog__message-group")
    if not groups:
        return []

    id_to_ref: dict[str, str] = {}
    msg_counter = 0

    for group in groups:
        author_el = group.select_one(".chatlog__author-name, .chatlog__author")
        author = author_el.get_text(" ", strip=True) if author_el else "Unknown"
        bot_tag = group.select_one(".chatlog__bot-tag, .chatlog__bot-label")
        is_bot = bot_tag is not None
        group_ts_el = group.select_one(".chatlog__timestamp")
        group_ts = (
            (group_ts_el.get("title") or group_ts_el.get_text(" ", strip=True))
            if group_ts_el
            else None
        )

        # Ticket Tool v1 renders reply headers as a preceding sibling `.chatlog__timestamp`
        group_reply_to: str | None = None
        prev_el = group.find_previous_sibling()
        if prev_el is not None and "chatlog__timestamp" in (prev_el.get("class") or []):
            prev_txt = prev_el.get_text(" ", strip=True)
            rm = _REPLY_ID_RE.search(prev_txt)
            if rm:
                target_id = rm.group(1)
                group_reply_to = id_to_ref.get(target_id, f"message {target_id}")

        msg_nodes = group.select(".chatlog__message")
        if not msg_nodes:
            msg_nodes = [group]

        for node_idx, node in enumerate(msg_nodes):
            msg_counter += 1
            msg_id = str(node.get("data-message-id") or "").strip()
            if msg_id:
                id_to_ref[msg_id] = f"M{msg_counter}"

            ts_el = node.select_one(".chatlog__timestamp, .chatlog__short-timestamp")
            ts = (
                (ts_el.get("title") or ts_el.get_text(" ", strip=True))
                if ts_el
                else group_ts
            )
            edited = node.select_one(".chatlog__edited-timestamp") is not None

            reply_to = group_reply_to if node_idx == 0 else None
            reply_el = node.select_one(".chatlog__reply")
            if reply_el:
                reply_author = reply_el.select_one(".chatlog__reply-author")
                reply_content = reply_el.select_one(".chatlog__reply-content")
                ra = reply_author.get_text(" ", strip=True) if reply_author else ""
                rc = reply_content.get_text(" ", strip=True)[:80] if reply_content else ""
                reply_to = f"{ra}: {rc}".strip(": ") or reply_to

            content_parts: list[str] = []
            for content_el in node.select(".chatlog__content .markdown, .chatlog__content"):
                # Avoid duplicating nested .markdown inside .chatlog__content
                if "chatlog__content" in (content_el.get("class") or []) and content_el.select_one(".markdown"):
                    continue
                txt = _clean_text(content_el.get_text("\n", strip=False))
                if txt:
                    content_parts.append(txt)

            embed_texts: list[str] = []
            for embed in node.select(".chatlog__embed"):
                e_txt = _clean_text(embed.get_text("\n", strip=False))
                if e_txt:
                    embed_texts.append(e_txt)

            img_srcs = _extract_img_srcs_from_tag(node)

            raw_messages.append(
                {
                    "author": author,
                    "is_bot": is_bot,
                    "timestamp": ts.strip() if isinstance(ts, str) and ts.strip() else None,
                    "is_edited": edited,
                    "reply_to": reply_to,
                    "text": "\n".join(content_parts).strip(),
                    "embeds": embed_texts,
                    "img_srcs": img_srcs,
                }
            )
    return raw_messages


def _parse_discord_web_components(soup: BeautifulSoup) -> list[dict[str, Any]]:
    """Fallback parser for `discord-message` web components (newer Ticket Tool / Discord HTML exports)."""
    nodes = soup.find_all("discord-message")
    if not nodes:
        return []
    raw_messages: list[dict[str, Any]] = []
    for node in nodes:
        author = str(node.get("author") or node.get("profile") or "Unknown").strip()
        is_bot = node.has_attr("bot") or str(node.get("bot") or "").lower() == "true"
        ts = str(node.get("timestamp") or "").strip() or None
        edited = node.has_attr("edited") or "(edited)" in node.get_text(" ", strip=True).lower()

        reply_to = None
        reply_el = node.find("discord-reply")
        if reply_el:
            ra = str(reply_el.get("author") or "").strip()
            rc = reply_el.get_text(" ", strip=True)[:80]
            reply_to = f"{ra}: {rc}".strip(": ") or None

        embed_texts: list[str] = []
        for emb in node.find_all("discord-embed"):
            e_txt = _clean_text(emb.get_text("\n", strip=False))
            if e_txt:
                embed_texts.append(e_txt)
            emb.decompose()

        if reply_el:
            reply_el.decompose()

        img_srcs = _extract_img_srcs_from_tag(node)
        text = _clean_text(node.get_text("\n", strip=False))
        raw_messages.append(
            {
                "author": author,
                "is_bot": is_bot,
                "timestamp": ts,
                "is_edited": edited,
                "reply_to": reply_to,
                "text": text,
                "embeds": embed_texts,
                "img_srcs": img_srcs,
            }
        )
    return raw_messages


def parse_transcript(fetched: FetchedTranscript) -> ParsedTranscript:
    """Deterministically parse HTML transcript into structured messages, signals, and optimized images."""
    soup = BeautifulSoup(fetched.html, "lxml")

    raw_msgs = _parse_chatlog_groups(soup)
    if not raw_msgs:
        raw_msgs = _parse_discord_web_components(soup)

    messages: list[TranscriptMessage] = []
    discord_links: list[ExtractedDiscordLink] = []
    processed_images: list[ProcessedImage] = []
    gform2_roles: list[str] | None = None
    gform2_ref: str | None = None
    opened_at: str | None = None
    closed_at: str | None = None

    for idx, raw in enumerate(raw_msgs, start=1):
        ref = f"M{idx}"
        author = str(raw["author"] or "Unknown")
        ts = raw.get("timestamp")
        text = str(raw.get("text") or "")
        embeds: list[str] = list(raw.get("embeds") or [])
        combined_text = "\n".join([text, *embeds]).strip()

        if opened_at is None and ts:
            opened_at = ts
        if ts:
            closed_at = ts

        # Detect Ticket Closed embed timestamp if present
        lower_combined = combined_text.lower()
        if ("ticket closed" in lower_combined or "transcript saved" in lower_combined) and ts:
            closed_at = ts

        # Extract ?gform2 Roles: line
        if gform2_roles is None and "roles:" in lower_combined:
            parsed_roles = _parse_roles_from_text(combined_text)
            if parsed_roles:
                gform2_roles = parsed_roles
                gform2_ref = ref

        # Extract Discord channel/message links
        for match in _DISCORD_MSG_LINK_RE.finditer(combined_text):
            g_id, c_id, m_id = match.group(1), match.group(2), match.group(3)
            cat = _classify_discord_link(g_id, c_id)
            discord_links.append(
                ExtractedDiscordLink(
                    message_ref=ref,
                    author=author,
                    timestamp=ts,
                    url=match.group(0),
                    guild_id=g_id,
                    channel_id=c_id,
                    message_id=m_id,
                    category=cat,
                )
            )

        # Process attachments belonging to this message
        att_refs: list[str] = []
        for att_idx, img_src in enumerate(raw.get("img_srcs") or [], start=1):
            att_ref = f"{ref} (Attachment {att_idx})"
            att_refs.append(att_ref)
            dl: DownloadedAttachment | None = fetched.attachments.get(img_src)
            if dl is None:
                processed_images.append(
                    ProcessedImage(
                        message_ref=att_ref,
                        author=author,
                        url=img_src,
                        filename=img_src.split("/")[-1].split("?")[0] or "image.png",
                        status="UNREADABLE",
                        notes="Image was present in HTML but not downloaded.",
                    )
                )
            elif dl.status == "VERIFIED" and dl.data:
                opt_bytes, opt_mime = _optimize_image_bytes(dl.data)
                processed_images.append(
                    ProcessedImage(
                        message_ref=att_ref,
                        author=author,
                        url=img_src,
                        filename=dl.filename,
                        status="VERIFIED",
                        mime_type=opt_mime,
                        image_bytes=opt_bytes,
                        notes=f"Downloaded and optimized ({len(opt_bytes)} bytes).",
                    )
                )
            else:
                processed_images.append(
                    ProcessedImage(
                        message_ref=att_ref,
                        author=author,
                        url=img_src,
                        filename=dl.filename,
                        status=dl.status,
                        notes=dl.error or "Image expired or unreadable.",
                    )
                )

        messages.append(
            TranscriptMessage(
                ref=ref,
                author=author,
                is_bot=bool(raw.get("is_bot")),
                timestamp=ts,
                is_edited=bool(raw.get("is_edited")),
                reply_to=raw.get("reply_to"),
                text=text,
                embeds=embeds,
                attachment_refs=att_refs,
            )
        )

    launch_links = [
        lnk
        for lnk in discord_links
        if lnk.category in {"DROP", "GIVEAWAY", "VIP_GIVEAWAY", "STAFF_GIVEAWAY"}
    ]
    proofs_links = [
        lnk
        for lnk in discord_links
        if lnk.category in {"GW_PROOFS", "VIP_GW_PROOFS", "STAFF_GW_PROOFS"}
    ]

    compact_lines = _render_compact_transcript(
        messages=messages,
        processed_images=processed_images,
        gform2_roles=gform2_roles,
        gform2_ref=gform2_ref,
        launch_links=launch_links,
        proofs_links=proofs_links,
        opened_at=opened_at,
        closed_at=closed_at,
    )

    return ParsedTranscript(
        url=fetched.url,
        channel_id=fetched.channel_id,
        bucket_id=fetched.bucket_id,
        slug=fetched.slug,
        messages=messages,
        opened_at=opened_at,
        closed_at=closed_at,
        gform2_roles=gform2_roles,
        gform2_message_ref=gform2_ref,
        discord_links=discord_links,
        launch_links=launch_links,
        proofs_links=proofs_links,
        processed_images=processed_images,
        compact_text="\n".join(compact_lines),
    )


def _render_compact_transcript(
    *,
    messages: list[TranscriptMessage],
    processed_images: list[ProcessedImage],
    gform2_roles: list[str] | None,
    gform2_ref: str | None,
    launch_links: list[ExtractedDiscordLink],
    proofs_links: list[ExtractedDiscordLink],
    opened_at: str | None,
    closed_at: str | None,
) -> list[str]:
    """Build a compact, token-efficient transcript prompt with pre-extracted deterministic headers."""
    lines: list[str] = [
        "=== PRE-EXTRACTED SIGNALS (DETERMINISTIC) ===",
        f"opened_at: {opened_at or 'unknown'}",
        f"closed_at: {closed_at or 'unknown'}",
        f"gform2_roles ({gform2_ref or 'none'}): {', '.join(gform2_roles) if gform2_roles else 'NOT_PRESENT'}",
    ]
    if launch_links:
        lines.append(
            "launch_links: "
            + " ; ".join(
                f"{l.message_ref} by {l.author} ({l.timestamp or '?'}) -> {l.category}: {l.url}"
                for l in launch_links
            )
        )
    else:
        lines.append("launch_links: NONE")

    if proofs_links:
        lines.append(
            "proofs_links: "
            + " ; ".join(
                f"{l.message_ref} by {l.author} ({l.timestamp or '?'}) -> {l.category}: {l.url}"
                for l in proofs_links
            )
        )
    else:
        lines.append("proofs_links: NONE")

    expired = [img for img in processed_images if img.status != "VERIFIED"]
    if expired:
        lines.append(
            "expired_or_unreadable_images: "
            + " ; ".join(f"{img.message_ref} ({img.status}: {img.notes})" for img in expired)
        )

    lines.append("\n=== TRANSCRIPT MESSAGES ===")
    for msg in messages:
        bot_tag = " [BOT]" if msg.is_bot else ""
        edit_tag = " (edited)" if msg.is_edited else ""
        ts_part = msg.timestamp or "?"
        header = f"[{msg.ref}] {ts_part} | {msg.author}{bot_tag}{edit_tag}:"
        lines.append(header)
        if msg.reply_to:
            lines.append(f"  ↳ replying to: {msg.reply_to}")
        if msg.text:
            for tline in msg.text.splitlines():
                lines.append(f"  {tline}")
        for emb in msg.embeds:
            lines.append("  [EMBED] " + " | ".join(emb.splitlines()))
        if msg.attachment_refs:
            lines.append("  [ATTACHMENTS] " + ", ".join(msg.attachment_refs))
    return lines

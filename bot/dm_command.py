"""Standalone `/dm` slash command — zero coupling, zero logs, open to all users."""

from __future__ import annotations

import io
from typing import Any

import discord
from discord import app_commands

MAX_DM_BYTES = 10 * 1024 * 1024  # 10 MiB standard Discord upload limit

_IMAGE_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_BARE_EXT_WORDS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp", "image", "file"})


def _detect_image_ext(data: bytes, content_type: str | None = None) -> str | None:
    """Detect image file extension from magic bytes first, then MIME type."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith(b"BM"):
        return ".bmp"
    cleaned_ct = (content_type or "").split(";", 1)[0].strip().lower()
    return _IMAGE_MIME_TO_EXT.get(cleaned_ct)


def _normalize_attachment_filename(attachment: Any, data: bytes | None = None) -> str:
    """Ensure image uploads have a valid file extension so Discord renders them inline."""
    raw_name = (getattr(attachment, "filename", None) or "").strip()
    ext = _detect_image_ext(data or b"", getattr(attachment, "content_type", None))
    if ext is not None:
        lower_name = raw_name.lower()
        if not any(lower_name.endswith(e) for e in _IMAGE_EXTS):
            if not raw_name or lower_name in _BARE_EXT_WORDS:
                return f"image{ext}"
            return f"{raw_name}{ext}"
    return raw_name or "attachment"


def register_dm_command(tree: app_commands.CommandTree) -> None:
    """Register `/dm` on `tree`."""

    @tree.command(
        name="dm",
        description="Send a DM (text, GIF, image, or file) to a user.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        user="Pick a user",
        message="Text or GIF/image link (max 2,000 chars)",
        file="Any image, GIF, or file (max 10 MB)",
    )
    async def slash_dm(
        interaction: discord.Interaction,
        user: discord.User,
        message: str | None = None,
        file: discord.Attachment | None = None,
    ) -> None:
        text = (message or "").strip()
        if not text and file is None:
            await interaction.response.send_message(
                "Provide a `message` or a `file`.", ephemeral=True
            )
            return
        if len(text) > 2000:
            await interaction.response.send_message(
                "Message exceeds Discord's 2,000 character limit.", ephemeral=True
            )
            return
        if file is not None and file.size > MAX_DM_BYTES:
            await interaction.response.send_message(
                "File exceeds the 10 MB limit.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        dm_file: discord.File | None = None
        buf: io.BytesIO | None = None
        try:
            if file is not None:
                raw_bytes = await file.read()
                norm_name = _normalize_attachment_filename(file, raw_bytes)
                buf = io.BytesIO(raw_bytes)
                dm_file = discord.File(
                    buf,
                    filename=norm_name,
                    spoiler=file.is_spoiler(),
                )
                await user.send(content=text or None, file=dm_file)
            else:
                await user.send(content=text)
        except discord.Forbidden:
            await interaction.followup.send(
                "Cannot DM that user (DMs off, blocked, or no mutual server).",
                ephemeral=True,
            )
            return
        except discord.HTTPException as exc:
            await interaction.followup.send(
                f"Failed to send DM (HTTP {exc.status}).", ephemeral=True
            )
            return
        finally:
            if dm_file is not None:
                dm_file.close()
            if buf is not None:
                buf.close()

        await interaction.followup.send(f"Sent DM to **{user}**.", ephemeral=True)

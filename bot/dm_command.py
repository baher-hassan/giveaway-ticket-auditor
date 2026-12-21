"""Standalone `/dm` slash command — zero coupling, zero logs, open to all users."""

from __future__ import annotations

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


def _parse_user_id(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip().strip("<>@!")
    return int(cleaned) if cleaned.isascii() and cleaned.isdigit() and 15 <= len(cleaned) <= 22 else None


def _normalize_attachment_filename(attachment: Any) -> str:
    """Ensure image uploads have a valid file extension so Discord renders them inline."""
    raw_name = (getattr(attachment, "filename", None) or "").strip()
    raw_ct = (getattr(attachment, "content_type", None) or "").split(";", 1)[0].strip().lower()
    ext = _IMAGE_MIME_TO_EXT.get(raw_ct)
    if ext is not None:
        lower_name = raw_name.lower()
        if not any(lower_name.endswith(e) for e in _IMAGE_EXTS):
            if not raw_name or lower_name in _BARE_EXT_WORDS:
                return f"image{ext}"
            return f"{raw_name}{ext}"
    return raw_name or "attachment"


def _iter_visible_users(interaction: discord.Interaction) -> list[Any]:
    seen: set[int] = set()
    out: list[Any] = []
    guild = getattr(interaction, "guild", None)
    for m in getattr(guild, "members", None) or []:
        mid = getattr(m, "id", None)
        if mid is not None and mid not in seen:
            seen.add(mid)
            out.append(m)
    client = getattr(interaction, "client", None)
    for u in getattr(client, "users", None) or []:
        uid = getattr(u, "id", None)
        if uid is not None and uid not in seen:
            seen.add(uid)
            out.append(u)
    return out


def _resolve_user_input(raw: str | None, interaction: discord.Interaction) -> tuple[Any | None, int | None]:
    """Resolve a single `user` field containing a raw User ID, @mention, or cached username."""
    uid = _parse_user_id(raw)
    if uid is not None:
        return None, uid
    needle = (raw or "").strip().lstrip("@").lower()
    if not needle:
        return None, None
    for candidate in _iter_visible_users(interaction):
        names = [
            str(getattr(candidate, "name", "") or "").lower(),
            str(getattr(candidate, "global_name", "") or "").lower(),
            str(getattr(candidate, "display_name", "") or "").lower(),
        ]
        if needle in names:
            return candidate, int(candidate.id)
    return None, None


def register_dm_command(tree: app_commands.CommandTree) -> None:
    """Register `/dm` on `tree`."""

    @tree.command(
        name="dm",
        description="Send a DM (text, GIF, image, or file) to a user.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        user="Pick a user, paste @mention, or type a Discord User ID",
        message="Text or GIF/image link (max 2,000 chars)",
        file="Any image, GIF, or file (max 10 MB)",
    )
    async def slash_dm(
        interaction: discord.Interaction,
        user: str,
        message: str | None = None,
        file: discord.Attachment | None = None,
    ) -> None:
        target_obj, uid = _resolve_user_input(user, interaction)
        if uid is None:
            await interaction.response.send_message(
                "Provide a valid user, `@mention`, or Discord User ID.", ephemeral=True
            )
            return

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

        target = target_obj or interaction.client.get_user(uid)
        if target is None:
            try:
                target = await interaction.client.fetch_user(uid)
            except discord.NotFound:
                await interaction.followup.send("User not found.", ephemeral=True)
                return
            except discord.HTTPException as exc:
                await interaction.followup.send(
                    f"Failed to fetch user (HTTP {exc.status}).", ephemeral=True
                )
                return

        dm_file: discord.File | None = None
        try:
            if file is not None:
                norm_name = _normalize_attachment_filename(file)
                dm_file = await file.to_file(
                    filename=norm_name,
                    spoiler=file.is_spoiler(),
                )
                await target.send(content=text or None, file=dm_file)
            else:
                await target.send(content=text)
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

        await interaction.followup.send(f"Sent DM to **{target}**.", ephemeral=True)

    @slash_dm.autocomplete("user")
    async def slash_dm_user_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        needle = current.strip().lstrip("@").lower()
        choices: list[app_commands.Choice[str]] = []
        for candidate in _iter_visible_users(interaction):
            uname = str(getattr(candidate, "name", "") or "")
            dname = str(getattr(candidate, "display_name", "") or getattr(candidate, "global_name", "") or uname)
            cid = str(getattr(candidate, "id", ""))
            label = f"{dname} (@{uname})" if dname and dname.lower() != uname.lower() else f"@{uname}"
            if needle and needle not in label.lower() and needle not in cid:
                continue
            choices.append(app_commands.Choice(name=label[:100], value=cid))
            if len(choices) >= 25:
                break
        return choices

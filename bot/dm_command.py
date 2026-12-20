"""Standalone `/dm` slash command — zero coupling, zero logs, open to all users."""

from __future__ import annotations

import discord
from discord import app_commands

MAX_DM_BYTES = 10 * 1024 * 1024  # 10 MiB standard Discord upload limit


def _parse_user_id(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.strip().strip("<>@!")
    return int(cleaned) if cleaned.isascii() and cleaned.isdigit() and 15 <= len(cleaned) <= 22 else None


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
        user_id="Or paste a user ID / @mention",
        message="Text or GIF/image link (max 2,000 chars)",
        file="Any image, GIF, or file (max 10 MB)",
    )
    async def slash_dm(
        interaction: discord.Interaction,
        user: discord.User | None = None,
        user_id: str | None = None,
        message: str | None = None,
        file: discord.Attachment | None = None,
    ) -> None:
        uid = user.id if user is not None else _parse_user_id(user_id)
        if uid is None:
            await interaction.response.send_message(
                "Provide a valid `user` or `user_id`.", ephemeral=True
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

        target = user or interaction.client.get_user(uid)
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
                dm_file = await file.to_file(spoiler=file.is_spoiler())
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

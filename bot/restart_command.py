"""Standalone `/restart` slash command — graceful close for Docker auto-restart."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands


def register_restart_command(
    tree: app_commands.CommandTree,
    *,
    is_allowed: Callable[[int], bool],
    get_log_channel: Callable[[], Awaitable[discord.abc.Messageable | None]],
) -> None:
    """Register the authorized `/restart` slash command on `tree`."""
    restarting = False

    @tree.command(
        name="restart",
        description="Gracefully restart the bot (authorized users only).",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def slash_restart(interaction: discord.Interaction) -> None:
        nonlocal restarting
        if not is_allowed(interaction.user.id):
            await interaction.response.send_message(
                "⛔ You are not authorized to run this command.", ephemeral=True
            )
            return

        if restarting:
            await interaction.response.send_message(
                "Restart already in progress.", ephemeral=True
            )
            return
        restarting = True

        await interaction.response.send_message("🔄 Restarting bot...", ephemeral=True)

        try:
            channel = await get_log_channel()
            if channel is not None:
                await channel.send(
                    f"🔄 **Restarting** — requested by **{interaction.user}** (`{interaction.user.id}`)."
                )
        except Exception:
            pass

        # Schedule outside `_bg_tasks` so `close()` does not cancel itself.
        asyncio.get_running_loop().create_task(interaction.client.close())

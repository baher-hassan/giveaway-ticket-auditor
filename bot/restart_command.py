"""Standalone `/restart` slash command — graceful close for Docker auto-restart."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands

PENDING_RESTART_META_KEY = "pending_restart"


async def announce_restart_if_pending(
    *,
    get_meta: Callable[[str], str | None],
    delete_meta: Callable[[str], None],
    get_log_channel: Callable[[], Awaitable[discord.abc.Messageable | None]],
    now: float | None = None,
) -> bool:
    """If a `/restart` marker was saved before shutdown, clear it and announce back-online in #audit-logs."""
    raw = get_meta(PENDING_RESTART_META_KEY)
    if not raw:
        return False
    try:
        delete_meta(PENDING_RESTART_META_KEY)
    except Exception:
        pass

    requester: str | None = None
    user_id: int | None = None
    elapsed_part = ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            requester = str(data.get("requested_by") or "").strip() or None
            raw_uid = data.get("user_id")
            if isinstance(raw_uid, int):
                user_id = raw_uid
            req_at = data.get("requested_at")
            if isinstance(req_at, (int, float)):
                ref_now = time.time() if now is None else float(now)
                elapsed = max(0.0, ref_now - float(req_at))
                if elapsed < 300.0:
                    elapsed_part = f" in **{elapsed:.1f}s**"
    except Exception:
        pass

    channel = await get_log_channel()
    if channel is None:
        return False

    if requester and user_id is not None:
        msg = f"✅ **Restarted** — back online{elapsed_part} (requested by **{requester}** (`{user_id}`))."
    elif requester:
        msg = f"✅ **Restarted** — back online{elapsed_part} (requested by **{requester}**)."
    else:
        msg = f"✅ **Restarted** — back online{elapsed_part}."

    await channel.send(msg)
    return True


def register_restart_command(
    tree: app_commands.CommandTree,
    *,
    is_allowed: Callable[[int], bool],
    get_log_channel: Callable[[], Awaitable[discord.abc.Messageable | None]],
    set_meta: Callable[[str, str], None] | None = None,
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

        if set_meta is not None:
            try:
                payload = json.dumps(
                    {
                        "requested_by": str(interaction.user),
                        "user_id": int(interaction.user.id),
                        "requested_at": time.time(),
                    }
                )
                set_meta(PENDING_RESTART_META_KEY, payload)
            except Exception:
                pass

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

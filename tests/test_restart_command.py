"""Unit tests for the standalone `/restart` slash command."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord import app_commands

from bot.restart_command import register_restart_command


class _FakeUser:
    def __init__(self, uid: int, name: str = "owner") -> None:
        self.id = uid
        self.name = name

    def __str__(self) -> str:
        return self.name


def _build_tree(
    *,
    allowed_ids: set[int] | None = None,
    log_channel: object | None = None,
    get_log_channel_error: Exception | None = None,
) -> app_commands.Command:
    allowed = allowed_ids if allowed_ids is not None else {42}
    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)

    async def _get_log_channel():
        if get_log_channel_error is not None:
            raise get_log_channel_error
        return log_channel

    register_restart_command(
        tree,
        is_allowed=lambda uid: uid in allowed,
        get_log_channel=_get_log_channel,
    )
    cmd = tree.get_command("restart")
    assert cmd is not None
    return cmd


def _make_interaction(uid: int = 42, name: str = "owner") -> SimpleNamespace:
    return SimpleNamespace(
        user=_FakeUser(uid=uid, name=name),
        client=SimpleNamespace(close=AsyncMock()),
        response=SimpleNamespace(send_message=AsyncMock()),
    )


class TestRestartCommand(unittest.TestCase):
    def test_command_registration_installs_and_contexts(self) -> None:
        cmd = _build_tree()
        self.assertEqual(cmd.name, "restart")
        self.assertEqual(len(cmd.parameters), 0)
        self.assertIsNotNone(cmd.allowed_installs)
        self.assertTrue(cmd.allowed_installs.guild)
        self.assertTrue(cmd.allowed_installs.user)
        self.assertIsNotNone(cmd.allowed_contexts)
        self.assertTrue(cmd.allowed_contexts.guild)
        self.assertTrue(cmd.allowed_contexts.dm_channel)
        self.assertTrue(cmd.allowed_contexts.private_channel)

    def test_unauthorized_user_denied(self) -> None:
        async def _run() -> None:
            log_ch = SimpleNamespace(send=AsyncMock())
            cmd = _build_tree(allowed_ids={42}, log_channel=log_ch)
            ix = _make_interaction(uid=999, name="stranger")

            await cmd.callback(ix)
            await asyncio.sleep(0)

            ix.response.send_message.assert_awaited_once()
            self.assertIn("not authorized", ix.response.send_message.call_args.args[0])
            self.assertTrue(ix.response.send_message.call_args.kwargs.get("ephemeral"))
            log_ch.send.assert_not_awaited()
            ix.client.close.assert_not_awaited()

        asyncio.run(_run())

    def test_authorized_posts_log_notice_and_closes_once(self) -> None:
        async def _run() -> None:
            log_ch = SimpleNamespace(send=AsyncMock())
            cmd = _build_tree(allowed_ids={42}, log_channel=log_ch)
            ix1 = _make_interaction(uid=42, name="owner")
            ix2 = _make_interaction(uid=42, name="owner")

            await cmd.callback(ix1)
            await cmd.callback(ix2)
            await asyncio.sleep(0)

            ix1.response.send_message.assert_awaited_once_with(
                "🔄 Restarting bot...", ephemeral=True
            )
            ix2.response.send_message.assert_awaited_once_with(
                "Restart already in progress.", ephemeral=True
            )
            log_ch.send.assert_awaited_once()
            self.assertIn("Restarting", log_ch.send.call_args.args[0])
            self.assertIn("owner", log_ch.send.call_args.args[0])
            ix1.client.close.assert_awaited_once()
            ix2.client.close.assert_not_awaited()

        asyncio.run(_run())

    def test_log_channel_failure_does_not_block_restart(self) -> None:
        async def _run() -> None:
            cmd = _build_tree(
                allowed_ids={42},
                get_log_channel_error=RuntimeError("channel down"),
            )
            ix = _make_interaction(uid=42, name="owner")

            await cmd.callback(ix)
            await asyncio.sleep(0)

            ix.response.send_message.assert_awaited_once_with(
                "🔄 Restarting bot...", ephemeral=True
            )
            ix.client.close.assert_awaited_once()

        asyncio.run(_run())

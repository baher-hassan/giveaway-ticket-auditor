"""Unit tests for the standalone `/dm` slash command."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord import app_commands

from bot.dm_command import (
    MAX_DM_BYTES,
    _normalize_attachment_filename,
    _parse_user_id,
    register_dm_command,
)


def _http_error(exc_cls: type[discord.HTTPException], status: int, code: int = 0) -> discord.HTTPException:
    resp = SimpleNamespace(status=status, reason="Error")
    return exc_cls(resp, {"message": "error", "code": code})


def _build_tree() -> tuple[app_commands.CommandTree, app_commands.Command]:
    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)
    register_dm_command(tree)
    cmd = tree.get_command("dm")
    assert cmd is not None
    return tree, cmd


def _make_interaction(
    *,
    cached_users: dict[int, object] | None = None,
    guild_members: list[object] | None = None,
    fetch_user: AsyncMock | None = None,
) -> SimpleNamespace:
    cache = cached_users or {}
    client = SimpleNamespace(
        users=list(cache.values()),
        get_user=lambda uid: cache.get(uid),
        fetch_user=fetch_user or AsyncMock(side_effect=_http_error(discord.NotFound, 404, 10013)),
    )
    guild = SimpleNamespace(members=guild_members or []) if guild_members is not None else None
    response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        client=client,
        guild=guild,
        response=response,
        followup=followup,
    )


class _FakeUser:
    def __init__(self, uid: int = 123456789012345678, name: str = "alice", display_name: str | None = None) -> None:
        self.id = uid
        self.name = name
        self.global_name = display_name or name
        self.display_name = display_name or name
        self.send = AsyncMock()

    def __str__(self) -> str:
        return self.name


def _make_user(uid: int = 123456789012345678, name: str = "alice", display_name: str | None = None) -> _FakeUser:
    return _FakeUser(uid=uid, name=name, display_name=display_name)


def _make_attachment(
    *,
    size: int = 1024,
    filename: str = "photo.png",
    content_type: str | None = "image/png",
    spoiler: bool = False,
    file_obj: object | None = None,
) -> SimpleNamespace:
    dm_file = file_obj or SimpleNamespace(close=lambda: None)
    return SimpleNamespace(
        size=size,
        filename=filename,
        content_type=content_type,
        is_spoiler=lambda: spoiler,
        to_file=AsyncMock(return_value=dm_file),
    )


class TestDmCommand(unittest.TestCase):
    def test_parse_user_id(self) -> None:
        self.assertEqual(_parse_user_id("123456789012345678"), 123456789012345678)
        self.assertEqual(_parse_user_id("<@123456789012345678>"), 123456789012345678)
        self.assertEqual(_parse_user_id("<@!123456789012345678>"), 123456789012345678)
        self.assertIsNone(_parse_user_id(None))
        self.assertIsNone(_parse_user_id(""))
        self.assertIsNone(_parse_user_id("not-an-id"))
        self.assertIsNone(_parse_user_id("12345"))
        self.assertIsNone(_parse_user_id("١٢٣٤٥٦٧٨٩٠١٢٣٤٥٦٧٨"))

    def test_normalize_attachment_filename(self) -> None:
        self.assertEqual(
            _normalize_attachment_filename(SimpleNamespace(filename="png", content_type="image/png")),
            "image.png",
        )
        self.assertEqual(
            _normalize_attachment_filename(SimpleNamespace(filename="screenshot", content_type="image/jpeg")),
            "screenshot.jpg",
        )
        self.assertEqual(
            _normalize_attachment_filename(SimpleNamespace(filename="pic.webp", content_type="image/webp")),
            "pic.webp",
        )
        self.assertEqual(
            _normalize_attachment_filename(SimpleNamespace(filename="doc.pdf", content_type="application/pdf")),
            "doc.pdf",
        )

    def test_command_registration_installs_and_contexts(self) -> None:
        _tree, cmd = _build_tree()
        self.assertEqual(cmd.name, "dm")
        self.assertEqual(list(cmd._params.keys()), ["user", "message", "file"])
        self.assertIsNotNone(cmd.allowed_installs)
        self.assertTrue(cmd.allowed_installs.guild)
        self.assertTrue(cmd.allowed_installs.user)
        self.assertIsNotNone(cmd.allowed_contexts)
        self.assertTrue(cmd.allowed_contexts.guild)
        self.assertTrue(cmd.allowed_contexts.dm_channel)
        self.assertTrue(cmd.allowed_contexts.private_channel)

    def test_validation_fast_fails_before_defer(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()
            target = _make_user()

            # Blank user
            ix = _make_interaction()
            await cmd.callback(ix, user="", message="hi")
            ix.response.defer.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

            # Invalid user text
            ix = _make_interaction()
            await cmd.callback(ix, user="abc", message="hi")
            ix.response.defer.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

            # Empty body & no file
            ix = _make_interaction(cached_users={target.id: target})
            await cmd.callback(ix, user=str(target.id), message="   ")
            ix.response.defer.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

            # Message > 2000 chars
            ix = _make_interaction(cached_users={target.id: target})
            await cmd.callback(ix, user=str(target.id), message="a" * 2001)
            ix.response.defer.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

            # File > 10 MiB (must not call to_file)
            big = _make_attachment(size=MAX_DM_BYTES + 1)
            ix = _make_interaction(cached_users={target.id: target})
            await cmd.callback(ix, user=str(target.id), file=big)
            ix.response.defer.assert_not_awaited()
            big.to_file.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

        asyncio.run(_run())

    def test_send_pure_text_via_username_and_autocomplete(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()
            target = _make_user(name="alice", display_name="Alice W")
            ix = _make_interaction(guild_members=[target])

            await cmd.callback(ix, user="@alice", message="  hello there  ")
            ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            target.send.assert_awaited_once_with(content="hello there")
            ix.followup.send.assert_awaited_once_with("Sent DM to **alice**.", ephemeral=True)

            ac_cb = cmd._params["user"].autocomplete  # type: ignore[attr-defined]
            choices = await ac_cb(ix, "ali")
            self.assertEqual(len(choices), 1)
            self.assertEqual(choices[0].value, str(target.id))

        asyncio.run(_run())

    def test_send_via_cached_and_uncached_user_id(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()

            # Cache hit -> fetch_user not called
            cached_target = _make_user(uid=111111111111111111, name="bob")
            ix_hit = _make_interaction(cached_users={cached_target.id: cached_target})
            await cmd.callback(ix_hit, user=f"<@!{cached_target.id}>", message="https://tenor.com/view/test")
            ix_hit.client.fetch_user.assert_not_awaited()
            cached_target.send.assert_awaited_once_with(content="https://tenor.com/view/test")

            # Cache miss -> fetch_user called
            fetched_target = _make_user(uid=222222222222222222, name="carol")
            fetch_mock = AsyncMock(return_value=fetched_target)
            ix_miss = _make_interaction(fetch_user=fetch_mock)
            await cmd.callback(ix_miss, user=str(fetched_target.id), message="hi")
            fetch_mock.assert_awaited_once_with(fetched_target.id)
            fetched_target.send.assert_awaited_once_with(content="hi")

        asyncio.run(_run())

    def test_send_extensionless_png_normalizes_filename_and_closes_handle(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()
            target = _make_user()
            closed = False

            def _close() -> None:
                nonlocal closed
                closed = True

            fake_file = SimpleNamespace(close=_close)
            att = _make_attachment(size=512, filename="png", content_type="image/png", spoiler=True, file_obj=fake_file)
            ix = _make_interaction(cached_users={target.id: target})

            await cmd.callback(ix, user=str(target.id), file=att)
            att.to_file.assert_awaited_once_with(filename="image.png", spoiler=True)
            target.send.assert_awaited_once_with(content=None, file=fake_file)
            self.assertTrue(closed)

        asyncio.run(_run())

    def test_error_handling_and_file_cleanup_on_failure(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()

            # NotFound during fetch_user
            ix_nf = _make_interaction(
                fetch_user=AsyncMock(side_effect=_http_error(discord.NotFound, 404, 10013))
            )
            await cmd.callback(ix_nf, user="333333333333333333", message="hi")
            ix_nf.followup.send.assert_awaited_once_with("User not found.", ephemeral=True)

            # Forbidden during send + file handle still closed
            closed = False

            def _close() -> None:
                nonlocal closed
                closed = True

            fake_file = SimpleNamespace(close=_close)
            att = _make_attachment(size=100, file_obj=fake_file)
            target_fb = _make_user()
            target_fb.send = AsyncMock(side_effect=_http_error(discord.Forbidden, 403, 50007))
            ix_fb = _make_interaction(cached_users={target_fb.id: target_fb})
            await cmd.callback(ix_fb, user=str(target_fb.id), file=att)
            self.assertTrue(closed)
            self.assertIn("Cannot DM that user", ix_fb.followup.send.call_args.args[0])

            # HTTPException during send
            target_http = _make_user()
            target_http.send = AsyncMock(side_effect=_http_error(discord.HTTPException, 500, 0))
            ix_http = _make_interaction(cached_users={target_http.id: target_http})
            await cmd.callback(ix_http, user=str(target_http.id), message="hi")
            self.assertIn("HTTP 500", ix_http.followup.send.call_args.args[0])

        asyncio.run(_run())

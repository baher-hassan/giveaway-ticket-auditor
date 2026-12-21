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
    _detect_image_ext,
    _normalize_attachment_filename,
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


def _make_interaction() -> SimpleNamespace:
    response = SimpleNamespace(
        send_message=AsyncMock(),
        defer=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        response=response,
        followup=followup,
    )


class _FakeUser:
    def __init__(self, uid: int = 123456789012345678, name: str = "alice") -> None:
        self.id = uid
        self.name = name
        self.send = AsyncMock()

    def __str__(self) -> str:
        return self.name


def _make_user(uid: int = 123456789012345678, name: str = "alice") -> _FakeUser:
    return _FakeUser(uid=uid, name=name)


def _make_attachment(
    *,
    data: bytes = b"\x89PNG\r\n\x1a\nfake",
    size: int | None = None,
    filename: str = "png",
    content_type: str | None = "application/octet-stream",
    spoiler: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        size=len(data) if size is None else size,
        filename=filename,
        content_type=content_type,
        is_spoiler=lambda: spoiler,
        read=AsyncMock(return_value=data),
    )


class TestDmCommand(unittest.TestCase):
    def test_detect_image_ext_magic_bytes_and_mime(self) -> None:
        self.assertEqual(_detect_image_ext(b"\x89PNG\r\n\x1a\n1234", "application/octet-stream"), ".png")
        self.assertEqual(_detect_image_ext(b"\xff\xd8\xff\xe01234", None), ".jpg")
        self.assertEqual(_detect_image_ext(b"GIF89a1234", None), ".gif")
        self.assertEqual(_detect_image_ext(b"RIFF\x00\x00\x00\x00WEBP", None), ".webp")
        self.assertEqual(_detect_image_ext(b"BM1234", None), ".bmp")
        self.assertEqual(_detect_image_ext(b"plain text", "image/png"), ".png")
        self.assertIsNone(_detect_image_ext(b"plain text", "application/pdf"))

    def test_normalize_attachment_filename_handles_clipboard_pastes(self) -> None:
        self.assertEqual(
            _normalize_attachment_filename(
                SimpleNamespace(filename="png", content_type="application/octet-stream"),
                b"\x89PNG\r\n\x1a\nbytes",
            ),
            "image.png",
        )
        self.assertEqual(
            _normalize_attachment_filename(
                SimpleNamespace(filename="image", content_type=None),
                b"\xff\xd8\xff\xe0bytes",
            ),
            "image.jpg",
        )
        self.assertEqual(
            _normalize_attachment_filename(
                SimpleNamespace(filename="screenshot", content_type="application/octet-stream"),
                b"RIFF\x01\x02\x03\x04WEBP",
            ),
            "screenshot.webp",
        )
        self.assertEqual(
            _normalize_attachment_filename(
                SimpleNamespace(filename="photo.png", content_type="image/png"),
                b"\x89PNG\r\n\x1a\nbytes",
            ),
            "photo.png",
        )
        self.assertEqual(
            _normalize_attachment_filename(
                SimpleNamespace(filename="doc.pdf", content_type="application/pdf"),
                b"%PDF-1.4",
            ),
            "doc.pdf",
        )

    def test_command_registration_native_user_picker(self) -> None:
        _tree, cmd = _build_tree()
        self.assertEqual(cmd.name, "dm")
        self.assertEqual(list(cmd._params.keys()), ["user", "message", "file"])
        self.assertEqual(cmd._params["user"].type, discord.AppCommandOptionType.user)
        self.assertTrue(cmd._params["user"].required)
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

            # Empty body & no file
            ix = _make_interaction()
            await cmd.callback(ix, user=target, message="   ")
            ix.response.defer.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

            # Message > 2000 chars
            ix = _make_interaction()
            await cmd.callback(ix, user=target, message="a" * 2001)
            ix.response.defer.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

            # File > 10 MiB (must not call read)
            big = _make_attachment(size=MAX_DM_BYTES + 1)
            ix = _make_interaction()
            await cmd.callback(ix, user=target, file=big)
            ix.response.defer.assert_not_awaited()
            big.read.assert_not_awaited()
            ix.response.send_message.assert_awaited_once()

        asyncio.run(_run())

    def test_send_pure_text(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()
            target = _make_user(name="alice")
            ix = _make_interaction()

            await cmd.callback(ix, user=target, message="  hello there  ")
            ix.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            target.send.assert_awaited_once_with(content="hello there")
            ix.followup.send.assert_awaited_once_with("Sent DM to **alice**.", ephemeral=True)

        asyncio.run(_run())

    def test_send_clipboard_png_alone_and_with_text(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()

            # Image alone
            target1 = _make_user()
            att1 = _make_attachment(
                data=b"\x89PNG\r\n\x1a\npng-alone",
                filename="png",
                content_type="application/octet-stream",
                spoiler=False,
            )
            ix1 = _make_interaction()
            await cmd.callback(ix1, user=target1, file=att1)
            kwargs1 = target1.send.call_args.kwargs
            self.assertIsNone(kwargs1["content"])
            self.assertIsInstance(kwargs1["file"], discord.File)
            self.assertEqual(kwargs1["file"].filename, "image.png")

            # Image WITH text message (clipboard paste, no extension, wrong MIME)
            target2 = _make_user()
            att2 = _make_attachment(
                data=b"\x89PNG\r\n\x1a\npng-with-text",
                filename="png",
                content_type="application/octet-stream",
                spoiler=True,
            )
            ix2 = _make_interaction()
            await cmd.callback(ix2, user=target2, message="they put me in a box", file=att2)
            kwargs2 = target2.send.call_args.kwargs
            self.assertEqual(kwargs2["content"], "they put me in a box")
            self.assertIsInstance(kwargs2["file"], discord.File)
            self.assertEqual(kwargs2["file"].filename, "SPOILER_image.png")

        asyncio.run(_run())

    def test_error_handling_and_file_cleanup_on_failure(self) -> None:
        async def _run() -> None:
            _tree, cmd = _build_tree()

            att = _make_attachment(data=b"\x89PNG\r\n\x1a\nerr")
            target_fb = _make_user()
            target_fb.send = AsyncMock(side_effect=_http_error(discord.Forbidden, 403, 50007))
            ix_fb = _make_interaction()
            await cmd.callback(ix_fb, user=target_fb, file=att)
            self.assertIn("Cannot DM that user", ix_fb.followup.send.call_args.args[0])
            sent_file = target_fb.send.call_args.kwargs["file"]
            self.assertTrue(sent_file.fp.closed)

            target_http = _make_user()
            target_http.send = AsyncMock(side_effect=_http_error(discord.HTTPException, 500, 0))
            ix_http = _make_interaction()
            await cmd.callback(ix_http, user=target_http, message="hi")
            self.assertIn("HTTP 500", ix_http.followup.send.call_args.args[0])

        asyncio.run(_run())

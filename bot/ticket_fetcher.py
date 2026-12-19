"""Read-only Ticket Tool transcript fetcher (Playwright iframe piercing + local .html)."""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from bot.browser_manager import BrowserManager
from scripts import audit_tools

logger = logging.getLogger(__name__)

_LOGIN_MARKERS = (
    "login required",
    "login with discord",
    "sign in with discord",
    "discord.com/oauth2/authorize",
)

_IMAGE_URL_RE = re.compile(
    r"https?://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/[^\s\"'<>]+",
    re.IGNORECASE,
)

_IMG_SRC_RE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.IGNORECASE)

_SKIP_IMG_SUBSTRINGS = (
    "/avatars/",
    "/emojis/",
    "/icons/",
    "/role-icons/",
    "/embed/avatars/",
    "twemoji.maxcdn.com",
)

_TT_B64_MESSAGES_RE = re.compile(
    r"""\b(?:let|var|const)\s+messages\s*=\s*["']([A-Za-z0-9+/=\s]+)["']""",
    re.IGNORECASE,
)


def decode_tickettool_base64_messages(html: str) -> list[dict[str, Any]]:
    """Decode Ticket Tool's embedded Base64 JSON `let messages = "..."` payload if present."""
    match = _TT_B64_MESSAGES_RE.search(html or "")
    if not match:
        return []
    b64_payload = re.sub(r"\s+", "", match.group(1))
    if not b64_payload:
        return []
    pad = (-len(b64_payload)) % 4
    if pad:
        b64_payload += "=" * pad
    try:
        raw_json = base64.b64decode(b64_payload).decode("utf-8", errors="replace")
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return [m for m in parsed if isinstance(m, dict)]
    except Exception as exc:
        logger.warning("Failed decoding Ticket Tool Base64 messages payload: %s", exc)
    return []


def _decode_inline_base64_image(raw_b64: str) -> tuple[bytes | None, str]:
    """Decode an inline Ticket Tool attachment `base64` string (data URL or raw base64)."""
    val = (raw_b64 or "").strip()
    if not val:
        return None, ""
    content_type = "image/png"
    if val.startswith("data:"):
        header, _, b64_part = val.partition(",")
        if ";" in header:
            ct = header[5:].split(";", 1)[0].strip()
            if ct:
                content_type = ct
        val = b64_part.strip()
    if not val:
        return None, ""
    pad = (-len(val)) % 4
    if pad:
        val += "=" * pad
    try:
        return base64.b64decode(val), content_type
    except Exception:
        return None, ""


def _extract_base64_transcript_attachments(
    html: str, *, limit: int = 25
) -> tuple[list[str], dict[str, DownloadedAttachment]]:
    """Extract remote attachment URLs and inline Base64 images from Ticket Tool's JSON payload."""
    messages = decode_tickettool_base64_messages(html)
    if not messages:
        return [], {}

    remote_urls: list[str] = []
    seen_urls: set[str] = set()
    inline_attachments: dict[str, DownloadedAttachment] = {}

    def _add_remote(raw_url: str) -> None:
        url = html_lib.unescape(raw_url or "").strip()
        if not url or url in seen_urls or not url.lower().startswith(("http://", "https://")):
            return
        lower = url.lower()
        if any(skip in lower for skip in _SKIP_IMG_SUBSTRINGS):
            return
        seen_urls.add(url)
        remote_urls.append(url)

    for idx, msg in enumerate(messages, start=1):
        msg_id = str(msg.get("id") or f"m{idx}")
        for att_idx, att in enumerate(msg.get("attachments") or [], start=1):
            if not isinstance(att, dict):
                continue
            att_url = str(att.get("url") or "").strip()
            att_name = str(att.get("name") or "").strip() or (
                _filename_from_url(att_url) if att_url else f"attachment_{idx}_{att_idx}.png"
            )
            inline_b64 = str(att.get("base64") or "").strip()
            if inline_b64:
                raw_bytes, ct = _decode_inline_base64_image(inline_b64)
                if raw_bytes and _is_probable_image(att_name, ct):
                    key = att_url or f"inline://{msg_id}/{att_idx}/{att_name}"
                    inline_attachments[key] = DownloadedAttachment(
                        url=key,
                        filename=att_name,
                        status="VERIFIED",
                        content_type=ct,
                        data=raw_bytes,
                    )
                    continue
            if att_url and _is_probable_image(att_url, ""):
                _add_remote(att_url)
                if len(remote_urls) + len(inline_attachments) >= limit:
                    return remote_urls, inline_attachments

        for emb in msg.get("embeds") or []:
            if not isinstance(emb, dict):
                continue
            for img_field in ("image", "thumbnail"):
                img_obj = emb.get(img_field)
                if isinstance(img_obj, dict) and img_obj.get("url"):
                    _add_remote(str(img_obj["url"]))
                    if len(remote_urls) + len(inline_attachments) >= limit:
                        return remote_urls, inline_attachments

    return remote_urls, inline_attachments


def _extract_attachment_image_urls(html: str, *, limit: int = 25) -> list[str]:
    """Extract unique non-avatar/non-emoji attachment image URLs directly from transcript HTML."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(raw_url: str) -> None:
        url = html_lib.unescape(raw_url).strip()
        if not url or url in seen or not url.lower().startswith(("http://", "https://")):
            return
        lower = url.lower()
        if any(skip in lower for skip in _SKIP_IMG_SUBSTRINGS):
            return
        seen.add(url)
        urls.append(url)

    for match in _IMAGE_URL_RE.findall(html):
        _add(match)
        if len(urls) >= limit:
            return urls

    for src in _IMG_SRC_RE.findall(html):
        _add(src)
        if len(urls) >= limit:
            return urls

    return urls


class TicketToolAuthExpiredError(RuntimeError):
    """Raised when tickettool.xyz requires a fresh Discord OAuth login."""


@dataclass
class DownloadedAttachment:
    """Raw attachment download & liveness status."""

    url: str
    filename: str
    status: str  # "VERIFIED" | "EXPIRED_IMAGE" | "UNREADABLE"
    content_type: str = ""
    data: bytes | None = None
    width: int | None = None
    height: int | None = None
    error: str | None = None


@dataclass
class FetchedTranscript:
    """Raw HTML transcript and downloaded attachment payloads."""

    url: str
    channel_id: str
    bucket_id: str | None
    slug: str | None
    html: str
    source: str  # "tickettool_playwright" | "html_attachment"
    attachments: dict[str, DownloadedAttachment] = field(default_factory=dict)


def _filename_from_url(url: str) -> str:
    parsed = urlparse(url)
    name = Path(parsed.path).name
    return name or "attachment.png"


def _is_probable_image(url: str, content_type: str) -> bool:
    ct = (content_type or "").lower()
    if ct.startswith("image/"):
        return True
    path_lower = urlparse(url).path.lower()
    return path_lower.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"))


class TicketFetcher:
    """Fetches Ticket Tool transcripts via Playwright iframe piercing or direct .html files."""

    def __init__(self, browser_manager: BrowserManager) -> None:
        self.browser_manager = browser_manager
        self._http_client: httpx.AsyncClient | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=15.0,
                follow_redirects=True,
                limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
            )
        return self._http_client

    async def close(self) -> None:
        """Close the shared pooled httpx client."""
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None

    async def _download_images_parallel(
        self,
        urls: list[str],
        *,
        max_concurrency: int = 6,
        context: Any | None = None,
    ) -> dict[str, DownloadedAttachment]:
        """Download attachment images once in parallel with bounded concurrency."""
        unique_urls = list(dict.fromkeys(u for u in urls if u))
        if not unique_urls:
            return {}

        sem = asyncio.Semaphore(max(1, max_concurrency))
        client = self._get_http_client()

        async def _fetch_one(img_url: str) -> tuple[str, DownloadedAttachment]:
            async with sem:
                host = urlparse(img_url).netloc.lower()
                if context is not None and "tickettool.xyz" in host:
                    return img_url, await self._download_via_playwright_context(context, img_url)
                return img_url, await self._download_via_httpx(client, img_url)

        results = await asyncio.gather(*(_fetch_one(u) for u in unique_urls))
        return {url: att for url, att in results}

    async def _download_via_playwright_context(
        self, context: Any, img_url: str
    ) -> DownloadedAttachment:
        filename = _filename_from_url(img_url)
        try:
            api_resp = await context.request.get(img_url, timeout=15_000)
            if api_resp.status in {403, 404, 410}:
                return DownloadedAttachment(
                    url=img_url,
                    filename=filename,
                    status="EXPIRED_IMAGE",
                    error=f"HTTP {api_resp.status}",
                )
            if api_resp.status >= 400:
                return DownloadedAttachment(
                    url=img_url,
                    filename=filename,
                    status="UNREADABLE",
                    error=f"HTTP {api_resp.status}",
                )
            ct = api_resp.headers.get("content-type", "")
            body = await api_resp.body()
            if not _is_probable_image(img_url, ct) or not body:
                return DownloadedAttachment(
                    url=img_url,
                    filename=filename,
                    status="UNREADABLE",
                    content_type=ct,
                    error="Non-image payload",
                )
            return DownloadedAttachment(
                url=img_url,
                filename=filename,
                status="VERIFIED",
                content_type=ct,
                data=body,
            )
        except Exception as exc:
            return DownloadedAttachment(
                url=img_url,
                filename=filename,
                status="UNREADABLE",
                error=str(exc),
            )

    async def fetch_from_html_file(self, html_path: Path, url: str) -> FetchedTranscript:
        """Load a direct Discord .html transcript attachment without needing Ticket Tool auth."""
        parsed = audit_tools.parse_ticket_url(url)
        html = html_path.read_text(encoding="utf-8", errors="replace")
        image_urls = _extract_attachment_image_urls(html, limit=25)
        b64_urls, inline_attachments = _extract_base64_transcript_attachments(html, limit=25)
        combined_urls = list(dict.fromkeys([*image_urls, *b64_urls]))[:25]
        attachments = await self._download_images_parallel(combined_urls)
        attachments.update(inline_attachments)

        return FetchedTranscript(
            url=parsed["url"],
            channel_id=parsed["channel_id"],
            bucket_id=parsed["bucket_id"],
            slug=parsed["slug"] or html_path.name,
            html=html,
            source="html_attachment",
            attachments=attachments,
        )

    async def _download_via_httpx(
        self, client: httpx.AsyncClient, img_url: str
    ) -> DownloadedAttachment:
        filename = _filename_from_url(img_url)
        try:
            resp = await client.get(img_url)
            if resp.status_code in {403, 404, 410}:
                return DownloadedAttachment(
                    url=img_url,
                    filename=filename,
                    status="EXPIRED_IMAGE",
                    error=f"HTTP {resp.status_code}",
                )
            if resp.status_code >= 400:
                return DownloadedAttachment(
                    url=img_url,
                    filename=filename,
                    status="UNREADABLE",
                    error=f"HTTP {resp.status_code}",
                )
            ct = resp.headers.get("content-type", "")
            if not _is_probable_image(img_url, ct) or not resp.content:
                return DownloadedAttachment(
                    url=img_url,
                    filename=filename,
                    status="UNREADABLE",
                    content_type=ct,
                    error="Non-image or empty response",
                )
            return DownloadedAttachment(
                url=img_url,
                filename=filename,
                status="VERIFIED",
                content_type=ct,
                data=resp.content,
            )
        except Exception as exc:
            return DownloadedAttachment(
                url=img_url,
                filename=filename,
                status="UNREADABLE",
                error=str(exc),
            )

    async def fetch_from_tickettool(self, url: str) -> FetchedTranscript:
        """Open a tickettool.xyz transcript URL, pierce the api.tickettool.xyz iframe, and extract HTML + images."""
        parsed = audit_tools.parse_ticket_url(url)
        if "api.tickettool.xyz" in url.lower():
            raise ValueError("Do not pass api.tickettool.xyz directly; pass the https://tickettool.xyz/transcript/v1/... URL.")

        lock = await self.browser_manager.acquire_tickettool_slot()
        async with lock:
            await self.browser_manager.wait_tickettool_cooldown()
            try:
                context = await self.browser_manager.get_tickettool_context()
            except FileNotFoundError as exc:
                raise TicketToolAuthExpiredError(str(exc)) from exc

            page = await context.new_page()
            try:
                logger.info("Fetching Ticket Tool transcript: %s", parsed["channel_id"])
                await page.goto(parsed["url"], wait_until="domcontentloaded", timeout=35_000)

                # Wait explicitly for the api.tickettool.xyz transcript iframe (200ms polling, up to ~25s)
                target_frame = None
                for attempt in range(125):  # up to ~25s total (covers cold-start on 1 GB VPS)
                    for frame in page.frames:
                        if "api.tickettool.xyz" in frame.url.lower():
                            target_frame = frame
                            break
                    if target_frame is not None:
                        break

                    # Wait at least 3s for Ticket Tool's SPA to validate cookies before assuming login is required
                    if attempt >= 15 and attempt % 5 == 0:
                        page_url_lower = page.url.lower()
                        body_preview = ""
                        try:
                            body_preview = (await page.locator("body").inner_text(timeout=1_500))[:1200].lower()
                        except Exception:
                            pass
                        if any(marker in page_url_lower or marker in body_preview for marker in _LOGIN_MARKERS):
                            raise TicketToolAuthExpiredError(
                                "Ticket Tool session expired ('Login Required'). "
                                "Refresh cookies via `scripts/push-auth.ps1` (or `python -m bot.auth_login`)."
                            )
                    await page.wait_for_timeout(200)

                if target_frame is None:
                    # Final check for login state before falling back to main frame
                    try:
                        body_preview = (await page.locator("body").inner_text(timeout=2_000))[:1200].lower()
                    except Exception:
                        body_preview = ""
                    if any(marker in body_preview for marker in _LOGIN_MARKERS):
                        raise TicketToolAuthExpiredError(
                            "Ticket Tool session expired ('Login Required'). "
                            "Refresh cookies via `scripts/push-auth.ps1` (or `python -m bot.auth_login`)."
                        )
                    target_frame = page.main_frame

                try:
                    await target_frame.wait_for_selector(".chatlog__message-group, discord-message", timeout=12_000)
                except Exception:
                    pass

                try:
                    await target_frame.wait_for_load_state("domcontentloaded", timeout=3_000)
                except Exception:
                    pass

                html = await target_frame.content()
                image_urls = _extract_attachment_image_urls(html, limit=25)
                b64_urls, inline_attachments = _extract_base64_transcript_attachments(html, limit=25)
                combined_urls = list(dict.fromkeys([*image_urls, *b64_urls]))[:25]
                attachments = await self._download_images_parallel(
                    combined_urls,
                    max_concurrency=6,
                    context=context,
                )
                attachments.update(inline_attachments)

                return FetchedTranscript(
                    url=parsed["url"],
                    channel_id=parsed["channel_id"],
                    bucket_id=parsed["bucket_id"],
                    slug=parsed["slug"],
                    html=html,
                    source="tickettool_playwright",
                    attachments=attachments,
                )
            finally:
                await page.close()

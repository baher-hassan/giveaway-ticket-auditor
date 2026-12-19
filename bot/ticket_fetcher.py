"""Read-only Ticket Tool transcript fetcher (Playwright iframe piercing + local .html)."""

from __future__ import annotations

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

_INSPECT_IMAGES_JS = """
() => {
  const skipParts = ['/avatars/', '/emojis/', '/icons/', '/role-icons/', '/embed/avatars/', 'twemoji.maxcdn.com'];
  const results = [];
  const seen = new Set();
  for (const img of document.querySelectorAll('img')) {
    const src = img.currentSrc || img.getAttribute('src') || '';
    if (!src || seen.has(src)) continue;
    const lower = src.toLowerCase();
    if (skipParts.some(p => lower.includes(p))) continue;
    const cls = (img.className || '').toString().toLowerCase();
    if (cls.includes('avatar') || cls.includes('emoji') || cls.includes('icon')) continue;
    seen.add(src);
    results.push({
      src,
      complete: Boolean(img.complete),
      naturalWidth: Number(img.naturalWidth || 0),
      naturalHeight: Number(img.naturalHeight || 0),
    });
  }
  return results;
}
"""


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

    async def fetch_from_html_file(self, html_path: Path, url: str) -> FetchedTranscript:
        """Load a direct Discord .html transcript attachment without needing Ticket Tool auth."""
        parsed = audit_tools.parse_ticket_url(url)
        html = html_path.read_text(encoding="utf-8", errors="replace")
        image_urls = list(dict.fromkeys(_IMAGE_URL_RE.findall(html)))
        attachments: dict[str, DownloadedAttachment] = {}

        if image_urls:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                for img_url in image_urls[:25]:
                    attachments[img_url] = await self._download_via_httpx(client, img_url)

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

                # Wait explicitly for the api.tickettool.xyz transcript iframe (or login prompt after hydration)
                target_frame = None
                for attempt in range(30):  # up to ~15s total
                    for frame in page.frames:
                        if "api.tickettool.xyz" in frame.url.lower():
                            target_frame = frame
                            break
                    if target_frame is not None:
                        break

                    # Wait at least 4s for Ticket Tool's SPA to validate cookies before assuming login is required
                    if attempt >= 8:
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
                    await page.wait_for_timeout(500)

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
                    await target_frame.wait_for_selector(".chatlog__message-group, discord-message", timeout=10_000)
                except Exception:
                    pass

                try:
                    await target_frame.wait_for_load_state("networkidle", timeout=10_000)
                except Exception:
                    # Expired Discord CDN images can delay networkidle; proceed after DOM is ready
                    await page.wait_for_timeout(1_000)

                html = await target_frame.content()
                img_infos: list[dict[str, Any]] = []
                try:
                    img_infos = await target_frame.evaluate(_INSPECT_IMAGES_JS)
                except Exception as exc:
                    logger.warning("Could not evaluate image status inside iframe: %s", exc)

                attachments: dict[str, DownloadedAttachment] = {}
                for info in img_infos[:25]:
                    src = str(info.get("src") or "").strip()
                    if not src:
                        continue
                    filename = _filename_from_url(src)
                    natural_w = int(info.get("naturalWidth") or 0)
                    natural_h = int(info.get("naturalHeight") or 0)
                    complete = bool(info.get("complete"))

                    if complete and natural_w == 0:
                        attachments[src] = DownloadedAttachment(
                            url=src,
                            filename=filename,
                            status="EXPIRED_IMAGE",
                            width=0,
                            height=0,
                            error="Image failed to render (naturalWidth=0 / likely Discord CDN expired)",
                        )
                        continue

                    try:
                        api_resp = await context.request.get(src, timeout=15_000)
                        if api_resp.status in {403, 404, 410}:
                            attachments[src] = DownloadedAttachment(
                                url=src,
                                filename=filename,
                                status="EXPIRED_IMAGE",
                                error=f"HTTP {api_resp.status}",
                            )
                            continue
                        if api_resp.status >= 400:
                            attachments[src] = DownloadedAttachment(
                                url=src,
                                filename=filename,
                                status="UNREADABLE",
                                error=f"HTTP {api_resp.status}",
                            )
                            continue
                        ct = api_resp.headers.get("content-type", "")
                        body = await api_resp.body()
                        if not _is_probable_image(src, ct) or not body:
                            attachments[src] = DownloadedAttachment(
                                url=src,
                                filename=filename,
                                status="UNREADABLE",
                                content_type=ct,
                                error="Non-image payload",
                            )
                            continue
                        attachments[src] = DownloadedAttachment(
                            url=src,
                            filename=filename,
                            status="VERIFIED",
                            content_type=ct,
                            data=body,
                            width=natural_w or None,
                            height=natural_h or None,
                        )
                    except Exception as exc:
                        attachments[src] = DownloadedAttachment(
                            url=src,
                            filename=filename,
                            status="UNREADABLE",
                            error=str(exc),
                        )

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

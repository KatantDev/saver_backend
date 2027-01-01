import logging
import re
import uuid
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urljoin, urlparse

import httpx

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.schema import PhotoDTO
from saver_backend.services.downloaders.ydl_source import YtDlpController

PICTURE_TIMEOUT = 30
SHORT_LINK_TIMEOUT = 15
# pin.it -> api.pinterest.com/url_shortener/<code>/redirect/ -> /pin/<id>/sent/
SHORT_LINK_HOPS = 3
SHORT_LINK_HOSTS = ("pin.it", "www.pin.it")
PIN_URL_RE = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)*pinterest\.[a-z.]+/pin/(?:[^/]*--)?(\d+)"
)

# Originals Telegram does not take as a photo. Pinterest keeps the same picture
# as a JPEG up to 1200 px wide, a size yt-dlp does not list. Prod 03.12-01.01:
# 14 requests for 9 pins ended with IMAGE_PROCESS_FAILED, the 5 checked were .heic
UNSUPPORTED_PICTURES = (".heic", ".heif")
ORIGINAL_PICTURE_RE = re.compile(r"/originals/(.+)\.hei[cf]$", re.IGNORECASE)


def _picture_extension(url: str) -> str:
    return Path(url.split("?", maxsplit=1)[0]).suffix.lower() or ".jpg"


def picture_urls(thumbnails: list[dict[str, Any]]) -> list[str]:
    """
    Links to the picture of a pin that Telegram can take, the best one first.

    :param thumbnails: Pictures from yt-dlp, from the smallest to the original.
    :return: The original, or its JPEG copies when it is a HEIC file.
    """
    urls = [str(item["url"]) for item in thumbnails if item.get("url")]
    if not urls or _picture_extension(urls[-1]) not in UNSUPPORTED_PICTURES:
        return urls[-1:]
    original = urls[-1].split("?", maxsplit=1)[0]
    large = ORIGINAL_PICTURE_RE.sub(r"/1200x/\1.jpg", original)
    copies = [
        url for url in urls if _picture_extension(url) not in UNSUPPORTED_PICTURES
    ]
    return [url for url in (large, *copies[-1:]) if url != original]


class PinterestYdlController(YtDlpController):
    """Asynchronous controller for downloading videos from Pinterest through yt-dlp."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.PINTEREST_YDL
    COOKIES: ClassVar[bool] = False
    # Prod 16.12: 40 pins (24 people) failed with «Unable to download JSON
    # metadata: HTTP Error 403» on the one route tried; the same pins opened
    # the next day from the server and every proxy. Another proxy, then the
    # server's own address.
    RETRIES_ON_ERROR: ClassVar[int] = 1
    DIRECT_FALLBACK: ClassVar[bool] = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with standard yt-dlp parameters for Pinterest."""
        super().__init__(*args, **kwargs)

        pinterest_params = {
            # Old pins have one file with picture and sound and no separate
            # streams: without «/best» they failed with «Requested format is
            # not available»
            "format": "bestvideo+bestaudio/best",
            # A pin with a picture has no video formats; it is sent as a photo
            "ignore_no_formats_error": True,
            "downloader": "aria2c",
            "downloader_args": ["-x", "16", "-s", "16", "-k", "1M"],
        }
        self._yt_dlp.params.update(pinterest_params)
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=pinterest_params["format"],
        )

    async def get_video_info(self, url: str) -> dict[str, Any] | None:
        """
        Get video info; a pin with a picture is sent right away as a photo.

        Most pins are pictures. yt-dlp answered «No video formats found» for
        them and the user got the general error (14 in three days).

        :param url: URL of the pin.
        :return: Dictionary with video information, None when the pin was a
            picture (already sent) or could not be read.
        """
        info = await super().get_video_info(await self._pin_url(url))
        if info and not info.get("formats"):
            await self._send_picture(info)
            return None
        return info

    async def _pin_url(self, url: str) -> str:
        """
        Turn a pin.it short link into the pin's own link, without loading pages.

        yt-dlp gives pin.it to its generic extractor, which downloads the whole
        page of the pin (/pin/<id>/sent/?invite_code=...) before the Pinterest
        extractor reads the pin from the API. Pinterest answered that page with
        «HTTP Error 429: Too Many Requests» (prod 08.12 17-20 UTC: 22 of 114
        pin.it links failed, 11 people). Only the redirects are followed here.

        :param url: Link the user sent.
        :return: https://www.pinterest.com/pin/<id>/, or the link itself when it
            is not a short link or could not be resolved.
        """
        if (urlparse(url).hostname or "").lower() not in SHORT_LINK_HOSTS:
            return url
        current = url
        try:
            async with self._short_link_client() as client:
                for _ in range(SHORT_LINK_HOPS):
                    response = await client.get(current)
                    location = response.headers.get("location")
                    if not response.is_redirect or not location:
                        break
                    current = urljoin(current, location)
                    pin = PIN_URL_RE.match(current)
                    if pin:
                        return f"https://www.pinterest.com/pin/{pin.group(1)}/"
        except httpx.HTTPError as e:
            logging.warning("Pinterest short link %s not resolved: %r", url, e)
        return url

    def _short_link_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            proxy=self._proxy or None,
            timeout=SHORT_LINK_TIMEOUT,
            follow_redirects=False,
        )

    async def _send_picture(self, info: dict[str, Any]) -> None:
        """
        Download the original picture of a pin and send it.

        :param info: The dictionary from yt_dlp.extract_info.
        """
        urls = picture_urls(info.get("thumbnails") or [])
        if not urls:
            logging.error(
                "Pinterest pin has neither video nor picture: %s", info.get("id")
            )
            await self._send_error_message()
            return
        extension = _picture_extension(urls[0])
        path = self._download_directory / (
            f"{info.get('id')}.{uuid.uuid4().hex[:6]}{extension}"
        )
        try:
            await self._download_first_picture(urls, path)
        except httpx.HTTPError as e:
            logging.error(
                "Pinterest picture of %s was not downloaded: %s",
                info.get("id"),
                type(e).__name__,
            )
            await self._send_error_message()
            return
        photo = PhotoDTO(
            url=self._resolution.url,
            source_id=str(info.get("id") or ""),
            path=path,
        )
        try:
            send = (
                self._telegram_bot_controller.send_finish_downloading_gif
                if extension == ".gif"
                else self._telegram_bot_controller.send_finish_downloading_photo
            )
            await send(
                photo, telegram_id=self._telegram_id, message_id=self._message_id
            )
            self._message_id = None
            await self._create_history_entry()
        finally:
            path.unlink(missing_ok=True)

    async def _download_first_picture(self, urls: list[str], path: Path) -> None:
        """Download the first of the links that answers."""
        for url in urls[:-1]:
            try:
                await self._download_picture(url, path)
                return
            except httpx.HTTPError as e:
                logging.warning("Pinterest picture %s not downloaded: %r", url, e)
        await self._download_picture(urls[-1], path)

    async def _download_picture(self, url: str, path: Path) -> None:
        last_error: httpx.HTTPError | None = None
        # Through the proxy the page was read with, then directly
        for proxy in dict.fromkeys([self._proxy or None, None]):
            try:
                async with httpx.AsyncClient(
                    proxy=proxy,
                    timeout=PICTURE_TIMEOUT,
                    follow_redirects=True,
                ) as client:
                    response = await client.get(url)
                    response.raise_for_status()
                    path.write_bytes(response.content)
                    return
            except httpx.HTTPError as e:
                last_error = e
        if last_error:
            raise last_error

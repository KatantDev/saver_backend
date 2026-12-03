import asyncio
import html
import logging
import re
from typing import Any, ClassVar

import httpx
from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import ProxyType, SourceEnum
from saver_backend.services.downloaders.vk_common import fill_plain_file_sizes
from saver_backend.services.downloaders.ydl_source import YtDlpController

# ok.ru answers about every fifth request with a page that has no player in it;
# the next request for the same video works (14 of 72 on prod on 24.11).
# About one fresh session in ten lands on a login form instead of the video
# and keeps getting it, so a few more sessions are tried (7 of 60 on prod).
PLAYER_ERROR = "Unable to extract player"
# What ok.ru says about a video nobody can watch any more
OK_GONE_HINTS = (
    "the video is blocked",
    "has not been found or is blocked",
)
PLAYER_ATTEMPTS = 5
PLAYER_RETRY_PAUSE = 1.0
# Instead of the player ok.ru shows a stub for a deleted video and for one
# closed to the country of the address. yt-dlp only says «Unable to extract
# player», the bot asked 5 times and answered «error, we were told» (prod
# 26.11-03.12: 13 of 16 such failures). A page of a live video never has it
# (52 pages through every route on prod, 03.12), while the transient page
# without the player has none either.
STUB_RE = re.compile(r'class="stub-empty_t"[^>]*>([^<]+)<')
STUB_GONE_HINTS = ("не найдено", "not found", "заблокировано", "blocked", "удалено")
STUB_REGION_HINTS = ("для региона", "your region", "in your country")
STUB_TIMEOUT = 10
STUB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "ru",
}

# Plain https files of ok.ru: yt-dlp gives them a name and no size of the frame.
# About every fifth answer has only these and no streams, and the bot said
# «no formats» (71 times for one user on prod on 23.11).
PLAIN_FILE_HEIGHTS = {
    "mobile": 144,
    "lowest": 240,
    "low": 360,
    "sd": 480,
    "hd": 720,
    "full": 1080,
    "quad": 1440,
    "ultra": 2160,
}


async def ok_stub(url: str, proxy: str | None) -> str | None:
    """
    The text ok.ru shows instead of the player, lower-cased.

    :param url: The video page.
    :param proxy: The proxy the video was asked through.
    :return: The text, or None when the page has the player or did not load.
    """
    try:
        async with httpx.AsyncClient(
            proxy=proxy or None,
            timeout=STUB_TIMEOUT,
            follow_redirects=True,
            headers=STUB_HEADERS,
        ) as client:
            response = await client.get(url)
    except httpx.HTTPError as e:
        logging.info("ok.ru page not read for the stub: %s (%s)", url, e)
        return None
    return stub_text(response.text)


def stub_text(page: str) -> str | None:
    """
    The stub text of an ok.ru page, lower-cased, with plain spaces.

    :param page: The page.
    :return: The text, or None when there is no stub.
    """
    match = STUB_RE.search(page)
    if not match:
        return None
    return " ".join(html.unescape(match.group(1)).split()).lower()


class OkYdlController(YtDlpController):
    """Asynchronous controller for downloading videos from ok.ru through yt-dlp."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.OK_YDL
    PROXY_TYPE: ClassVar[ProxyType] = ProxyType.RU
    COOKIES: ClassVar[bool] = False
    # At download the answer may again come without the player or without the
    # stream the user picked from the menu: two more tries through other proxies
    RETRIES_ON_ERROR: ClassVar[int] = 2

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with standard yt-dlp parameters for ok.ru."""
        super().__init__(*args, **kwargs)

        ok_params = {
            "downloader": "aria2c",
            "downloader_args": ["-x", "16", "-s", "16", "-k", "1M"],
        }
        self._yt_dlp.params.update(ok_params)

    def _prepare_info(self, info_dict: dict[str, Any]) -> dict[str, Any]:
        """
        Give the plain https files their height so they count as qualities.

        :param info_dict: The dictionary from yt_dlp.extract_info.
        :return: The same dictionary with heights filled in.
        """
        for format_info in info_dict.get("formats") or []:
            height = PLAIN_FILE_HEIGHTS.get(str(format_info.get("format_id")))
            if height and not format_info.get("height"):
                format_info["height"] = height
        return info_dict

    async def _complete_info(self, info_dict: dict[str, Any]) -> dict[str, Any]:
        return await fill_plain_file_sizes(info_dict, self._proxy)

    async def get_video_info(self, url: str) -> dict[str, Any] | None:
        """
        Get video info, asking again when ok.ru returns a page without the player.

        :param url: URL of the video.
        :return: Dictionary with video information or None on failure.
        """
        for attempt in range(1, PLAYER_ATTEMPTS + 1):
            try:
                return await YtDlpController.get_video_info(self, url)
            except DownloadError as e:
                if any(hint in str(e).lower() for hint in OK_GONE_HINTS):
                    logging.info("ok.ru video is blocked or gone: %s (%s)", url, e)
                    await self._say_gone("not_found")
                    return None
                if PLAYER_ERROR not in str(e):
                    raise
                stub = await ok_stub(url, self._proxy)
                if stub and any(hint in stub for hint in STUB_REGION_HINTS):
                    if self._proxy and attempt < PLAYER_ATTEMPTS:
                        # Closed to Russia, the country of these proxies:
                        # 4820784974438 opened from the server (03.12)
                        logging.info(
                            "ok.ru video closed to the proxy's country, "
                            "asking from the server: %s",
                            url,
                        )
                        self._switch_to_direct()
                        continue
                    logging.info("ok.ru video closed to the region: %s", url)
                    await self._say_gone("region_blocked")
                    return None
                if stub and any(hint in stub for hint in STUB_GONE_HINTS):
                    logging.info("ok.ru video deleted: %s (%s)", url, stub)
                    await self._say_gone("not_found")
                    return None
                if attempt == PLAYER_ATTEMPTS:
                    raise
                logging.warning(
                    "[%s] no player in the page of %s, attempt %s of %s",
                    self.SOURCE.value,
                    url,
                    attempt,
                    PLAYER_ATTEMPTS,
                )
                self._switch_proxy_for_retry()
                await asyncio.sleep(PLAYER_RETRY_PAUSE)
        return None

    async def _say_gone(self, reason: str) -> None:
        """
        Tell the user the video cannot be had, instead of the general error.

        :param reason: Why, for the failure journal.
        """
        await self.delete_processing_message()
        await self._telegram_bot_controller.send_content_not_found_error(
            telegram_id=self._telegram_id,
            reason=reason,
        )

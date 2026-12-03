import logging
from typing import Any, ClassVar, Dict

from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.exceptions import (
    TikTokHiddenFromUsError,
    TikTokYtDlpDownloaderError,
)
from saver_backend.services.downloaders.ydl_source import YtDlpController

# TikTok's answer for a video it does not show to the bot's addresses; tikwm.com
# gave all three such videos checked on 03.12 (114 failures on 26.11-03.12)
HIDDEN_FROM_US = "status code 10231"


class TikTokYdlController(YtDlpController):
    """Asynchronous controller for downloading videos from TikTok through yt-dlp."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.TIKTOK
    DIRECT_URL_DOWNLOAD: ClassVar[bool] = False
    # This path works while tikwm.com is down, so it has to be patient: on the
    # evening of 24.11 TikTok answered «No video formats found» for ordinary
    # videos for an hour and 58 requests failed after one try each.
    RETRIES_ON_ERROR: ClassVar[int] = 2
    DIRECT_FALLBACK: ClassVar[bool] = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # H.264 first, as tikwm.com gives it: TikTok's best file is H.265, and
        # that one does not play on a part of the devices (task 20)
        self._yt_dlp.params["format"] = "b[vcodec^=h264]/b[vcodec^=avc]/b"
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=self._yt_dlp.params["format"],
        )

    async def get_video_info(self, url: str) -> Dict[str, Any] | None:
        """
        Override to raise a specific error for slideshows (which return no info).

        :raises TikTokHiddenFromUsError: TikTok hides the video from the bot's
            addresses. Other proxies and the server got the same answer on
            prod (29.11-01.12), so it is not retried here.
        """
        try:
            info = await super().get_video_info(url)
        except DownloadError as e:
            if HIDDEN_FROM_US in str(e):
                raise TikTokHiddenFromUsError(str(e)) from e
            raise
        if not info:
            raise TikTokYtDlpDownloaderError
        return info

    async def _execute_download(self, info_dict: dict[str, Any]) -> None:
        """
        Execute the download with specific error handling for TikTok.

        Catches TikTokYtDlpDownloaderError which is often caused by slideshows
        and informs the user gracefully.

        :param info_dict: The pre-fetched video information dictionary.
        """
        try:
            await super()._execute_download(info_dict)
        except TikTokYtDlpDownloaderError:
            logging.warning(
                "Could not get info for TikTok URL %s. It might be a slideshow.",
                self._resolution.url,
            )
            if self._message_id:
                await self._telegram_bot_controller.bot.delete_message(
                    chat_id=self._telegram_id,
                    message_id=self._message_id,
                )
            await self._telegram_bot_controller.send_tiktok_error_downloading(
                telegram_id=self._telegram_id,
            )

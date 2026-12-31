from typing import Any, ClassVar

from saver_backend.entities.enums import ProxyType, SourceEnum
from saver_backend.services.downloaders.vk_common import VKAccessMixin
from saver_backend.services.downloaders.ydl_source import YtDlpController

# Some clips come only as plain https files (url144 ... url720) without a width.
# The first choice left nothing of them: «Requested format is not available» on
# 10 clips on prod 17-31.12. They are taken when there is no stream.
VK_CLIPS_FORMAT = (
    "best[protocol!=https][width<=1080]/best[width<=?1080][height<=?1920]/best"
)


class VKClipsYdlController(VKAccessMixin, YtDlpController):
    """Asynchronous controller for downloading videos from VK Clips through yt-dlp."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.VK_CLIPS_YDL
    PROXY_TYPE: ClassVar[ProxyType] = ProxyType.RU
    COOKIES: ClassVar[bool] = False
    # VK's file servers fail for minutes at a time («The downloaded file is
    # empty», HTTP 500: 7 on prod on 24.11); the same video downloads later
    RETRIES_ON_ERROR: ClassVar[int] = 1
    # Prod 07-10.12: «HTTP Error 400» from VK's file servers 20 times. Checked
    # 10.12: for one video 3 of 5 Russian proxies got 400 on every file and
    # manifest, the server's own address and the other proxies got the file.
    # After the proxies the last try goes from the server's address.
    DIRECT_FALLBACK: ClassVar[bool] = True
    DIRECT_URL_DOWNLOAD: ClassVar[bool] = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with custom yt-dlp parameters for VK."""
        super().__init__(*args, **kwargs)

        vk_params = {
            "format": VK_CLIPS_FORMAT,
            "downloader": "aria2c",
            "downloader_args": ["-x", "16", "-s", "16", "-k", "1M"],
        }
        self._yt_dlp.params.update(vk_params)
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=vk_params["format"],
        )

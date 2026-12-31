# ruff: noqa: SLF001
from typing import Any
from unittest.mock import patch

import yt_dlp

from saver_backend.services.downloaders.vk_clips_ydl_source import VKClipsYdlController
from saver_backend.services.downloaders.ydl_source import YtDlpController

# Formats of vkvideo.ru/clip-235374765_456251909 as VK gives them
PLAIN_FILES = [
    {
        "format_id": f"url{height}",
        "url": f"https://vkvd1.okcdn.ru/{height}.mp4",
        "ext": "mp4",
        "height": height,
    }
    for height in (144, 240, 360, 480, 720)
]
STREAMS = [
    {
        "format_id": f"hls-{width}",
        "url": f"https://vkvd1.okcdn.ru/{width}.m3u8",
        "protocol": "m3u8_native",
        "ext": "mp4",
        "width": width,
        "height": width * 16 // 9,
    }
    for width in (360, 720, 1080, 1440)
]


def _picked(formats: list[dict[str, Any]]) -> str:
    def base_init(self: Any) -> None:
        self._yt_dlp = yt_dlp.YoutubeDL({"quiet": True})

    with patch.object(YtDlpController, "__init__", base_init):
        controller: Any = VKClipsYdlController()  # type: ignore[call-arg]
    info = controller._yt_dlp.process_ie_result(
        {"id": "1", "title": "t", "extractor": "vk", "formats": formats},
        download=False,
    )
    return str(info["format_id"])


def test_clip_with_plain_files_only_is_downloaded() -> None:
    """Prod 17-31.12: such clips ended with «Requested format is not available»."""
    assert _picked(PLAIN_FILES) == "url720"


def test_stream_up_to_1080_is_still_the_first_choice() -> None:
    """Clips with streams get the same format as before."""
    assert _picked([*PLAIN_FILES, *STREAMS]) == "hls-1080"

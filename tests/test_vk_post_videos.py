# ruff: noqa: SLF001
from typing import Any
from unittest.mock import patch

import pytest
import yt_dlp

from saver_backend.services.downloaders.vk_api_source import VKAPIController
from saver_backend.services.downloaders.ydl_source import YtDlpController


def _info(video_id: str, height: int) -> dict[str, Any]:
    return {
        "id": video_id,
        "title": video_id,
        "extractor": "vk",
        "extractor_key": "VK",
        "webpage_url": f"https://vk.ru/video{video_id}",
        "formats": [
            {
                "format_id": f"url{height}",
                "url": f"https://vk.example/{height}.mp4",
                "ext": "mp4",
                "width": height * 16 // 9,
                "height": height,
                "vcodec": "avc1",
                "acodec": "mp4a",
            },
        ],
    }


@pytest.mark.anyio
async def test_every_video_of_a_post_gets_its_own_format() -> None:
    """Prod 25.12: after a 480p video the 360p ones of the post were lost."""
    controller = VKAPIController.__new__(VKAPIController)
    controller._selected_format_id = None
    controller._yt_dlp = yt_dlp.YoutubeDL({"format": "best", "quiet": True})
    videos = {"1_1": 480, "1_2": 360, "1_3": 720}

    async def get_video_info(self: Any, url: str) -> dict[str, Any]:
        video_id = url.rsplit("video", 1)[1]
        info: dict[str, Any] = self._yt_dlp.process_ie_result(
            _info(video_id, videos[video_id]),
            download=False,
        )
        return info

    picked = []
    with patch.object(YtDlpController, "get_video_info", get_video_info):
        for video_id in videos:
            await controller._update_yt_dlp_format(f"https://vk.ru/video{video_id}")
            picked.append(controller._selected_format_id)

    assert picked == ["url480", "url360", "url720"]

# ruff: noqa: SLF001
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.services.downloaders.pinterest_ydl_source import (
    PinterestYdlController,
)
from saver_backend.services.downloaders.vk_clips_ydl_source import (
    VKClipsYdlController,
)
from saver_backend.services.downloaders.vk_video_ydl_source import (
    VKVideoYdlController,
)

BAD_REQUEST = DownloadError("ERROR: unable to download video data: HTTP Error 400")


def _controller(cls: type, failures: int) -> Any:
    controller: Any = cls.__new__(cls)
    controller._proxy, *controller._proxies = ["socks5://a:1", "socks5://b:1"]
    controller._selected_format_id = None
    controller._resolution = MagicMock(url="https://vkvideo.ru/video-1_2", metadata={})
    controller.send_video_from_cache = AsyncMock(return_value=False)
    routes: list[str] = []

    async def fetch(_key: str, raise_errors: bool) -> None:
        routes.append(controller._proxy)
        if len(routes) <= failures:
            raise BAD_REQUEST

    def next_proxy() -> None:
        controller._proxy = controller._proxies.pop(0)

    def go_direct() -> None:
        controller._proxy = ""
        controller._proxies = []

    controller._fetch_and_send = fetch
    controller._switch_proxy_for_retry = next_proxy
    controller._switch_to_direct = go_direct
    controller.routes = routes
    return controller


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cls",
    [VKVideoYdlController, VKClipsYdlController, PinterestYdlController],
)
async def test_file_refused_through_proxies_is_taken_from_the_server(cls: type) -> None:
    """
    Refused through two proxies, taken from the server.

    Prod 10.12: VK answered 400 through two proxies; prod 16.12: Pinterest
    answered 403 to 40 pins on the one route it tried.
    """
    controller = _controller(cls, failures=2)

    with patch("saver_backend.services.downloaders.ydl_source.asyncio.sleep"):
        await controller.download_video()

    assert controller.routes == ["socks5://a:1", "socks5://b:1", ""]


@pytest.mark.anyio
async def test_error_is_raised_when_the_server_fails_too() -> None:
    """Three routes at most, then the user gets the error as before."""
    controller = _controller(VKVideoYdlController, failures=3)

    with (
        patch("saver_backend.services.downloaders.ydl_source.asyncio.sleep"),
        pytest.raises(DownloadError),
    ):
        await controller.download_video()

    assert len(controller.routes) == 3

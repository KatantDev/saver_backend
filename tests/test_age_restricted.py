# ruff: noqa: SLF001
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.services.downloaders.facebook_ydl_source import (
    FacebookYdlController,
)
from saver_backend.services.downloaders.ydl_source import YtDlpController
from saver_backend.services.downloaders.youtube_shorts_ydl_source import (
    YouTubeShortsYdlController,
)

FACEBOOK_AGE = DownloadError(
    "ERROR: [facebook] 2438940933597524: This video is age-restricted and requires"
    " authentication. Use --cookies-from-browser or --cookies for the authentication.",
)
YOUTUBE_AGE = DownloadError(
    "ERROR: [youtube] Pl_ACFLwBsU: Sign in to confirm your age."
    " This video may be inappropriate for some users.",
)


def _controller(cls: Any) -> Any:
    controller: Any = cls.__new__(cls)
    controller._proxy = ""
    controller._proxies = []
    controller._routes_ready = True
    controller._base_options = {}
    controller._cookie_fallback = False
    controller._telegram_id = 1
    controller._yt_dlp = MagicMock(params={})
    controller._resolution = MagicMock(url="https://example.com/1")
    controller._telegram_bot_controller = MagicMock()
    controller._telegram_bot_controller.send_age_restricted_error = AsyncMock()
    controller.delete_processing_message = AsyncMock()
    return controller


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cls", "error"),
    [
        (FacebookYdlController, FACEBOOK_AGE),
        (YouTubeShortsYdlController, YOUTUBE_AGE),
    ],
)
async def test_age_restricted_video_is_named(cls: Any, error: DownloadError) -> None:
    """Prod 17-31.12: 47 such requests ended with the general error."""
    controller = _controller(cls)

    with patch.object(YtDlpController, "get_video_info", AsyncMock(side_effect=error)):
        result = await controller.get_video_info("https://example.com/1")

    assert result is None
    controller.delete_processing_message.assert_awaited_once()
    send = controller._telegram_bot_controller.send_age_restricted_error
    send.assert_awaited_once_with(telegram_id=1)


@pytest.mark.anyio
async def test_other_facebook_errors_are_still_retried() -> None:
    """Only the age answer is final; the rest goes to the next route."""
    controller = _controller(FacebookYdlController)
    error = DownloadError("ERROR: [facebook] 1: No video found.")

    with (
        patch.object(YtDlpController, "get_video_info", AsyncMock(side_effect=error)),
        pytest.raises(DownloadError),
    ):
        await controller.get_video_info("https://example.com/1")

    send = controller._telegram_bot_controller.send_age_restricted_error
    send.assert_not_awaited()

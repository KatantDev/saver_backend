# ruff: noqa: SLF001
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.services.downloaders.x_ydl_source import XYdlController
from saver_backend.services.downloaders.ydl_source import YtDlpController

URL = "https://x.com/someone/status/2131246275219923121/video/1"
SUSPENDED = "ERROR: [twitter] 2131246275219923121: Suspended"
PROTECTED = (
    "ERROR: [twitter] 1: You are not authorized to view this protected tweet."
    " Use --cookies-from-browser or --cookies for the authentication."
)
HIDDEN = "ERROR: [twitter] 1: No video could be found in this tweet"


async def _ask(error: str, payload: dict[str, Any] | None) -> Any:
    controller: Any = XYdlController.__new__(XYdlController)
    controller._telegram_id = 1
    controller._inline_query_id = None
    controller._resolution = MagicMock(url=URL)
    controller._telegram_bot_controller = MagicMock()
    controller._telegram_bot_controller.send_content_not_found_error = AsyncMock()
    controller.delete_processing_message = AsyncMock()
    controller._send_fallback_link = AsyncMock()
    controller._fxtwitter_payload = AsyncMock(return_value=payload)
    controller._info_from_fxtwitter = AsyncMock(return_value={"id": "1"})
    base = AsyncMock(side_effect=DownloadError(error))
    with patch.object(YtDlpController, "get_video_info", base):
        controller.result = await controller.get_video_info(URL)
    return controller


@pytest.mark.anyio
@pytest.mark.parametrize("error", [SUSPENDED, PROTECTED])
async def test_closed_tweet_is_answered_private_or_deleted(error: str) -> None:
    """Prod 23-31.12: 15 such tweets got a fixupx link that shows nothing."""
    controller = await _ask(error, None)

    assert controller.result is None
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_awaited_once_with(telegram_id=1)
    controller._send_fallback_link.assert_not_awaited()


@pytest.mark.anyio
async def test_hidden_tweet_still_gets_the_link() -> None:
    """X hides some tweets from guests only: the link may open them later."""
    controller = await _ask(HIDDEN, None)

    controller._send_fallback_link.assert_awaited_once()
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_video_from_fxtwitter_comes_first() -> None:
    """Prod: one «Suspended» tweet of 13 was read from FxTwitter."""
    controller = await _ask(SUSPENDED, {"code": 200})

    assert controller.result == {"id": "1"}

"""A file Telegram accepted is delivered, whatever Telegram calls it."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.types import Message, Video

from saver_backend.services.downloaders.base_source import BaseSourceController
from saver_backend.services.downloaders.schema import VideoDTO
from saver_backend.services.telegram import bot_controller as bot_controller_module
from saver_backend.services.telegram.bot_controller import TelegramBotController

VIDEO = VideoDTO(
    url="https://vm.tiktok.com/x/",
    source_id="1",
    direct_download_url="https://v16m.tiktokcdn-us.com/video.mp4",
    duration=30,
)


def _source(sent: object, inline_query_id: str | None = None) -> Any:
    source = MagicMock()
    source._telegram_id = 1  # noqa: SLF001
    source._message_id = 2  # noqa: SLF001
    source._inline_query_id = inline_query_id  # noqa: SLF001
    bot = source._telegram_bot_controller  # noqa: SLF001
    bot.send_finish_downloading = AsyncMock(return_value=sent)
    source._save_content_to_cache = AsyncMock()  # noqa: SLF001
    source._create_history_entry = AsyncMock()  # noqa: SLF001
    source._send_error_message = AsyncMock()  # noqa: SLF001
    source._answer_inline_query = AsyncMock()  # noqa: SLF001
    return source


@pytest.mark.anyio
async def test_accepted_file_without_video_is_returned_as_a_message() -> None:
    """Prod 23-30.12: «Successfully sent» in the log and an error in the chat."""
    message = MagicMock(spec=Message, video=None, content_type="document")
    controller = MagicMock(language="en")
    controller._send_video_or_upload = AsyncMock(return_value=message)  # noqa: SLF001
    controller._send = AsyncMock()  # noqa: SLF001

    with patch.object(bot_controller_module, "_", lambda text, locale: text):
        result = await TelegramBotController.send_finish_downloading(
            controller,
            video=VIDEO,
            telegram_id=1,
        )

    assert result is message


@pytest.mark.anyio
async def test_accepted_file_brings_no_error_and_no_cache_entry() -> None:
    """The user has the file: no error after it, and history keeps the request."""
    source = _source(MagicMock(spec=Message))

    await BaseSourceController._send_video(source, VIDEO)  # noqa: SLF001

    source._send_error_message.assert_not_awaited()  # noqa: SLF001
    source._save_content_to_cache.assert_not_awaited()  # noqa: SLF001
    source._create_history_entry.assert_awaited_once_with()  # noqa: SLF001
    assert source._message_id is None  # noqa: SLF001


@pytest.mark.anyio
async def test_inline_answer_uses_the_link_not_the_message() -> None:
    """There is no file_id of a video to answer with, the direct link is left."""
    source = _source(MagicMock(spec=Message), inline_query_id="q")

    await BaseSourceController._send_video(source, VIDEO)  # noqa: SLF001

    answer = source._answer_inline_query  # noqa: SLF001
    assert answer.await_args.kwargs["telegram_video"] is None


@pytest.mark.anyio
async def test_sent_video_is_cached_and_a_refusal_is_an_error() -> None:
    """The two usual outcomes stay as they were."""
    sent = _source(MagicMock(spec=Video))
    await BaseSourceController._send_video(sent, VIDEO)  # noqa: SLF001
    sent._save_content_to_cache.assert_awaited_once()  # noqa: SLF001
    sent._send_error_message.assert_not_awaited()  # noqa: SLF001

    refused = _source(None)
    await BaseSourceController._send_video(refused, VIDEO)  # noqa: SLF001
    refused._send_error_message.assert_awaited_once()  # noqa: SLF001
    refused._create_history_entry.assert_not_awaited()  # noqa: SLF001

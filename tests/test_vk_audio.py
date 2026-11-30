# ruff: noqa: SLF001
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from vkbottle import VKAPIError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.downloaders.schema import AudioDTO
from saver_backend.services.downloaders.vk_api_source import VKAPIController

LINK = "https://vk.ru/audio9450_456239069_812e61ea15e67f870b"
TRACK = {
    "id": 456239069,
    "owner_id": 9450,
    "artist": "Дядя Женя",
    "title": "16 человек на сундук мертвеца",
    "duration": 237,
    "url": "https://cs1-2.vkuseraudio.net/s/v1/ac/track.mp3?extra=1",
}


@pytest.mark.parametrize(
    ("url", "code"),
    [
        (LINK, "9450_456239069_812e61ea15e67f870b"),
        ("https://vk.com/audio9450_456239069", "9450_456239069"),
        ("https://m.vk.com/audio-2001_77/", "-2001_77"),
    ],
)
def test_link_to_a_track_is_vk_audio(url: str, code: str) -> None:
    """Alexander 30.11: vk.ru/audio... got «this link is not supported»."""
    resolution = SourceResolver().resolve(url)

    assert resolution.source == SourceEnum.VK_API_YDL
    assert resolution.metadata == {"type": "audio", "code": code}


@pytest.mark.parametrize(
    "url",
    ["https://vk.com/audios9450", "https://vk.com/audio?act=popular"],
)
def test_lists_of_tracks_are_not_taken_for_a_track(url: str) -> None:
    """A user's music page or a chart is not one track."""
    resolution = SourceResolver().resolve(url)

    assert resolution.metadata.get("type") != "audio"


def test_track_carries_performer_and_name() -> None:
    """Telegram shows artist and track; without them the player said «Unknown»."""
    audio = AudioDTO.from_vk_api(audio_data=TRACK, resolution_url=LINK)

    assert audio is not None
    assert audio.artist == "Дядя Женя"
    assert audio.track == "16 человек на сундук мертвеца"
    assert audio.title == "Дядя Женя - 16 человек на сундук мертвеца"
    assert audio.media_url == TRACK["url"]
    assert audio.source_id == "9450_456239069"


def _controller(answer: Any) -> Any:
    controller: Any = VKAPIController.__new__(VKAPIController)
    controller._telegram_id = 1
    controller._message_id = 7
    controller._resolution = MagicMock(
        url=LINK,
        metadata={"type": "audio", "code": "9450_456239069_812e61ea15e67f870b"},
    )
    controller._api = MagicMock()
    if isinstance(answer, Exception):
        controller._api.request = AsyncMock(side_effect=answer)
    else:
        controller._api.request = AsyncMock(return_value=answer)
    controller._telegram_bot_controller = MagicMock()
    bot = controller._telegram_bot_controller
    bot.send_finish_downloading_audio = AsyncMock(return_value=MagicMock())
    bot.send_content_not_found_error = AsyncMock()
    controller.delete_processing_message = AsyncMock()
    controller._send_error_message = AsyncMock()
    controller._process_percent = MagicMock()
    return controller


@pytest.mark.anyio
async def test_track_is_sent_as_audio() -> None:
    """The track goes to the user as an audio file, the progress is removed."""
    controller = _controller({"response": [TRACK]})

    await controller.download_video()

    controller._api.request.assert_awaited_once_with(
        "audio.getById",
        {"audios": "9450_456239069_812e61ea15e67f870b"},
    )
    send = controller._telegram_bot_controller.send_finish_downloading_audio
    send.assert_awaited_once()
    assert send.await_args.kwargs["audio"].artist == "Дядя Женя"
    assert send.await_args.kwargs["message_id"] == 7


@pytest.mark.parametrize(
    "answer",
    [
        {"response": []},
        {"response": [{**TRACK, "url": ""}]},
        VKAPIError[15](error_msg="Access denied", request_params=[]),
    ],
)
@pytest.mark.anyio
async def test_track_without_a_file_is_not_found(answer: Any) -> None:
    """Deleted, closed by the owner or by the rights holder: a clear answer."""
    controller = _controller(answer)

    await controller.download_video()

    bot = controller._telegram_bot_controller
    bot.send_content_not_found_error.assert_awaited_once()
    bot.send_finish_downloading_audio.assert_not_awaited()
    controller._send_error_message.assert_not_awaited()


@pytest.mark.anyio
async def test_track_telegram_refused_is_an_error() -> None:
    """When Telegram did not take the file, the user gets the error."""
    controller = _controller({"response": [TRACK]})
    controller._telegram_bot_controller.send_finish_downloading_audio = AsyncMock(
        return_value=None,
    )

    await controller.download_video()

    controller._send_error_message.assert_awaited_once()

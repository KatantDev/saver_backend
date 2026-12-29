"""Reels Instagram gives the server without sound (licensed music muted)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from saver_backend.services.downloaders import instagram_indown_source as indown
from saver_backend.services.downloaders.instagram_indown_source import (
    InstagramInDownController,
)
from saver_backend.services.downloaders.instagram_ydl_source import has_audio
from saver_backend.services.downloaders.schema import VideoDTO

URL = "https://www.instagram.com/reel/DhbM-cnKLt_/"


def test_formats_all_video_only_have_no_audio() -> None:
    """The server's answer: plain files and DASH video, all acodec none."""
    formats = [
        {"format_id": "0", "acodec": "none"},
        {"format_id": "dash-1v", "acodec": "none", "vcodec": "vp09"},
    ]

    assert not has_audio(formats)


def test_audio_stream_or_unknown_codec_counts_as_sound() -> None:
    """From another country: an audio-only DASH stream, plain files unknown."""
    assert has_audio([{"acodec": "none"}, {"acodec": "mp4a.40.5", "vcodec": "none"}])
    assert has_audio([{"format_id": "1"}])


def _source(guest_items: list[VideoDTO]) -> MagicMock:
    source = MagicMock()
    source._resolution.url = URL  # noqa: SLF001
    source._resolution.metadata = {"type": "reels", "code": "DhbM-cnKLt_"}  # noqa: SLF001
    source._silent_items = None  # noqa: SLF001
    source._extract_source_id.return_value = "DhbM-cnKLt_"  # noqa: SLF001
    source.send_video_from_cache = AsyncMock(return_value=False)
    source._set_proxy_type_from_fsm = AsyncMock()  # noqa: SLF001
    source._is_story = MagicMock(return_value=False)  # noqa: SLF001
    source._is_highlight = MagicMock(return_value=False)  # noqa: SLF001
    source._send_video = AsyncMock()  # noqa: SLF001
    source._send_error_message = AsyncMock()  # noqa: SLF001
    source._send_not_found_message = AsyncMock()  # noqa: SLF001
    for name in ("_try_ydl", "_send_ydl_items", "_send_silent_items"):
        method = getattr(InstagramInDownController, name)
        setattr(source, name, lambda *a, m=method, **kw: m(source, *a, **kw))
    source._report_not_received = (  # noqa: SLF001
        lambda *a: InstagramInDownController._report_not_received(source, *a)  # noqa: SLF001
    )
    controller = MagicMock()
    controller.fetch_media = AsyncMock(return_value=guest_items)
    controller.close = AsyncMock()
    source.ydl_controller = controller
    return source


def _silent_video() -> VideoDTO:
    return VideoDTO(url=URL, source_id="DhbM-cnKLt_", no_audio=True)


@pytest.mark.anyio
async def test_silent_guest_video_waits_for_indown() -> None:
    """indown.io gives the reel with sound: the silent one is not sent."""
    source = _source([_silent_video()])
    source._ask_indown = AsyncMock(return_value="done")  # noqa: SLF001

    with patch.object(
        indown, "InstagramYdlController", return_value=source.ydl_controller
    ):
        await InstagramInDownController.download_video(source)

    source._ask_indown.assert_awaited_once()  # noqa: SLF001
    source._send_video.assert_not_awaited()  # noqa: SLF001
    source._send_error_message.assert_not_awaited()  # noqa: SLF001


@pytest.mark.anyio
async def test_silent_video_is_sent_when_nothing_else_has_it() -> None:
    """No route gives the sound: the user gets the video without it, no error."""
    source = _source([_silent_video()])
    source._ask_indown = AsyncMock(return_value="empty")  # noqa: SLF001
    cookies = MagicMock()
    cookies.exists.return_value = False

    with (
        patch.object(
            indown, "InstagramYdlController", return_value=source.ydl_controller
        ),
        patch.object(indown, "YDL_COOKIES_FILE", cookies),
    ):
        await InstagramInDownController.download_video(source)

    source._send_video.assert_awaited_once()  # noqa: SLF001
    assert source._send_video.await_args.args[0].no_audio  # noqa: SLF001
    source._send_error_message.assert_not_awaited()  # noqa: SLF001
    source._send_not_found_message.assert_not_awaited()  # noqa: SLF001


@pytest.mark.anyio
async def test_video_with_sound_is_sent_at_once() -> None:
    """The usual case: the guest read is sent and indown.io is not asked."""
    source = _source([VideoDTO(url=URL, source_id="DhbM-cnKLt_")])
    source._ask_indown = AsyncMock(return_value="done")  # noqa: SLF001

    with patch.object(
        indown, "InstagramYdlController", return_value=source.ydl_controller
    ):
        await InstagramInDownController.download_video(source)

    source._send_video.assert_awaited_once()  # noqa: SLF001
    source._ask_indown.assert_not_awaited()  # noqa: SLF001

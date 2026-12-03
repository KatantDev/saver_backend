from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.downloaders.soundcloud_ydl_source import (
    SoundCloudYdlController,
)


@pytest.mark.parametrize(
    ("url", "source"),
    [
        ("https://soundcloud.com/samilonemusic/khodafez", SourceEnum.SOUNDCLOUD_YDL),
        ("https://m.soundcloud.com/am_bnt/we-on-go-x?si=1", SourceEnum.SOUNDCLOUD_YDL),
        ("https://soundcloud.com/samilonemusic", SourceEnum.UNSUPPORTED),
        ("https://soundcloud.com/samilonemusic/sets/best", SourceEnum.UNSUPPORTED),
        ("https://soundcloud.com/samilonemusic/likes", SourceEnum.UNSUPPORTED),
        ("https://soundcloud.com/discover/sets/new", SourceEnum.UNSUPPORTED),
    ],
)
def test_only_one_track_is_taken(url: str, source: SourceEnum) -> None:
    """Prod 24.11-03.12: 12 SoundCloud links were answered «not supported»."""
    assert SourceResolver().resolve(url).source == source


def _controller(tmp_path: Path) -> tuple[SoundCloudYdlController, AsyncMock]:
    resolution = SourceResolver().resolve("https://soundcloud.com/am_bnt/we-on-go-x")
    telegram = AsyncMock()
    controller = SoundCloudYdlController(
        resolution=resolution,
        telegram_bot_controller=telegram,
        telegram_id=1,
        user_dao=AsyncMock(),
        history_dao=AsyncMock(),
        cache_dao=AsyncMock(),
        message_id=5,
    )
    return controller, telegram


@pytest.mark.anyio
async def test_track_is_sent_as_m4a_and_the_file_removed(tmp_path: Path) -> None:
    """The HLS stream of AAC is downloaded and sent as an audio file."""
    controller, telegram = _controller(tmp_path)
    track = tmp_path / "2372819939.tok.m4a"
    track.write_bytes(b"aac")
    info = {
        "id": 2372819939,
        "title": "WE ON GO",
        "uploader": "AMBNT",
        "duration": 197.4,
        "requested_downloads": [{"filepath": str(track)}],
    }
    with patch.object(controller._yt_dlp, "extract_info", MagicMock(return_value=info)):  # noqa: SLF001
        await controller.download_video()

    audio = telegram.send_finish_downloading_audio.await_args.kwargs["audio"]
    assert audio.title == "AMBNT - WE ON GO"
    assert (audio.artist, audio.track, audio.duration) == ("AMBNT", "WE ON GO", 197)
    assert audio.quality == "m4a"
    assert not track.exists()
    await controller.close()


@pytest.mark.anyio
async def test_deleted_track_is_said_so(tmp_path: Path) -> None:
    """A gone track gets «private or deleted», not the general error."""
    controller, telegram = _controller(tmp_path)
    error = DownloadError(
        "ERROR: [soundcloud] x: Unable to download JSON metadata: HTTP Error 404",
    )
    with patch.object(controller._yt_dlp, "extract_info", MagicMock(side_effect=error)):  # noqa: SLF001
        await controller.download_video()

    telegram.send_content_not_found_error.assert_awaited_once()
    telegram.send_finish_downloading_audio.assert_not_awaited()
    await controller.close()

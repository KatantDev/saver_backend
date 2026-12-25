# ruff: noqa: SLF001

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from saver_backend.services.downloaders.exceptions import DownloadStoppedError
from saver_backend.services.downloaders.ydl_source import YtDlpController


class _Controller(YtDlpController):
    """The base controller without its network parts."""

    def __init__(self, folder: Path) -> None:
        self._download_directory = folder
        self._download_token = "abcd1234"
        self._bytes_by_file: dict[str, int] = {}
        self._yt_dlp = MagicMock()
        self._process_percent = MagicMock()  # type: ignore[method-assign]


@pytest.mark.anyio
async def test_close_removes_what_a_failed_download_left(tmp_path: Path) -> None:
    """Prod 24.12: the video stream stayed for 72 hours when the audio failed."""
    own = [tmp_path / "x.abcd1234.f137.mp4", tmp_path / "x.abcd1234.webp"]
    other = tmp_path / "x.ffff0000.f137.mp4"
    for path in [*own, other]:
        path.write_bytes(b"x")

    await _Controller(tmp_path).close()

    assert not any(path.exists() for path in own)
    assert other.exists()


@pytest.mark.anyio
async def test_cancelled_download_stops_and_leaves_no_file(tmp_path: Path) -> None:
    """The time limit cancels the task; the thread used to finish the file."""
    controller = _Controller(tmp_path)
    started, closed, finished = (threading.Event() for _ in range(3))
    stopped: list[bool] = []

    def process_info(_info: dict[str, Any]) -> None:
        (tmp_path / "x.abcd1234.mp4.part").write_bytes(b"x")
        started.set()
        closed.wait(5)
        # written after close() has already cleaned the folder
        (tmp_path / "x.abcd1234.mp4").write_bytes(b"x")
        try:
            controller._progress_hook({"status": "downloading"})
        except DownloadStoppedError:
            stopped.append(True)
            raise

    controller._yt_dlp.process_info = process_info
    download = controller._download_in_thread

    def run(info: dict[str, Any]) -> None:
        try:
            download(info)
        finally:
            finished.set()

    controller._download_in_thread = run  # type: ignore[method-assign]
    task = asyncio.create_task(controller._execute_download({"id": "x"}))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await controller.close()
    closed.set()
    await asyncio.to_thread(finished.wait, 5)

    assert stopped == [True]
    assert list(tmp_path.iterdir()) == []

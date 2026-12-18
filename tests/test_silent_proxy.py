import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from saver_backend.services.downloaders import instagram_indown_source as indown
from saver_backend.services.downloaders import vk_common
from saver_backend.services.downloaders.instagram_indown_source import (
    InstagramInDownController,
)
from saver_backend.task_manager import tasks


async def _never(*_: Any, **__: Any) -> Any:
    """A SOCKS proxy that took the connection and never answers."""
    await asyncio.Event().wait()


def _source(routes: list[str]) -> MagicMock:
    source = MagicMock()
    source.BASE_URL = "https://indown.io"
    source._normalize_url.side_effect = lambda u: u  # noqa: SLF001
    source._indown_routes = AsyncMock(return_value=routes)  # noqa: SLF001
    source._get_form_fields = AsyncMock(return_value=["t", "r", "z", "z"])  # noqa: SLF001
    source._ask_page = lambda client, ref, url: InstagramInDownController._ask_page(  # noqa: SLF001
        source, client, ref, url
    )
    source._try_indown = lambda proxy, url, sid: InstagramInDownController._try_indown(  # noqa: SLF001
        source, proxy, url, sid
    )
    source._send_media_result = AsyncMock()  # noqa: SLF001
    source._extract_media_dtos.side_effect = (  # noqa: SLF001
        lambda html, *_: [MagicMock()] if "media" in html else []
    )
    return source


@pytest.mark.anyio
async def test_silent_proxy_moves_to_the_next() -> None:
    """Prod 18.12: 76 requests hung on a silent proxy and filled the worker."""
    source = _source(["socks5://silent", "socks5://fresh"])

    async def init(proxy: str | None) -> None:
        client = MagicMock()
        if proxy == "socks5://silent":
            client.post = AsyncMock(side_effect=_never)
        else:
            client.post = AsyncMock(return_value=MagicMock(text="<media/>"))
        source._client = client  # noqa: SLF001

    source._init_httpx = AsyncMock(side_effect=init)  # noqa: SLF001

    with patch.object(indown, "INDOWN_ASK_DEADLINE", 0.05):
        outcome = await asyncio.wait_for(
            InstagramInDownController._ask_indown(source, "https://i/s/1", "1"),  # noqa: SLF001
            timeout=5,
        )

    assert outcome == "done"
    source._send_media_result.assert_awaited_once()  # noqa: SLF001


@pytest.mark.anyio
async def test_file_through_a_silent_proxy_is_taken_directly(tmp_path: Any) -> None:
    """A file the proxy never starts is downloaded without it."""
    source = MagicMock()
    source._download_directory = tmp_path  # noqa: SLF001
    source._proxy_lost_a_file = False  # noqa: SLF001
    source.USER_AGENT = "test"
    source._client = MagicMock()  # noqa: SLF001
    calls: list[Any] = []

    async def stream(client: Any, url: str, path: Any) -> None:
        calls.append(client)
        if client is source._client:  # noqa: SLF001
            await _never()
        path.write_bytes(b"ok")

    source._stream_to_file = stream  # noqa: SLF001

    with patch.object(indown, "PROXY_FILE_DEADLINE", 0.05):
        await asyncio.wait_for(
            InstagramInDownController._download_file(  # noqa: SLF001
                source, "https://cdn/f.mp4", "f.mp4"
            ),
            timeout=5,
        )

    assert (tmp_path / "f.mp4").read_bytes() == b"ok"
    assert len(calls) == 2
    assert source._proxy_lost_a_file is True  # noqa: SLF001


@pytest.mark.anyio
async def test_vk_sizes_do_not_wait_for_a_silent_proxy() -> None:
    """The size check gives up and the menu is shown as before."""
    info = {
        "duration": 3600,
        "formats": [
            {
                "format_id": "hd",
                "protocol": "https",
                "url": "https://cdn/v",
                "height": 1080,
            }
        ],
    }

    with (
        patch.object(vk_common, "SIZE_CHECK_DEADLINE", 0.05),
        patch.object(vk_common.httpx.AsyncClient, "head", _never),
    ):
        result = await asyncio.wait_for(
            vk_common.fill_plain_file_sizes(info, "socks5://silent"), timeout=5
        )

    assert "filesize" not in result["formats"][0]


def test_tasks_have_a_deadline() -> None:
    """A hung task gives its place in the worker back."""
    assert tasks.save_video.labels["timeout"] == tasks.SAVE_VIDEO_DEADLINE
    assert tasks.get_video_info.labels["timeout"] == tasks.VIDEO_INFO_DEADLINE

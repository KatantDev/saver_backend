# ruff: noqa: SLF001
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.services.consts import MAX_FILE_SIZE_BYTES
from saver_backend.services.downloaders.youtube_video_ydl_source import (
    MAX_PROXY_SWITCHES,
    YouTubeVideoYdlController,
    is_bot_check,
    is_embed_refusal,
    proxy_key,
)

BOT_CHECK = DownloadError(
    "ERROR: [youtube] RpT8-vgzkS0: Sign in to confirm you’re not a bot.",
)
CLAIMED = DownloadError(
    "ERROR: [youtube] LR5Q8vgnk6M: Video unavailable. It was blocked due to "
    "the claimed content by WMG.",
)
MB = 1024 * 1024


def _controller(proxies: list[str], blocked: dict[str, float] | None = None) -> Any:
    controller: Any = YouTubeVideoYdlController.__new__(YouTubeVideoYdlController)
    controller._proxy, *controller._proxies = proxies or [None]
    controller._yt_dlp = MagicMock(params={})
    controller._telegram_bot_controller = MagicMock()
    controller._telegram_bot_controller.get_fsm_data = AsyncMock(
        return_value=blocked or {},
    )
    controller._telegram_bot_controller.update_fsm_data = AsyncMock()

    def set_proxy() -> None:
        controller._proxy = controller._proxies.pop(0)

    def go_direct() -> None:
        controller._proxy = ""
        controller._proxies = []

    controller._set_proxy = set_proxy
    controller._switch_to_direct = go_direct
    return controller


def test_bot_check_is_recognised() -> None:
    """The answer YouTube gives through a flagged address."""
    assert is_bot_check(BOT_CHECK)
    assert not is_bot_check(DownloadError("HTTP Error 403: Forbidden"))


@pytest.mark.anyio
async def test_flagged_proxy_is_remembered_without_its_address() -> None:
    """Prod 23.11: 4 of 12 proxies got the bot check for every video."""
    controller = _controller(["socks5://u:p@1.1.1.1:1", "socks5://u:p@2.2.2.2:1"])

    await controller._note_bot_check(BOT_CHECK)

    call = controller._telegram_bot_controller.update_fsm_data.await_args
    ((key, until),) = call.kwargs["data"].items()
    assert key == proxy_key("socks5://u:p@1.1.1.1:1")
    assert "1.1.1.1" not in key
    assert until > time.time()


@pytest.mark.anyio
async def test_other_errors_do_not_flag_the_proxy() -> None:
    """A 403 on one video says nothing about the proxy as a whole."""
    controller = _controller(["socks5://u:p@1.1.1.1:1"])

    await controller._note_bot_check(DownloadError("HTTP Error 403: Forbidden"))

    controller._telegram_bot_controller.update_fsm_data.assert_not_awaited()


@pytest.mark.anyio
async def test_request_starts_from_a_proxy_that_is_not_flagged() -> None:
    """Flagged proxies are tried last, not left out (prod 15.12)."""
    a, b, c = "socks5://a:1", "socks5://b:1", "socks5://c:1"
    future = time.time() + 600
    controller = _controller([a, b, c], {proxy_key(a): future, proxy_key(c): future})

    await controller._prepare_routes()

    assert controller._proxy == b
    assert controller._proxies == [a, c]


@pytest.mark.anyio
async def test_old_flags_are_forgotten() -> None:
    """A proxy is tried again once its pause is over."""
    a, b = "socks5://a:1", "socks5://b:1"
    controller = _controller([a, b], {proxy_key(a): time.time() - 1})

    await controller._prepare_routes()

    assert controller._proxy == a
    assert controller._proxies == [b]


@pytest.mark.anyio
async def test_all_proxies_flagged_are_still_tried() -> None:
    """Prod 15.12: a flagged proxy often gives the next video."""
    a, b = "socks5://a:1", "socks5://b:1"
    future = time.time() + 600
    controller = _controller([a, b], {proxy_key(a): future, proxy_key(b): future})

    await controller._prepare_routes()

    assert controller._proxy == a
    assert controller._proxies == [b]


def test_routes_go_through_two_proxies_then_the_server() -> None:
    """A request tries a few proxies, then the server, then stops."""
    controller = _controller([f"socks5://p{n}:1" for n in range(6)])

    steps = []
    while controller._next_route():
        steps.append(controller._proxy)

    assert steps == ["socks5://p1:1", "socks5://p2:1", ""]
    assert len(steps) == MAX_PROXY_SWITCHES + 1
    assert controller._next_route() is False


def test_bot_check_goes_through_every_proxy_then_the_server() -> None:
    """Prod 15.12: a video opened on 3-4 of 13 routes, so all are tried."""
    controller = _controller([f"socks5://p{n}:1" for n in range(6)])

    steps = []
    while controller._next_route(bot_check=True):
        steps.append(controller._proxy)

    assert steps == [f"socks5://p{n}:1" for n in range(1, 6)] + [""]


def test_proxies_skipped_for_the_server_are_tried_when_it_must_sign_in() -> None:
    """Prod 23-25.12: 80 of 80 claimed videos stopped after the server."""
    controller = _controller([f"socks5://p{n}:1" for n in range(5)])

    assert controller._next_route(bot_check=True)
    assert controller._proxy == "socks5://p1:1"
    assert controller._retry_from_server(CLAIMED)
    assert controller._proxy == ""
    assert controller._next_route(bot_check=True)
    assert controller._proxy == "socks5://p2:1"
    # the server is not asked again before the last proxy
    assert controller._retry_from_server(CLAIMED)
    assert controller._proxy == "socks5://p3:1"
    assert controller._next_route(bot_check=True)
    assert controller._proxy == "socks5://p4:1"
    assert controller._next_route(bot_check=True)
    assert controller._proxy == ""
    assert controller._next_route(bot_check=True) is False


def test_refusal_on_the_last_proxy_ends_at_the_server() -> None:
    """The routes end: no proxy is tried twice."""
    controller = _controller(["socks5://a:1", "socks5://b:1"])

    assert controller._retry_from_server(CLAIMED)
    assert controller._next_route(bot_check=True)
    assert controller._proxy == "socks5://b:1"
    assert controller._retry_from_server(CLAIMED)
    assert controller._proxy == ""
    assert controller._next_route(bot_check=True) is False
    assert controller._retry_from_server(CLAIMED) is False


def test_skipped_proxies_are_for_the_sign_in_answer_only() -> None:
    """The server answers something else: that answer is the final one."""
    controller = _controller(["socks5://a:1", "socks5://b:1"])

    assert controller._retry_from_server(CLAIMED)
    assert controller._next_route() is False
    assert controller._proxy == ""


def test_rights_holder_embed_refusal_is_recognised() -> None:
    """Prod 25.12: a short of LaLiga plays on YouTube but not when embedded."""
    assert is_embed_refusal(
        DownloadError(
            "ERROR: [youtube] ZFMh3IjzdQU: Video unavailable. This video contains"
            " content from LaLiga, who has blocked it from display on this website"
            " or application Watch on YouTube",
        ),
    )
    assert not is_embed_refusal(CLAIMED)


def test_menu_size_counts_the_audio_and_original_track_wins() -> None:
    """The file sent is video plus audio; the levelled «-drc» track is not used."""
    controller = _controller(["socks5://a:1"])
    info = {
        "formats": [
            {
                "format_id": "137",
                "vcodec": "avc1.640028",
                "acodec": "none",
                "video_ext": "mp4",
                "filesize": 1900 * MB,
            },
            {
                "format_id": "140-drc",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "video_ext": "none",
                "audio_ext": "m4a",
                "abr": 129.5,
                "filesize": 140 * MB,
            },
            {
                "format_id": "140",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "video_ext": "none",
                "audio_ext": "m4a",
                "abr": 129.5,
                "filesize": 140 * MB,
            },
        ],
    }

    edited = controller._edit_format_info_dict(info)

    merged = edited["formats"][0]
    assert merged["format_id"] == "137+140"
    assert merged["filesize"] == 2040 * MB
    assert merged["filesize"] > MAX_FILE_SIZE_BYTES


def test_limit_is_telegrams_two_gigabytes() -> None:
    """Prod 21-23.11: 93 files between 2 and 3 GB got FILE_PARTS_INVALID."""
    assert MAX_FILE_SIZE_BYTES < 2000 * MB


@pytest.mark.anyio
@pytest.mark.parametrize("shorts", [False, True])
async def test_silent_file_server_is_given_up_on_sooner(shorts: bool) -> None:
    """Prod 02.12: a short waited 10 x 20 s on each of three routes, 15 minutes."""
    from saver_backend.entities.enums import SourceEnum
    from saver_backend.entities.resolution import Resolution
    from saver_backend.services.downloaders.youtube_shorts_ydl_source import (
        YouTubeShortsYdlController,
    )

    cls = YouTubeShortsYdlController if shorts else YouTubeVideoYdlController
    controller = cls(
        resolution=Resolution(
            source=SourceEnum.YOUTUBE_VIDEO_YDL,
            url="https://youtu.be/RpT8-vgzkS0",
            metadata={"code": "RpT8-vgzkS0", "type": "short"},
        ),
        telegram_bot_controller=MagicMock(),
        telegram_id=1,
        user_dao=AsyncMock(),
        history_dao=AsyncMock(),
        cache_dao=AsyncMock(),
        message_id=1,
    )
    controller._switch_to_direct()
    params = controller._yt_dlp.params
    assert params["retries"] == 3
    assert params["fragment_retries"] == 3
    assert params["socket_timeout"] == 15
    await controller.close()


@pytest.mark.anyio
async def test_short_with_bot_check_is_taken_from_a_russian_proxy() -> None:
    """Prod 15.12: a short refused on the proxies and the server opened on ru4."""
    from unittest.mock import patch

    from saver_backend.services.downloaders.ydl_source import YtDlpController
    from saver_backend.services.downloaders.youtube_shorts_ydl_source import (
        YouTubeShortsYdlController,
    )

    cls = YouTubeShortsYdlController
    controller: Any = cls.__new__(cls)
    controller._proxy, *controller._proxies = ["socks5://p0:1", "socks5://p1:1"]
    controller._yt_dlp = MagicMock(params={})
    controller._base_options = {}
    controller._telegram_bot_controller = MagicMock(
        get_fsm_data=AsyncMock(return_value={}),
        update_fsm_data=AsyncMock(),
    )

    def set_proxy() -> None:
        controller._proxy = controller._proxies.pop(0)

    def go_direct() -> None:
        controller._proxy = ""
        controller._proxies = []

    def go_ru() -> None:
        controller._proxy, *controller._proxies = ["socks5://ru0:1", "socks5://ru4:1"]
        controller._last_resort_route = True

    controller._set_proxy = set_proxy
    controller._switch_to_direct = go_direct
    controller._switch_to_ru = go_ru
    routes: list[str] = []

    async def info(_self: Any, _url: str) -> dict[str, Any]:
        routes.append(controller._proxy)
        if controller._proxy != "socks5://ru4:1":
            raise BOT_CHECK
        return {"id": "ccuIXRjsK2s"}

    with (
        patch.object(YtDlpController, "get_video_info", info),
        patch(
            "saver_backend.services.downloaders.youtube_video_ydl_source"
            ".settings.proxies_ru",
            ["socks5://ru0:1", "socks5://ru4:1"],
        ),
    ):
        result = await controller.get_video_info("https://youtube.com/shorts/x")

    assert result == {"id": "ccuIXRjsK2s"}
    assert routes == [
        "socks5://p0:1",
        "socks5://p1:1",
        "",
        "socks5://ru0:1",
        "socks5://ru4:1",
    ]

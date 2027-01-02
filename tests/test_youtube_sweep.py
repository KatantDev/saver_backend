# ruff: noqa: SLF001
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yt_dlp
from yt_dlp.utils import DownloadError

from saver_backend.services.downloaders import ydl_source
from saver_backend.services.downloaders.schema import VideoDTO, is_live_stream
from saver_backend.services.downloaders.tiktok_ydl_source import TikTokYdlController
from saver_backend.services.downloaders.ydl_source import (
    MAX_CONNECTION_RETRIES,
    YtDlpController,
    is_connection_failure,
)
from saver_backend.services.downloaders.youtube_shorts_ydl_source import (
    YouTubeShortsYdlController,
)
from saver_backend.services.downloaders.youtube_video_ydl_source import (
    YOUTUBE_PLAYER_CLIENTS,
    YouTubeVideoYdlController,
    download_format_chain,
    is_age_restricted,
    is_bot_check,
    is_gone,
    is_region_blocked,
    is_region_refusal,
)

GEO = DownloadError(
    "ERROR: [youtube] afedl8HylCY: The uploader has not made this video "
    "available in your country",
)
CLAIMED = DownloadError(
    "ERROR: [youtube] LR5Q8vgnk6M: Video unavailable. It was blocked due to "
    "the claimed content by WMG.",
)
AGE = DownloadError(
    "ERROR: [youtube] x: Sign in to confirm your age. This video may be "
    "inappropriate for some users.",
)
PRIVATE = DownloadError(
    "ERROR: [youtube] x: Private video. Sign in if you've been granted access",
)
TIMEOUT = DownloadError(
    "ERROR: [vk] x: Unable to download webpage: SocksHTTPSConnectionPool: "
    "Read timed out. (read timeout=20.0)",
)
TLS_EOF = DownloadError(
    "ERROR: [youtube] x: Unable to download API page: [SSL: "
    "UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1081)",
)


def _video(height: int, format_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "format_id": format_id,
        "ext": "mp4",
        "vcodec": "avc1.640028",
        "acodec": "none",
        "height": height,
        "width": height * 16 // 9,
        "protocol": "https",
        "url": f"https://v/{format_id}",
        **extra,
    }


def _audio(format_id: str) -> dict[str, Any]:
    return {
        "format_id": format_id,
        "ext": "m4a",
        "vcodec": "none",
        "acodec": "mp4a.40.2",
        "abr": 128,
        "protocol": "https",
        "url": f"https://a/{format_id}",
    }


def _combined(height: int, format_id: str) -> dict[str, Any]:
    return {
        "format_id": format_id,
        "ext": "mp4",
        "vcodec": "avc1.640028",
        "acodec": "mp4a.40.2",
        "height": height,
        "width": height * 16 // 9,
        "protocol": "m3u8_native",
        "url": f"https://c/{format_id}",
    }


def _picked(spec: str, formats: list[dict[str, Any]]) -> list[str]:
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        selector = ydl.build_format_selector(spec)
        chosen = list(
            selector({"formats": formats, "incomplete_formats": False}),
        )
    return [chosen[0]["format_id"]] if chosen else []


# yt-dlp sorts formats from worst to best: the original audio track is last
DEFAULT_CLIENT = [
    _audio("140-1"),
    _audio("140-0"),
    _video(360, "134"),
    _video(720, "136"),
    _video(1080, "137"),
]
EMBEDDED_CLIENT = [_combined(360, "93"), _combined(720, "95"), _combined(1080, "96")]
DUBBED_EMBEDDED = [_combined(720, "95-0"), _combined(1080, "96-0")]


def test_picked_quality_is_downloaded_as_is_when_it_is_there() -> None:
    """Nothing changes for the usual case."""
    assert _picked(download_format_chain("137+140-0"), DEFAULT_CLIENT) == ["137+140-0"]


def test_other_audio_id_does_not_fail_the_download() -> None:
    """«133+140-18»: the suffix of a dubbed video differs between requests."""
    formats = [_audio("140"), _video(1080, "137")]
    assert _picked(download_format_chain("137+140-18"), formats) == ["137+140"]


def test_same_quality_is_found_in_the_other_client() -> None:
    """Prod 23.11: after a 403 the retry had only combined files (66 failures)."""
    assert _picked(download_format_chain("137+140-0"), EMBEDDED_CLIENT) == ["96"]
    assert _picked(download_format_chain("136+140"), DUBBED_EMBEDDED) == ["95-0"]


def test_menu_of_the_other_client_downloads_through_the_default_one() -> None:
    """A menu built from combined files («96», «95-0») and a default download."""
    assert _picked(download_format_chain("96"), DEFAULT_CLIENT) == ["137+140-0"]
    assert _picked(download_format_chain("95-0"), DEFAULT_CLIENT) == ["136+140-0"]
    assert _picked(download_format_chain("96"), EMBEDDED_CLIENT) == ["96"]


def test_last_resort_does_not_go_above_the_picked_quality() -> None:
    """Without the picked picture the closest lower H.264 one is taken."""
    formats = [_audio("140"), _video(360, "134"), _video(1080, "137")]
    assert _picked(download_format_chain("136+140"), formats) == ["134+140"]


def test_unknown_ids_are_left_alone() -> None:
    """Formats outside the table keep the old behaviour."""
    assert download_format_chain("399+251") == "399+251"
    assert download_format_chain("18") == "18"


def test_refusals_are_told_apart() -> None:
    """Country, age, gone and bot check lead to different actions."""
    assert is_region_refusal(GEO)
    assert is_region_refusal(CLAIMED)
    assert not is_region_refusal(AGE)
    assert is_gone(CLAIMED)
    assert is_gone(PRIVATE)
    assert not is_gone(GEO)
    assert not is_gone(
        DownloadError(
            "Video unavailable. This content isn't available, try again later"
        ),
    )
    assert is_age_restricted(AGE)
    assert not is_bot_check(AGE)
    assert is_bot_check(DownloadError("Sign in to confirm you’re not a bot"))


def _youtube(cls: Any, proxy: str | None) -> Any:
    controller: Any = cls.__new__(cls)
    controller._proxy = proxy
    controller._proxies = []
    controller._selected_format_id = None
    controller._routes_ready = True
    controller._cookie_fallback = False
    controller._base_options = {}
    controller._connection_retries = 0
    controller._telegram_id = 1
    controller._resolution = MagicMock(url="https://youtu.be/afedl8HylCY")
    controller._telegram_bot_controller = MagicMock()
    controller._telegram_bot_controller.send_content_not_found_error = AsyncMock()
    controller._telegram_bot_controller.send_age_restricted_error = AsyncMock()
    controller._telegram_bot_controller.update_fsm_data = AsyncMock()
    controller.delete_processing_message = AsyncMock()
    controller._yt_dlp = MagicMock(params={})
    controller._download_directory = Path("/tmp")  # noqa: S108
    controller._download_token = "t"

    def go_direct() -> None:
        controller._proxy = ""

    controller._switch_to_direct = go_direct
    return controller


@pytest.mark.anyio
async def test_country_block_through_a_proxy_is_retried_from_the_server() -> None:
    """A video blocked for the proxy's country opens from the server."""
    controller = _youtube(YouTubeVideoYdlController, "socks5://ru")
    info = {"id": "afedl8HylCY", "ext": "mp4", "formats": []}
    controller._yt_dlp.extract_info = MagicMock(side_effect=[GEO, info])

    result = await controller.get_video_info("https://youtu.be/afedl8HylCY")

    assert result == info
    assert controller._proxy == ""
    controller._telegram_bot_controller.update_fsm_data.assert_not_awaited()


@pytest.mark.anyio
async def test_private_video_is_answered_private_or_deleted() -> None:
    """A closed video gets its own answer instead of the general error."""
    controller = _youtube(YouTubeVideoYdlController, "")
    controller._yt_dlp.extract_info = MagicMock(side_effect=PRIVATE)

    result = await controller.get_video_info("https://youtu.be/x")

    assert result is None
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_awaited_once()


@pytest.mark.anyio
async def test_age_restricted_video_is_named_and_flags_no_proxy() -> None:
    """Without cookies the user is told why; the proxy is not marked as flagged."""
    controller = _youtube(YouTubeVideoYdlController, "socks5://nl")
    controller._yt_dlp.extract_info = MagicMock(side_effect=AGE)

    with patch.object(controller, "_has_cookie_files", return_value=False):
        result = await controller.get_video_info("https://youtu.be/x")

    assert result is None
    controller._telegram_bot_controller.send_age_restricted_error.assert_awaited_once()
    controller._telegram_bot_controller.update_fsm_data.assert_not_awaited()
    assert controller._yt_dlp.extract_info.call_count == 1


@pytest.mark.anyio
async def test_short_blocked_for_the_proxy_is_retried_from_the_server() -> None:
    """Prod: 6 of 8 shorts answered «not found» opened from the server."""
    controller = _youtube(YouTubeShortsYdlController, "socks5://ru")
    info = {"id": "LR5Q8vgnk6M", "ext": "mp4", "formats": []}
    base = AsyncMock(side_effect=[CLAIMED, info])

    with patch.object(YtDlpController, "get_video_info", base):
        result = await controller.get_video_info("https://youtube.com/shorts/x")

    assert result == info
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_short_claimed_everywhere_is_a_region_block() -> None:
    """Blocked from the server too: the rights holder, not «private or deleted»."""
    controller = _youtube(YouTubeShortsYdlController, "socks5://ru")
    controller._telegram_bot_controller.send_region_blocked_error = AsyncMock()
    base = AsyncMock(side_effect=[CLAIMED, CLAIMED])

    with patch.object(YtDlpController, "get_video_info", base):
        result = await controller.get_video_info("https://youtube.com/shorts/x")

    assert result is None
    assert base.await_count == 2
    controller._telegram_bot_controller.send_region_blocked_error.assert_awaited_once()
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_not_awaited()


@pytest.mark.parametrize("cls", [YouTubeVideoYdlController, YouTubeShortsYdlController])
@pytest.mark.parametrize("selected", ["137+140-0", None])
def test_client_is_kept_on_download_retries(cls: Any, selected: str | None) -> None:
    """Another client has other format ids: shorts failed on the second attempt."""
    controller = _youtube(cls, "socks5://a")
    controller._proxies = ["socks5://b"]
    controller._set_proxy = MagicMock()
    controller._next_player_client = MagicMock()
    controller._selected_format_id = selected

    controller._switch_proxy_for_retry()

    controller._set_proxy.assert_called_once()
    controller._next_player_client.assert_not_called()


NOT_AVAILABLE = DownloadError(
    "ERROR: [youtube] 1V_jkAt7LXo: This video is not available"
)


def test_plain_unavailable_is_a_country_block_not_a_removed_video() -> None:
    """24-25.11: 20 public videos were answered «private or deleted»."""
    assert is_region_blocked(NOT_AVAILABLE)
    assert is_region_blocked(GEO)
    assert not is_gone(NOT_AVAILABLE)
    assert is_region_blocked(CLAIMED)
    assert not is_region_blocked(PRIVATE)
    assert not is_region_blocked(AGE)


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", [NOT_AVAILABLE, GEO, CLAIMED])
async def test_video_closed_for_our_countries_gets_its_own_answer(
    refusal: DownloadError,
) -> None:
    """Refused from the server too: the user is told why, once, without retries."""
    controller = _youtube(YouTubeVideoYdlController, "")
    controller._telegram_bot_controller.send_region_blocked_error = AsyncMock()
    controller._yt_dlp.extract_info = MagicMock(side_effect=refusal)

    result = await controller.get_video_info("https://youtu.be/1V_jkAt7LXo")

    assert result is None
    assert controller._yt_dlp.extract_info.call_count == 1
    controller._telegram_bot_controller.send_region_blocked_error.assert_awaited_once()
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_short_closed_for_our_countries_gets_its_own_answer() -> None:
    """The same for shorts, after the try from the server."""
    controller = _youtube(YouTubeShortsYdlController, "socks5://ru")
    controller._telegram_bot_controller.send_region_blocked_error = AsyncMock()
    base = AsyncMock(side_effect=[NOT_AVAILABLE, NOT_AVAILABLE])

    with patch.object(YtDlpController, "get_video_info", base):
        result = await controller.get_video_info("https://youtube.com/shorts/x")

    assert result is None
    assert base.await_count == 2
    controller._telegram_bot_controller.send_region_blocked_error.assert_awaited_once()


def test_tiktok_fallback_tries_other_routes() -> None:
    """The path used while tikwm is down does not give up after one try."""
    assert TikTokYdlController.RETRIES_ON_ERROR == 2
    assert TikTokYdlController.DIRECT_FALLBACK is True


def test_finished_broadcast_is_not_live() -> None:
    """«post_live»: the stream is over and its recording downloads."""
    assert not is_live_stream({"live_status": "post_live"})
    assert is_live_stream({"live_status": "is_live"})
    assert is_live_stream({"live_status": "is_upcoming"})


def test_label_is_dropped_when_the_file_came_under_another_id() -> None:
    """No empty «[]» in the caption after a fallback format."""
    video = VideoDTO(source_id="1", url="https://youtu.be/x", title="clip")
    video.quality = "137+140-0"
    with patch.object(
        VideoDTO,
        "unique_formats",
        new_callable=lambda: property(lambda _self: {"1080p": []}),
    ):
        assert "[]" not in video.title_html


class _Plain(YtDlpController):
    async def close(self) -> None:
        return None


def _plain(proxies: list[str]) -> Any:
    controller: Any = _Plain.__new__(_Plain)
    controller._proxy, *controller._proxies = proxies
    controller._connection_retries = 0
    controller._selected_format_id = None
    controller._download_directory = MagicMock()
    controller._download_token = "t"
    controller._yt_dlp = MagicMock(params={})

    def set_proxy() -> None:
        controller._proxy = controller._proxies.pop(0)

    controller._set_proxy = set_proxy
    return controller


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [TIMEOUT, TLS_EOF])
async def test_dead_proxy_is_replaced_at_the_menu_stage(
    failure: DownloadError,
) -> None:
    """A timeout through one proxy no longer ends the request (45 in 3 days)."""
    controller = _plain(["socks5://dead", "socks5://ok"])
    info = {"id": "1", "ext": "mp4", "formats": []}
    controller._yt_dlp.extract_info = MagicMock(side_effect=[failure, info])

    with patch.object(ydl_source.VideoDTO, "from_yt_dlp", return_value=MagicMock()):
        result = await controller.get_video_info("https://vk.com/video1_1")

    assert result == info
    assert controller._proxy == "socks5://ok"


@pytest.mark.anyio
async def test_timeouts_are_retried_a_limited_number_of_times() -> None:
    """After the allowed switches the timeout is passed on."""
    proxies = [f"socks5://p{n}" for n in range(6)]
    controller = _plain(proxies)
    controller._yt_dlp.extract_info = MagicMock(side_effect=TIMEOUT)

    with pytest.raises(DownloadError):
        await controller.get_video_info("https://vk.com/video1_1")

    assert controller._yt_dlp.extract_info.call_count == MAX_CONNECTION_RETRIES + 1
    assert is_connection_failure(TIMEOUT)
    assert is_connection_failure(TLS_EOF)
    assert not is_connection_failure(GEO)


@pytest.mark.anyio
@pytest.mark.parametrize("cls", [YouTubeVideoYdlController, YouTubeShortsYdlController])
async def test_youtube_broken_handshake_goes_to_the_next_proxy(cls: Any) -> None:
    """Prod 31.12-02.01: 9 menus ended on the proxy that broke TLS."""
    controller = _youtube(cls, proxy="socks5://a")
    controller._proxies = ["socks5://b"]

    def set_proxy() -> None:
        controller._proxy = controller._proxies.pop(0)

    controller._set_proxy = set_proxy
    info = {"id": "x", "ext": "mp4", "formats": []}
    controller._yt_dlp.extract_info = MagicMock(side_effect=[TLS_EOF, info])

    with patch.object(ydl_source.VideoDTO, "from_yt_dlp", return_value=MagicMock()):
        result = await controller.get_video_info("https://youtu.be/x")

    assert result is not None
    assert controller._proxy == "socks5://b"


@pytest.mark.anyio
async def test_cookie_fallback_keeps_the_default_client() -> None:
    """
    The cookies go with the default client, not mweb.

    Prod 04.12 07:14-07:44: all proxies flagged, the server got the bot check,
    the cookies went with mweb, which gets one 360p file, and the picked
    quality was «Requested format is not available» on every route.
    """
    controller = _youtube(YouTubeVideoYdlController, "")
    controller._yt_dlp = MagicMock(
        params={"proxy": "", "extractor_args": {"youtube": {"player_client": ["x"]}}},
    )
    controller._yt_dlp.extract_info = MagicMock(
        side_effect=DownloadError("Sign in to confirm you’re not a bot"),
    )
    retried = MagicMock(params={})
    info = {"id": "afedl8HylCY", "ext": "mp4", "formats": []}
    retried.extract_info = MagicMock(return_value=info)
    created: list[dict[str, Any]] = []

    def create(params: dict[str, Any]) -> Any:
        created.append(params)
        retried.params = params
        return retried

    controller._create_yt_dlp = create
    controller._set_cookies = MagicMock()

    with patch.object(VideoDTO, "from_yt_dlp", return_value=MagicMock()):
        result = await controller.get_video_info("https://youtu.be/afedl8HylCY")

    assert result == info
    clients = created[0]["extractor_args"]["youtube"]["player_client"]
    assert clients == list(YOUTUBE_PLAYER_CLIENTS[0])
    assert "mweb" not in clients
    controller._set_cookies.assert_called_once_with(force_set=True)


def _bot_check_then(controller: Any, answers: list[Any]) -> list[dict[str, Any]]:
    """Each new yt-dlp session gives the next answer; the params are kept."""
    # yt-dlp keeps the options dict it was given: the cookie file set on the
    # base options is in the session params too
    params = {"proxy": "", "extractor_args": {"youtube": {"player_client": ["x"]}}}
    controller._base_options = params
    controller._yt_dlp = MagicMock(params=params)
    controller._yt_dlp.extract_info = MagicMock(
        side_effect=DownloadError("Sign in to confirm you’re not a bot"),
    )
    created: list[dict[str, Any]] = []

    def create(params: dict[str, Any]) -> Any:
        created.append(dict(params))
        session = MagicMock(params=params)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            session.extract_info = MagicMock(side_effect=answer)
        else:
            session.extract_info = MagicMock(return_value=answer)
        return session

    controller._create_yt_dlp = create

    def set_cookies(force_set: bool = False) -> None:
        controller._base_options["cookiefile"] = "/cookies/cookies2.txt"

    controller._set_cookies = set_cookies
    return created


@pytest.mark.anyio
async def test_bot_check_with_the_cookies_goes_to_the_russian_proxies() -> None:
    """
    After the server with the cookies the info goes through a Russian proxy.

    Prod 05-07.12: 613 videos failed with the bot check on the proxies, the
    server and the cookies, the Russian proxies were never tried for the info.
    """
    controller = _youtube(YouTubeVideoYdlController, "")
    info = {"id": "afedl8HylCY", "ext": "mp4", "formats": []}
    created = _bot_check_then(
        controller,
        [DownloadError("Sign in to confirm you’re not a bot"), info],
    )

    with (
        patch.object(
            ydl_source.settings, "proxies_ru", ["socks5://ru-a", "socks5://ru-b"]
        ),
        patch.object(VideoDTO, "from_yt_dlp", return_value=MagicMock()),
    ):
        result = await controller.get_video_info("https://youtu.be/afedl8HylCY")

    assert result == info
    assert len(created) == 2
    assert created[0]["cookiefile"] == "/cookies/cookies2.txt"
    assert created[1]["proxy"] in ("socks5://ru-a", "socks5://ru-b")
    assert "cookiefile" not in created[1]
    assert "cookiefile" not in controller._base_options
    assert controller._last_resort_route


@pytest.mark.anyio
async def test_bot_check_on_a_russian_proxy_takes_the_next_one() -> None:
    """A Russian proxy with the bot check hands the request to the next one."""
    controller = _youtube(YouTubeVideoYdlController, "")
    info = {"id": "afedl8HylCY", "ext": "mp4", "formats": []}
    bot = DownloadError("Sign in to confirm you’re not a bot")
    created = _bot_check_then(controller, [bot, bot, info])

    with (
        patch.object(
            ydl_source.settings, "proxies_ru", ["socks5://ru-a", "socks5://ru-b"]
        ),
        patch.object(VideoDTO, "from_yt_dlp", return_value=MagicMock()),
    ):
        result = await controller.get_video_info("https://youtu.be/afedl8HylCY")

    assert result == info
    assert {created[1]["proxy"], created[2]["proxy"]} == {
        "socks5://ru-a",
        "socks5://ru-b",
    }


@pytest.mark.anyio
async def test_bot_check_everywhere_ends_with_the_error() -> None:
    """When every Russian proxy asks to sign in too, the error goes on as before."""
    controller = _youtube(YouTubeVideoYdlController, "")
    bot = DownloadError("Sign in to confirm you’re not a bot")
    _bot_check_then(controller, [bot, bot, bot])

    with (
        patch.object(
            ydl_source.settings, "proxies_ru", ["socks5://ru-a", "socks5://ru-b"]
        ),
        patch.object(VideoDTO, "from_yt_dlp", return_value=MagicMock()),
        pytest.raises(DownloadError),
    ):
        await controller.get_video_info("https://youtu.be/afedl8HylCY")


@pytest.mark.anyio
async def test_age_check_does_not_go_to_the_russian_proxies() -> None:
    """«Sign in to confirm your age» is about the video, not the address."""
    controller = _youtube(YouTubeVideoYdlController, "")
    controller._cookie_fallback = True
    controller._yt_dlp = MagicMock(params={"proxy": ""})
    controller._yt_dlp.extract_info = MagicMock(
        side_effect=DownloadError("Sign in to confirm your age"),
    )
    controller._create_yt_dlp = MagicMock()

    with patch.object(ydl_source.settings, "proxies_ru", ["socks5://ru-a"]):
        result = await controller.get_video_info("https://youtu.be/afedl8HylCY")

    assert result is None
    controller._create_yt_dlp.assert_not_called()


EMBED = DownloadError(
    "ERROR: [youtube] zJGr0aOpupY: Video unavailable. Playback on other websites "
    "has been disabled by the video owner",
)


def _on_embedded_client(controller: Any) -> None:
    controller._client_index = 1
    controller._yt_dlp.params["extractor_args"] = {
        "youtube": {"player_client": ["web_embedded"]},
    }


@pytest.mark.anyio
async def test_embed_refusal_is_retried_with_the_default_client() -> None:
    """Prod 17-24.12: 36 playable videos were answered «private or deleted»."""
    controller = _youtube(YouTubeVideoYdlController, "socks5://nl")
    _on_embedded_client(controller)
    info = {"id": "zJGr0aOpupY", "ext": "mp4", "formats": []}
    controller._yt_dlp.extract_info = MagicMock(side_effect=[EMBED, info])

    result = await controller.get_video_info("https://youtu.be/zJGr0aOpupY")

    assert result == info
    assert controller._proxy == "socks5://nl"
    youtube_args = controller._yt_dlp.params["extractor_args"]["youtube"]
    assert youtube_args["player_client"] == list(YOUTUBE_PLAYER_CLIENTS[0])
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_short_embed_refusal_is_retried_with_the_default_client() -> None:
    """The same for shorts: the last route had the embedded client."""
    controller = _youtube(YouTubeShortsYdlController, "socks5://ru")
    _on_embedded_client(controller)
    info = {"id": "zJGr0aOpupY", "ext": "mp4", "formats": []}
    base = AsyncMock(side_effect=[EMBED, info])

    with patch.object(YtDlpController, "get_video_info", base):
        result = await controller.get_video_info("https://youtube.com/shorts/x")

    assert result == info
    assert controller._proxy == "socks5://ru"
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_embed_refusal_on_the_default_client_is_not_repeated() -> None:
    """The default client refused too: no loop, the usual answers follow."""
    controller = _youtube(YouTubeVideoYdlController, "")
    controller._yt_dlp.params["extractor_args"] = {
        "youtube": {"player_client": ["default"]},
    }
    controller._yt_dlp.extract_info = MagicMock(side_effect=EMBED)

    result = await controller.get_video_info("https://youtu.be/zJGr0aOpupY")

    assert result is None
    assert controller._yt_dlp.extract_info.call_count == 1
    send = controller._telegram_bot_controller.send_content_not_found_error
    send.assert_awaited_once()

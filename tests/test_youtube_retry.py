from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders import ydl_source
from saver_backend.services.downloaders.exceptions import IPAddressBlockedError
from saver_backend.services.downloaders.ydl_source import YtDlpController
from saver_backend.services.downloaders.youtube_shorts_ydl_source import (
    YouTubeShortsYdlController,
)
from saver_backend.services.downloaders.youtube_video_ydl_source import (
    YouTubeVideoYdlController,
)
from saver_backend.settings import settings


def _source(retries: int, fetch_results: list[object]) -> MagicMock:
    source = MagicMock()
    source.SOURCE = SourceEnum.YOUTUBE_VIDEO_YDL
    source.RETRIES_ON_ERROR = retries
    source.DIRECT_FALLBACK = False
    source.RU_FALLBACK = False
    source._selected_format_id = None  # noqa: SLF001
    source._resolution.metadata = {}  # noqa: SLF001
    source._resolution.url = "https://youtu.be/x"  # noqa: SLF001
    source.send_video_from_cache = AsyncMock(return_value=False)
    source._fetch_and_send = AsyncMock(side_effect=fetch_results)  # noqa: SLF001
    source._next_ru_for_file.return_value = False  # noqa: SLF001
    return source


def test_youtube_sources_retry_once() -> None:
    """Video and shorts get one retry, other yt-dlp sources keep failing fast."""
    assert YouTubeVideoYdlController.RETRIES_ON_ERROR == 1
    assert YouTubeShortsYdlController.RETRIES_ON_ERROR == 1
    assert YtDlpController.RETRIES_ON_ERROR == 0


@pytest.mark.anyio
async def test_failed_attempt_is_retried_through_another_proxy() -> None:
    """A transient yt-dlp error is retried once, the user gets the video."""
    source = _source(retries=1, fetch_results=[DownloadError("Connection reset"), None])

    with patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0):
        await YtDlpController.download_video(source)

    assert source._fetch_and_send.await_count == 2  # noqa: SLF001
    first, second = source._fetch_and_send.await_args_list  # noqa: SLF001
    assert first.kwargs["raise_errors"] is True
    assert second.kwargs["raise_errors"] is False
    source._switch_proxy_for_retry.assert_called_once_with()  # noqa: SLF001


@pytest.mark.anyio
async def test_second_failure_is_raised_as_before() -> None:
    """If the retry fails too, the error goes up exactly as without the retry."""
    source = _source(
        retries=1,
        fetch_results=[DownloadError("first"), DownloadError("second")],
    )

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        pytest.raises(DownloadError, match="second"),
    ):
        await YtDlpController.download_video(source)


@pytest.mark.anyio
async def test_sources_without_retry_try_once() -> None:
    """With no retries the only attempt reports errors to the user itself."""
    source = _source(retries=0, fetch_results=[None])

    await YtDlpController.download_video(source)

    source._fetch_and_send.assert_awaited_once()  # noqa: SLF001
    assert source._fetch_and_send.await_args.kwargs["raise_errors"] is False  # noqa: SLF001
    source._switch_proxy_for_retry.assert_not_called()  # noqa: SLF001


@pytest.mark.anyio
@pytest.mark.parametrize("raise_errors", [True, False])
async def test_info_error_is_raised_only_before_the_last_attempt(
    raise_errors: bool,
) -> None:
    """Before the last attempt the error is raised for a retry, then reported."""
    source = MagicMock()
    source.get_video_info = AsyncMock(side_effect=DownloadError("unavailable"))
    source._send_error_message = AsyncMock()  # noqa: SLF001

    if raise_errors:
        with pytest.raises(DownloadError):
            await YtDlpController._fetch_and_send(source, "best", raise_errors=True)  # noqa: SLF001
        source._send_error_message.assert_not_awaited()  # noqa: SLF001
    else:
        await YtDlpController._fetch_and_send(source, "best", raise_errors=False)  # noqa: SLF001
        source._send_error_message.assert_awaited_once()  # noqa: SLF001


def test_retry_without_spare_proxies_starts_a_fresh_session() -> None:
    """When no proxy is left, the retry still gets a new yt-dlp session."""
    source = MagicMock()
    source._set_proxy.side_effect = IPAddressBlockedError()  # noqa: SLF001
    fresh = MagicMock()
    source._create_yt_dlp.return_value = fresh  # noqa: SLF001

    YtDlpController._switch_proxy_for_retry(source)  # noqa: SLF001

    assert source._yt_dlp is fresh  # noqa: SLF001


@pytest.mark.anyio
async def test_youtube_goes_server_then_russian_proxy_last() -> None:
    """Prod 03.12 evening: only the Russian proxies got YouTube files."""
    source = _source(
        retries=1,
        fetch_results=[
            DownloadError("a"),
            DownloadError("b"),
            DownloadError("c"),
            None,
        ],
    )
    source.DIRECT_FALLBACK = True
    source.RU_FALLBACK = True
    source._proxy = "socks5://p:1"  # noqa: SLF001
    order: list[str] = []
    source._switch_proxy_for_retry.side_effect = lambda: order.append("proxy")  # noqa: SLF001
    source._switch_to_direct.side_effect = lambda: order.append("direct")  # noqa: SLF001
    source._switch_to_ru.side_effect = lambda: order.append("ru")  # noqa: SLF001

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", ["socks5://ru:1"]),
    ):
        await YtDlpController.download_video(source)

    assert order == ["proxy", "direct", "ru"]
    last = source._fetch_and_send.await_args_list[-1]  # noqa: SLF001
    assert last.kwargs["raise_errors"] is False


FILE_TIMEOUT = (
    "ERROR: [download] Got error: HTTPSConnectionPool(host='rr2---sn.googlevideo.com',"
    " port=443): Read timed out. (read timeout=15.0). Giving up after 3 retries"
)


@pytest.mark.anyio
async def test_file_timeout_goes_straight_to_a_russian_proxy() -> None:
    """Prod 03.12 evening: the next proxy and the server time out on the file too."""
    source = _source(retries=1, fetch_results=[DownloadError(FILE_TIMEOUT), None])
    source.DIRECT_FALLBACK = True
    source.RU_FALLBACK = True
    source._proxy = "socks5://p:1"  # noqa: SLF001

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", ["socks5://ru:1"]),
    ):
        await YtDlpController.download_video(source)

    source._switch_to_ru.assert_called_once_with()  # noqa: SLF001
    source._switch_proxy_for_retry.assert_not_called()  # noqa: SLF001
    source._switch_to_direct.assert_not_called()  # noqa: SLF001
    last = source._fetch_and_send.await_args_list[-1]  # noqa: SLF001
    assert last.kwargs["raise_errors"] is False


@pytest.mark.anyio
async def test_file_timeout_on_the_russian_proxy_is_raised() -> None:
    """The Russian try stays the last one."""
    source = _source(
        retries=1,
        fetch_results=[DownloadError(FILE_TIMEOUT), DownloadError(FILE_TIMEOUT)],
    )
    source.DIRECT_FALLBACK = True
    source.RU_FALLBACK = True
    source._proxy = "socks5://p:1"  # noqa: SLF001

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", ["socks5://ru:1"]),
        pytest.raises(DownloadError, match="Read timed out"),
    ):
        await YtDlpController.download_video(source)

    assert source._fetch_and_send.await_count == 2  # noqa: SLF001


@pytest.mark.anyio
async def test_file_timeout_without_russian_proxies_keeps_the_routes() -> None:
    """Without Russian proxies a file timeout still tries the other routes."""
    source = _source(
        retries=1,
        fetch_results=[DownloadError(FILE_TIMEOUT), DownloadError(FILE_TIMEOUT), None],
    )
    source.DIRECT_FALLBACK = True
    source.RU_FALLBACK = True
    source._proxy = "socks5://p:1"  # noqa: SLF001

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", []),
    ):
        await YtDlpController.download_video(source)

    source._switch_to_ru.assert_not_called()  # noqa: SLF001
    source._switch_proxy_for_retry.assert_called_once_with()  # noqa: SLF001
    source._switch_to_direct.assert_called_once_with()  # noqa: SLF001


def test_file_failure_is_told_from_an_info_failure() -> None:
    """Only a failed file download skips the routes in between."""
    assert ydl_source.is_file_failure(DownloadError(FILE_TIMEOUT))
    assert ydl_source.is_file_failure(
        DownloadError(
            "ERROR: [download] Got error: HTTP Error 503: Service Unavailable"
        )
    )
    assert not ydl_source.is_file_failure(
        DownloadError("ERROR: [youtube] x: Sign in to confirm you're not a bot.")
    )
    assert not ydl_source.is_file_failure(
        DownloadError("ERROR: [youtube] x: Requested format is not available.")
    )


@pytest.mark.anyio
async def test_no_russian_try_without_russian_proxies() -> None:
    """Without Russian proxies the server's address stays the last try."""
    source = _source(
        retries=1,
        fetch_results=[DownloadError("a"), DownloadError("b"), DownloadError("c")],
    )
    source.DIRECT_FALLBACK = True
    source.RU_FALLBACK = True
    source._proxy = "socks5://p:1"  # noqa: SLF001

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", []),
        pytest.raises(DownloadError, match="c"),
    ):
        await YtDlpController.download_video(source)

    source._switch_to_ru.assert_not_called()  # noqa: SLF001
    source._switch_to_direct.assert_called_once_with()  # noqa: SLF001


def test_youtube_sources_end_on_a_russian_proxy() -> None:
    """Video and shorts get the Russian try, other sources do not."""
    assert YouTubeVideoYdlController.RU_FALLBACK is True
    assert YouTubeShortsYdlController.RU_FALLBACK is True
    assert YtDlpController.RU_FALLBACK is False


def test_russian_try_is_the_last_route() -> None:
    """On the Russian proxy a route failure does not go back to the server."""
    source = MagicMock()
    source._yt_dlp.params = {}  # noqa: SLF001

    with patch.object(settings, "proxies_ru", ["socks5://ru:1"]):
        YtDlpController._switch_to_ru(source)  # noqa: SLF001

    assert source._proxy == "socks5://ru:1"  # noqa: SLF001
    assert source._proxies == []  # noqa: SLF001
    assert source._last_resort_route is True  # noqa: SLF001
    assert YouTubeVideoYdlController._next_route(source) is False  # noqa: SLF001
    retry = YouTubeVideoYdlController._retry_from_server  # noqa: SLF001
    assert retry(source, DownloadError("x")) is False


def test_flagged_russian_proxy_hands_over_to_the_next() -> None:
    """Prod 03.12: the random pick was the one Russian proxy YouTube flags."""
    source = MagicMock()
    source._yt_dlp.params = {}  # noqa: SLF001
    ru = ["socks5://ru1:1", "socks5://ru2:1", "socks5://ru3:1"]

    def set_proxy() -> None:
        source._proxy = source._proxies.pop(0)  # noqa: SLF001

    source._set_proxy.side_effect = set_proxy  # noqa: SLF001
    with patch.object(settings, "proxies_ru", ru):
        YtDlpController._switch_to_ru(source)  # noqa: SLF001

    tried = [source._proxy]  # noqa: SLF001
    while YouTubeVideoYdlController._next_route(source):  # noqa: SLF001
        tried.append(source._proxy)  # noqa: SLF001

    assert sorted(tried) == sorted(ru)
    source._switch_to_direct.assert_not_called()  # noqa: SLF001
    source._next_player_client.assert_not_called()  # noqa: SLF001


def _on_russian_proxies(fetch_results: list[object], proxies: list[str]) -> MagicMock:
    source = _source(retries=1, fetch_results=fetch_results)
    source.DIRECT_FALLBACK = True
    source.RU_FALLBACK = True
    source._proxy = "socks5://p:1"  # noqa: SLF001
    source._proxies = []  # noqa: SLF001
    source._last_resort_route = False  # noqa: SLF001

    def switch_to_ru() -> None:
        source._proxy, *source._proxies = proxies  # noqa: SLF001
        source._last_resort_route = True  # noqa: SLF001

    def set_proxy() -> None:
        source._proxy = source._proxies.pop(0)  # noqa: SLF001

    source._switch_to_ru.side_effect = switch_to_ru  # noqa: SLF001
    source._set_proxy.side_effect = set_proxy  # noqa: SLF001
    source._next_ru_for_file = (  # noqa: SLF001
        lambda error: YtDlpController._next_ru_for_file(source, error)  # noqa: SLF001
    )
    return source


FILE_REFUSED = "ERROR: unable to download video data: HTTP Error 403: Forbidden"
FILE_EMPTY = "ERROR: The downloaded file is empty"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [FILE_TIMEOUT, FILE_REFUSED, FILE_EMPTY])
async def test_file_lost_on_a_russian_proxy_goes_through_the_next(failure: str) -> None:
    """Prod 23-25.12: 274 downloads ended on one Russian proxy of five."""
    source = _on_russian_proxies(
        [DownloadError(FILE_TIMEOUT), DownloadError(failure), None],
        ["socks5://ru1:1", "socks5://ru2:1"],
    )

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", ["socks5://ru1:1", "socks5://ru2:1"]),
    ):
        await YtDlpController.download_video(source)

    assert source._fetch_and_send.await_count == 3  # noqa: SLF001
    assert source._proxy == "socks5://ru2:1"  # noqa: SLF001


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("proxies", "tries"),
    [
        (["socks5://ru1:1"], 2),
        ([f"socks5://ru{n}:1" for n in range(5)], 6),
        ([f"socks5://ru{n}:1" for n in range(8)], 6),
    ],
)
async def test_russian_proxies_for_a_file_are_limited(
    proxies: list[str],
    tries: int,
) -> None:
    """Five Russian proxies at most, fewer when there are no more."""
    source = _on_russian_proxies([DownloadError(FILE_TIMEOUT)] * 9, proxies)

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", proxies),
        pytest.raises(DownloadError, match="Read timed out"),
    ):
        await YtDlpController.download_video(source)

    assert source._fetch_and_send.await_count == tries  # noqa: SLF001


@pytest.mark.anyio
async def test_other_errors_on_a_russian_proxy_are_final() -> None:
    """Only a lost file is asked for again, not a refused quality."""
    source = _on_russian_proxies(
        [DownloadError(FILE_TIMEOUT), DownloadError("Requested format is not")],
        ["socks5://ru1:1", "socks5://ru2:1"],
    )

    with (
        patch.object(ydl_source, "RETRY_PAUSE_SECONDS", 0),
        patch.object(settings, "proxies_ru", ["socks5://ru1:1", "socks5://ru2:1"]),
        pytest.raises(DownloadError, match="Requested format"),
    ):
        await YtDlpController.download_video(source)

    assert source._fetch_and_send.await_count == 2  # noqa: SLF001

"""YouTube playlists: a menu of videos instead of «not supported» (prod 30 days: 77)."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.methods import EditMessageText
from aiogram.types import InlineKeyboardMarkup, Message
from yt_dlp import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.entities.resolution import Resolution
from saver_backend.services import failure_log
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.downloaders.youtube_playlist_source import (
    MAX_PAGES,
    PlaylistEntry,
    PlaylistPage,
    YouTubePlaylistController,
    playlist_page,
)
from saver_backend.services.telegram import delivery
from saver_backend.telegram_bot.handlers import download
from saver_backend.telegram_bot.keyboards import inline
from saver_backend.telegram_bot.keyboards.callback import (
    PlaylistPageCallback,
    PlaylistVideoCallback,
)

LIST = "PLWjDSQTzhV8UinPPoxLk1cq9NVNQCBRwR"


@pytest.mark.parametrize(
    ("url", "list_id"),
    [
        (f"https://youtube.com/playlist?list={LIST}&si=NiDoslj3GFwxWQig", LIST),
        (f"https://m.youtube.com/playlist?list={LIST}", LIST),
        (f"https://www.youtube.com/watch?list={LIST}&index=3", LIST),
        ("https://youtube.com/playlist?list=PLc9Ja2_Y03uM&si=Md", "PLc9Ja2_Y03uM"),
        (
            "https://youtube.com/playlist?list=RDEM_-gx0UlZUGen09Mi_I9gqA&playnext=1",
            "RDEM_-gx0UlZUGen09Mi_I9gqA",
        ),
        (
            "https://music.youtube.com/playlist?list=OLAK5uy_kR0Rkx3rpdQY5qL9l2B4L6EmYvX9c7S0Q",
            "OLAK5uy_kR0Rkx3rpdQY5qL9l2B4L6EmYvX9c7S0Q",
        ),
    ],
)
def test_playlist_links_are_taken(url: str, list_id: str) -> None:
    """Prod 12-25.12: these were all answered «not supported»."""
    resolution = SourceResolver().resolve(url)

    assert resolution.source == SourceEnum.YOUTUBE_PLAYLIST
    assert resolution.url.startswith(
        f"https://www.youtube.com/playlist?list={list_id}",
    )
    assert resolution.url.endswith("&playnext=1") == list_id.startswith("RD")
    assert resolution.metadata == {"type": "playlist", "code": list_id}


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/watch?v=RcPwwHaaCbQ&list={LIST}&index=1",
        "https://youtube.com/playlist?list=RDRcPwwHaaCbQ&playnext=1",
    ],
)
def test_link_with_a_video_stays_that_video(url: str) -> None:
    """A video opened from a playlist, or a mix of one video, is that video."""
    resolution = SourceResolver().resolve(url)

    assert resolution.source == SourceEnum.YOUTUBE_VIDEO_YDL
    assert resolution.url == "https://youtu.be/RcPwwHaaCbQ"


def _flat(count: int | None, ids: list[str]) -> dict[str, Any]:
    return {
        "_type": "playlist",
        "id": LIST,
        "title": " Guitar lessons ",
        "playlist_count": count,
        "entries": [
            {"id": video_id, "title": f"Lesson {n}", "duration": 125.0}
            for n, video_id in enumerate(ids, 1)
        ],
    }


def _ids(n: int) -> list[str]:
    return [f"vid{i:08d}" for i in range(n)]


def test_page_knows_its_next_page_from_one_video_more() -> None:
    """yt-dlp is asked for 11 videos: the 11th means there is a next page."""
    page = playlist_page(_flat(164, _ids(11)), LIST, 0)

    assert page.title == "Guitar lessons"
    assert len(page.entries) == 10
    assert page.has_next is True
    assert page.pages == 17
    assert page.entries[0] == PlaylistEntry("vid00000000", "Lesson 1", 125)


def test_last_page_and_mix_without_count() -> None:
    """The last page has no next one; a mix has no count and no page total."""
    last = playlist_page(_flat(164, _ids(4)), LIST, 16)
    mix = playlist_page(_flat(None, _ids(11)), "RDEM_x", 3)

    assert last.has_next is False
    assert mix.pages is None
    assert mix.has_next is True


def test_menu_stops_at_the_page_limit() -> None:
    """A playlist of thousands of videos is shown up to MAX_PAGES pages."""
    page = playlist_page(_flat(5000, _ids(11)), LIST, MAX_PAGES - 1)

    assert page.has_next is False
    assert page.pages == MAX_PAGES


def test_entries_without_a_video_id_are_left_out() -> None:
    """A deleted video or a channel in the list is not a button."""
    info = _flat(3, ["vid00000000"])
    info["entries"] += [{"id": "UCchannel", "title": "x"}, None]

    assert [e.video_id for e in playlist_page(info, LIST, 0).entries] == [
        "vid00000000",
    ]


def _keyboard(page: PlaylistPage) -> InlineKeyboardMarkup:
    with patch.object(inline, "_", lambda text, **_kw: text):
        return inline.get_playlist_keyboard(page)


def test_keyboard_numbers_videos_across_pages_and_has_both_page_buttons() -> None:
    """Page 2: videos 11-20, «back» and «next» on one row."""
    keyboard = _keyboard(playlist_page(_flat(164, _ids(11)), LIST, 1))
    rows = keyboard.inline_keyboard

    assert rows[0][0].text == "11. Lesson 1 · 2:05"
    assert PlaylistVideoCallback.unpack(rows[0][0].callback_data or "") == (
        PlaylistVideoCallback(video_id="vid00000000")
    )
    assert [b.text for b in rows[-1]] == ["playlist prev", "playlist next"]
    assert PlaylistPageCallback.unpack(rows[-1][1].callback_data or "").page == 2
    assert len(rows) == 11


def test_long_title_is_cut_and_page_buttons_fit_telegram() -> None:
    """Button text stays short; callback data of a long album id fits 64 bytes."""
    album = "OLAK5uy_kR0Rkx3rpdQY5qL9l2B4L6EmYvX9c7S0Q"
    entry = PlaylistEntry("vid00000000", "Very long title " * 10, 3725)
    page = PlaylistPage(album, "Album", 0, 30, [entry], has_next=True)
    rows = _keyboard(page).inline_keyboard

    assert rows[0][0].text.startswith("1. Very long title")
    assert rows[0][0].text.endswith("… · 1:02:05")
    assert len(rows[0][0].text) <= 60
    assert len((rows[1][0].callback_data or "").encode()) <= 64


def _controller() -> YouTubePlaylistController:
    return YouTubePlaylistController(
        resolution=Resolution(
            source=SourceEnum.YOUTUBE_PLAYLIST,
            url=f"https://www.youtube.com/playlist?list={LIST}",
            metadata={"type": "playlist", "code": LIST},
        ),
        telegram_bot_controller=MagicMock(send_content_not_found_error=AsyncMock()),
        telegram_id=1,
        user_dao=AsyncMock(),
        history_dao=AsyncMock(),
        cache_dao=AsyncMock(),
        message_id=5,
    )


@pytest.mark.anyio
async def test_controller_reads_one_page_flat() -> None:
    """Only the list is read, for the videos of the page and one more."""
    controller = _controller()
    seen: dict[str, Any] = {}

    def extract(url: str, download: bool) -> dict[str, Any]:
        seen.update(controller._yt_dlp.params)  # noqa: SLF001
        return _flat(164, _ids(11))

    with (
        patch.object(controller, "_prepare_routes", AsyncMock()),
        patch.object(controller._yt_dlp, "extract_info", extract),  # noqa: SLF001
    ):
        page = await controller.get_page(2)

    assert seen["extract_flat"] == "in_playlist"
    assert seen["noplaylist"] is False
    assert seen["playlist_items"] == "21-31"
    assert page is not None
    assert page.list_id == LIST
    assert page.page == 2


@pytest.mark.anyio
async def test_closed_playlist_is_answered_not_found() -> None:
    """A private or deleted playlist gets «private or not found», no exception."""
    controller = _controller()
    error = DownloadError("ERROR: [youtube:tab] The playlist does not exist.")

    with (
        patch.object(controller, "_prepare_routes", AsyncMock()),
        patch.object(controller, "delete_processing_message", AsyncMock()),
        patch.object(
            controller._yt_dlp,  # noqa: SLF001
            "extract_info",
            MagicMock(side_effect=error),
        ),
    ):
        page = await controller.get_page(0)

    assert page is None
    controller._telegram_bot_controller.send_content_not_found_error.assert_awaited_once()  # noqa: SLF001


@pytest.mark.anyio
async def test_picked_video_goes_on_as_its_link() -> None:
    """A button of the menu starts the usual quality menu for that video."""
    query = MagicMock()
    query.answer = AsyncMock()
    query.from_user = MagicMock(id=7)
    query.message = MagicMock(spec=Message)
    query.message.answer = AsyncMock(return_value=MagicMock(message_id=99))
    state = MagicMock(get_data=AsyncMock(return_value={}))

    with (
        patch.object(download, "_", lambda text, **_kw: text),
        patch.object(download.get_video_info, "kiq", AsyncMock()) as kiq,
    ):
        await download.on_playlist_video(
            query,
            PlaylistVideoCallback(video_id="RcPwwHaaCbQ"),
            state,
            MagicMock(),
        )

    query.message.answer.assert_awaited_once_with("get video info")
    assert kiq.await_args is not None
    resolution = kiq.await_args.kwargs["resolution"]
    assert resolution.source == SourceEnum.YOUTUBE_VIDEO_YDL
    assert resolution.url == "https://youtu.be/RcPwwHaaCbQ"
    assert kiq.await_args.kwargs["processing_message_id"] == 99


@pytest.mark.anyio
async def test_page_button_edits_the_same_menu() -> None:
    """Another page is drawn in the menu message, not in a new one."""
    query = MagicMock()
    query.answer = AsyncMock()
    query.from_user = MagicMock(id=7)
    query.message = MagicMock(spec=Message)
    query.message.message_id = 42

    with patch.object(download.get_playlist_page, "kiq", AsyncMock()) as kiq:
        await download.on_playlist_page(
            query,
            PlaylistPageCallback(list_id=LIST, page=3),
        )

    assert kiq.await_args is not None
    kwargs = kiq.await_args.kwargs
    assert kwargs["message_id"] == 42
    assert kwargs["page"] == 3
    assert kwargs["resolution"].metadata["code"] == LIST


def test_playlist_menu_counts_as_a_result() -> None:
    """The menu is an edited message: it is not recorded as «no result»."""
    menu = EditMessageText(
        text="menu",
        chat_id=1,
        message_id=2,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
    )
    plain = EditMessageText(text="50%", chat_id=1, message_id=2)

    assert delivery._is_result(menu) is True  # noqa: SLF001
    assert delivery._is_result(plain) is False  # noqa: SLF001
    assert failure_log.outcome(failure_log.FailureMark(delivered=True)) is None


def test_page_buttons_speak_the_users_language() -> None:
    """Dev 26.12: English page buttons under a Russian menu."""
    page = playlist_page(_flat(164, _ids(11)), LIST, 1)
    seen: list[str | None] = []

    def gettext(text: str, **kwargs: Any) -> str:
        seen.append(kwargs.get("locale"))
        return text

    with patch.object(inline, "_", gettext):
        inline.get_playlist_keyboard(page, "ru")

    assert seen == ["ru", "ru"]

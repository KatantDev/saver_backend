"""Snapchat pages are read by the bot itself (prod 16-21.12: 403 to yt-dlp)."""

import json
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from saver_backend.entities.enums import SourceEnum
from saver_backend.entities.resolution import Resolution
from saver_backend.services.downloaders import generic_ydl_source
from saver_backend.services.downloaders.generic_ydl_source import (
    GenericYdlController,
    spotlight_video,
    story_file_url,
)
from saver_backend.services.downloaders.resolver import SourceResolver

SNAP = "SyGZG-BPR2qzPBeu_UZjMAAAgcnZ6Zmp3ZnN4AaKWDrEeAaKWDlI8AAAAAA"
OTHER_SNAP = "SyGZG-BPR2qzPBeu_UZjMAAAgeGVocmZlbm52AaKWDrTKAaKWDrJEAAAAAA"
SPOTLIGHT = "W7_EDlXWTBiXAEEniNoMPwAAYb2Robnd2d2twAaKWfq_eAaKWfqkwAAAAAA"
FILE = "https://cf-st.sc-cdn.net/d/fbSQyeVWL88.1034.IRZXSOY?mo=Gl0aFj%3D"

# A piece of a story page as Snapchat sends it: React data with escaped quotes
STORY_PAGE = (
    '<script>self.__next_f.push([1,"1b:{\\"items\\":['
    '{\\"kind\\":\\"image\\",\\"id\\":\\"' + OTHER_SNAP + '\\",'
    '\\"src\\":\\"https://cf-st.sc-cdn.net/d/img.IRZXSOY?mo=A\\u0026uc=75\\"},'
    '{\\"kind\\":\\"video\\",\\"id\\":\\"' + SNAP + '\\",'
    '\\"src\\":\\"' + FILE + '\\u0026uc=75\\"}]}"])</script>'
)


def _ld(data: dict[str, Any]) -> str:
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


SPOTLIGHT_PAGE = _ld({"@type": "ProfilePage", "name": "x"}) + _ld(
    {
        "@type": "VideoObject",
        "name": "Crew Celebrates Moon Flyby",
        "contentUrl": "https://cf-st.sc-cdn.net/a/spot.27.IRZXSOY?mo=Gm",
        "mainEntityOfPage": {
            "@type": "ItemPage",
            "@id": f"https://www.snapchat.com/@snapchat/spotlight/{SPOTLIGHT}",
        },
    },
)


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.snapchat.com/@jack_gentry/{SNAP}?invite_id=5ec53yrV&locale=en-US",
        f"https://www.snapchat.com/add/jack_gentry/{SNAP}?share_id=PxYhrMnN2IM",
        f"https://story.snapchat.com/u/jack_gentry/{SNAP}?invite_id=8uXo8Rtc&sid=1f7",
    ],
)
def test_snap_of_a_story_is_taken(url: str) -> None:
    """Prod 07-21.12: the share button's links were answered «not supported»."""
    resolution = SourceResolver().resolve(url)
    assert resolution.source == SourceEnum.GENERIC_YDL
    assert resolution.url == f"https://www.snapchat.com/@jack_gentry/{SNAP}"
    assert resolution.metadata == {
        "type": "snapchat_story",
        "code": SNAP,
        "user": "jack_gentry",
    }


def test_story_file_is_the_snap_asked_for() -> None:
    """The page lists the whole story; only the snap of the link is sent."""
    assert story_file_url(STORY_PAGE, SNAP) == f"{FILE}&uc=75"
    # A photo snap or a snap that is gone is not a video
    assert story_file_url(STORY_PAGE, OTHER_SNAP) is None
    assert story_file_url(STORY_PAGE, "W7_gone_gone_gone_gone_gone") is None


def test_spotlight_file_comes_from_its_description() -> None:
    """The page describes the video as a schema.org VideoObject."""
    video = spotlight_video(SPOTLIGHT_PAGE, SPOTLIGHT)
    assert video is not None
    assert video["contentUrl"] == "https://cf-st.sc-cdn.net/a/spot.27.IRZXSOY?mo=Gm"
    assert spotlight_video(_ld({"@type": "ProfilePage"}), SPOTLIGHT) is None


def _controller(url: str, metadata: dict[str, Any]) -> GenericYdlController:
    return GenericYdlController(
        resolution=Resolution(
            source=SourceEnum.GENERIC_YDL, url=url, metadata=metadata
        ),
        telegram_bot_controller=MagicMock(send_content_not_found_error=AsyncMock()),
        telegram_id=1,
        user_dao=AsyncMock(),
        history_dao=AsyncMock(),
        cache_dao=AsyncMock(),
        message_id=1,
    )


class _Session:
    """curl_cffi session that answers every page with the given response."""

    def __init__(self, status: int, text: str) -> None:
        self.response = MagicMock(status_code=status, text=text)
        self.urls: list[str] = []

    def __call__(self, **kwargs: Any) -> "_Session":
        assert kwargs["impersonate"] == "chrome"
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, url: str) -> MagicMock:
        self.urls.append(url)
        return self.response


@pytest.mark.anyio
async def test_yt_dlp_gets_the_file_not_the_page() -> None:
    """snapchat.com answers 403 to yt-dlp; the file address opens for anyone."""
    page_url = f"https://www.snapchat.com/@jack_gentry/{SNAP}"
    controller = _controller(
        page_url,
        {"type": "snapchat_story", "code": SNAP, "user": "jack_gentry"},
    )
    session = _Session(200, STORY_PAGE)
    extract = MagicMock(
        return_value={
            "id": "fbSQyeVWL88.1034",
            "ext": "IRZXSOY",
            "title": "fbSQyeVWL88.1034",
            "url": f"{FILE}&uc=75",
            "formats": [{"format_id": "0", "ext": "IRZXSOY", "url": f"{FILE}&uc=75"}],
        },
    )
    with (
        patch.object(generic_ydl_source, "AsyncSession", session),
        patch.object(controller._yt_dlp, "extract_info", extract),  # noqa: SLF001
    ):
        info = await controller.get_video_info(url=page_url)
    assert session.urls == [page_url]
    assert extract.call_args.kwargs["url"] == f"{FILE}&uc=75"
    assert info is not None
    assert info["id"] == SNAP
    assert info["ext"] == "mp4"
    assert info["title"] == "Story by @jack_gentry"
    assert info["original_url"] == page_url
    await controller.close()


@pytest.mark.anyio
async def test_spotlight_caption_names_the_video() -> None:
    """Dev 21.12: the caption had the file's code and linked to the file."""
    page_url = f"https://www.snapchat.com/@snapchat/spotlight/{SPOTLIGHT}"
    controller = _controller(
        page_url, {"type": "snapchat_spotlight", "code": SPOTLIGHT}
    )
    extract = MagicMock(return_value={"id": "spot.27", "ext": "IRZXSOY", "title": "x"})
    with (
        patch.object(generic_ydl_source, "AsyncSession", _Session(200, SPOTLIGHT_PAGE)),
        patch.object(controller._yt_dlp, "extract_info", extract),  # noqa: SLF001
    ):
        info = await controller.get_video_info(url=page_url)
    assert info is not None
    assert info["title"] == "Crew Celebrates Moon Flyby"
    assert info["id"] == SPOTLIGHT
    assert info["original_url"] == page_url
    await controller.close()


@pytest.mark.anyio
async def test_refused_page_tells_the_user_it_is_not_found() -> None:
    """A gone snap or a refused page is answered, yt-dlp is not asked."""
    page_url = f"https://www.snapchat.com/@jack_gentry/{SNAP}"
    controller = _controller(
        page_url,
        {"type": "snapchat_story", "code": SNAP, "user": "jack_gentry"},
    )
    extract = MagicMock()
    with (
        patch.object(generic_ydl_source, "AsyncSession", _Session(403, "Forbidden")),
        patch.object(controller._yt_dlp, "extract_info", extract),  # noqa: SLF001
        patch.object(controller, "delete_processing_message", AsyncMock()),
    ):
        assert await controller.get_video_info(url=page_url) is None
    extract.assert_not_called()
    send = controller._telegram_bot_controller.send_content_not_found_error  # noqa: SLF001
    send.assert_awaited_once()
    await controller.close()

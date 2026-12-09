# ruff: noqa: SLF001
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.downloaders.schema import PhotoDTO
from saver_backend.services.downloaders.youtube_post_source import (
    YouTubePostController,
    read_post,
)

POST_ID = "UgkxAE9AHCzisVa0hrKpEOZGC766PnFA7d8F"


def _image(name: str) -> dict[str, Any]:
    return {
        "backstageImageRenderer": {
            "image": {
                "thumbnails": [
                    {"url": f"https://yt3.ggpht.com/{name}=s288-c-fcrop64=1"},
                    {"url": f"https://yt3.ggpht.com/{name}=s928-c-fcrop64=1"},
                ],
            },
        },
    }


def _page(post_id: str, attachment: dict[str, Any], text: str = "Hello") -> str:
    data = {
        "contents": {
            "items": [
                {
                    "backstagePostRenderer": {
                        "postId": post_id,
                        "contentText": {"runs": [{"text": text}]},
                        "backstageAttachment": attachment,
                    },
                },
            ],
        },
    }
    return f"<script>var ytInitialData = {json.dumps(data)};</script>"


def test_pictures_of_a_post_are_read_at_full_size() -> None:
    """Prod 06-09.12: 16 links to posts were answered «not supported»."""
    attachment = {
        "postMultiImageRenderer": {"images": [_image("a"), _image("b"), _image("a")]}
    }

    links, text = read_post(_page(POST_ID, attachment), POST_ID) or ([], "")

    assert links == [
        "https://yt3.ggpht.com/a=s2048-rj",
        "https://yt3.ggpht.com/b=s2048-rj",
    ]
    assert text == "Hello"


def test_page_of_another_post_or_without_data_gives_nothing() -> None:
    """Another post on the page, or the consent page, is not taken for it."""
    assert read_post(_page("UgkxOther", _image("a")), POST_ID) is None
    assert read_post("<html>consent</html>", POST_ID) is None


@pytest.mark.parametrize(
    "url",
    [
        f"https://youtube.com/post/{POST_ID}?surface=shorts&data=AfvNEy5xTApr",
        f"https://www.youtube.com/post/{POST_ID}",
        f"https://m.youtube.com/post/{POST_ID}/",
    ],
)
def test_post_links_are_recognised(url: str) -> None:
    """Links of the share button carry ?surface=shorts&data=..."""
    resolution = SourceResolver().resolve(url)

    assert resolution.source == SourceEnum.YOUTUBE_POST
    assert resolution.metadata["code"] == POST_ID


def _controller(tmp_path: Path, page: str | None, pictures: int) -> Any:
    controller: Any = YouTubePostController.__new__(YouTubePostController)
    controller._resolution = MagicMock(
        url=f"https://youtube.com/post/{POST_ID}",
        metadata={"code": POST_ID},
    )
    controller._telegram_id = 1
    controller._message_id = 7
    controller._inline_query_id = None
    controller._download_directory = tmp_path
    controller._telegram_bot_controller = MagicMock()
    controller._telegram_bot_controller.send_finish_downloading_photo = AsyncMock()
    controller._telegram_bot_controller.send_finish_downloading_group = AsyncMock()
    controller._create_history_entry = AsyncMock()
    controller._send_error_message = AsyncMock()
    controller._read_page = AsyncMock(return_value=page)

    async def download(links: list[str], post_id: str, text: str) -> list[PhotoDTO]:
        photos = []
        for index in range(min(pictures, len(links))):
            path = tmp_path / f"{index}.jpg"
            path.write_bytes(b"jpg")
            photos.append(PhotoDTO(url="u", source_id=post_id, path=path))
        return photos

    controller._download_pictures = download
    return controller


@pytest.mark.anyio
async def test_post_with_several_pictures_goes_as_an_album(tmp_path: Path) -> None:
    """Several pictures go as one album with the text of the post."""
    attachment = {"postMultiImageRenderer": {"images": [_image("a"), _image("b")]}}
    controller = _controller(tmp_path, _page(POST_ID, attachment), pictures=2)

    await controller.download_video()

    send = controller._telegram_bot_controller.send_finish_downloading_group
    assert len(send.await_args.kwargs["files"]) == 2
    assert send.await_args.kwargs["description"] == "Hello"
    controller._create_history_entry.assert_awaited_once()
    controller._send_error_message.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.anyio
async def test_post_with_one_picture_goes_as_a_photo(tmp_path: Path) -> None:
    """An album needs two files: one picture goes as a photo."""
    controller = _controller(tmp_path, _page(POST_ID, _image("a")), pictures=1)

    await controller.download_video()

    controller._telegram_bot_controller.send_finish_downloading_photo.assert_awaited_once()
    controller._telegram_bot_controller.send_finish_downloading_group.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("page", "pictures"),
    [
        (None, 0),
        (_page(POST_ID, {"pollRenderer": {}}), 0),
        (_page(POST_ID, _image("a")), 0),
    ],
)
async def test_unreadable_post_gets_the_error_message(
    tmp_path: Path,
    page: str | None,
    pictures: int,
) -> None:
    """No page, a post without pictures, pictures not downloaded."""
    controller = _controller(tmp_path, page, pictures)

    await controller.download_video()

    controller._send_error_message.assert_awaited_once()
    controller._create_history_entry.assert_not_awaited()

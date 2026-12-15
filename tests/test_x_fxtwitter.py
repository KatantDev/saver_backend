from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from saver_backend.services.downloaders.x_ydl_source import (
    XYdlController,
    fxtwitter_info,
    fxtwitter_photos,
    tweet_id_of,
    video_index_of,
)
from saver_backend.services.downloaders.ydl_source import YtDlpController

URL = "https://x.com/hakase_don/status/2124679054599369125/video/1"


def _payload(count: int = 1) -> dict[str, Any]:
    videos = [
        {
            "url": f"https://video.twimg.com/amplify_video/{n}/vid/avc1/1280x720/a.mp4",
            "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
            "duration": 516.808,
            "width": 1280,
            "height": 720,
            "type": "video",
        }
        for n in range(1, count + 1)
    ]
    return {
        "code": 200,
        "tweet": {
            "text": "Sushibunniii - Ayaka",
            "author": {"name": "Hakase", "screen_name": "hakase_don"},
            "media": {"videos": videos},
        },
    }


def test_tweet_id_and_video_index_are_read_from_the_link() -> None:
    """…/video/2 points at the second video of the tweet."""
    assert tweet_id_of(URL) == "2124679054599369125"
    assert video_index_of(URL) == 0
    assert video_index_of(URL.replace("/video/1", "/video/2")) == 1
    assert video_index_of("https://x.com/a/status/1669888830126841857") == 0
    assert tweet_id_of("https://x.com/a") is None


def test_video_hidden_from_guests_is_taken_from_fxtwitter() -> None:
    """Prod 23.11: yt-dlp found no video in this tweet, FxTwitter has the mp4."""
    info = fxtwitter_info(_payload(), URL)

    assert info is not None
    assert info["id"] == "2124679054599369125"
    assert info["url"].endswith("/1/vid/avc1/1280x720/a.mp4")
    assert info["title"] == "Sushibunniii - Ayaka"
    assert (info["width"], info["height"], info["duration"]) == (1280, 720, 516.808)
    assert info["webpage_url"] == URL


def test_second_video_of_a_tweet_gets_its_own_id() -> None:
    """Two videos of one tweet must not share a cache record."""
    info = fxtwitter_info(_payload(2), URL.replace("/video/1", "/video/2"))

    assert info is not None
    assert info["id"] == "2124679054599369125_2"
    assert "/2/vid/" in info["url"]


def test_tweet_without_video_gives_nothing() -> None:
    """A text or photo tweet still gets the fixupx link."""
    payload = _payload()
    payload["tweet"]["media"] = {"photos": [{"url": "https://pbs.twimg.com/a.jpg"}]}

    assert fxtwitter_info(payload, URL) is None
    assert fxtwitter_info({"code": 404, "message": "NOT_FOUND"}, URL) is None


def test_multi_line_title_gives_a_one_line_file_name() -> None:
    """Dev 23.11: a tweet's line break in the file name broke the upload."""
    from saver_backend.services.downloaders.schema import VideoDTO

    video = VideoDTO(url=URL, source_id="1", title="first line\nsecond\r\n\tthird")

    assert not any(ord(char) < 32 for char in video.filename)
    assert "first line" in video.filename


PHOTO_URL = "https://x.com/hypetribeng/status/2130732691389923351"


def _photo_payload(count: int) -> dict[str, Any]:
    photos = [
        {"type": "photo", "url": f"https://pbs.twimg.com/media/P{n}.jpg?name=orig"}
        for n in range(1, count + 1)
    ]
    return {"code": 200, "tweet": {"text": "Seyi Vibez", "media": {"photos": photos}}}


def test_photos_of_a_tweet_are_read_at_large_size() -> None:
    """Prod 09.12: a tweet with 3 photos and no video got the fixupx link."""
    links, text = fxtwitter_photos(_photo_payload(3), PHOTO_URL)

    assert links == [
        f"https://pbs.twimg.com/media/P{n}.jpg?name=large" for n in (1, 2, 3)
    ]
    assert text == "Seyi Vibez"


def test_photo_link_gives_only_that_photo() -> None:
    """…/photo/2 asks for the second photo of the tweet."""
    links, _ = fxtwitter_photos(_photo_payload(3), f"{PHOTO_URL}/photo/2")

    assert links == ["https://pbs.twimg.com/media/P2.jpg?name=large"]


def test_tweet_without_photos_gives_no_links() -> None:
    """A text tweet still gets the fixupx link."""
    assert fxtwitter_photos({"tweet": {"text": "hi", "media": {}}}, PHOTO_URL)[0] == []
    assert fxtwitter_photos({"code": 404}, PHOTO_URL)[0] == []


def _controller(url: str, inline: str | None = None) -> Any:
    controller: Any = object.__new__(XYdlController)
    controller._resolution = MagicMock(url=url)  # noqa: SLF001
    controller._inline_query_id = inline  # noqa: SLF001
    controller._telegram_id = 1  # noqa: SLF001
    controller._message_id = 5  # noqa: SLF001
    controller._proxy = ""  # noqa: SLF001
    controller._telegram_bot_controller = MagicMock(  # noqa: SLF001
        send_finish_downloading_photo=AsyncMock(),
        send_finish_downloading_group=AsyncMock(),
    )
    controller._create_history_entry = AsyncMock()  # noqa: SLF001
    controller._send_fallback_link = AsyncMock()  # noqa: SLF001
    return controller


async def _run(controller: Any, payload: dict[str, Any] | None) -> Any:
    failure = AsyncMock(side_effect=DownloadError("No video could be found"))
    with (
        patch.object(YtDlpController, "get_video_info", failure),
        patch.object(
            XYdlController, "_fxtwitter_payload", AsyncMock(return_value=payload)
        ),
    ):
        return await controller.get_video_info(controller._resolution.url)  # noqa: SLF001


@pytest.mark.anyio
async def test_photo_tweet_is_sent_as_an_album() -> None:
    """Several photos go as an album with the tweet text, no fixupx link."""
    controller = _controller(PHOTO_URL)

    assert await _run(controller, _photo_payload(3)) is None

    bot = controller._telegram_bot_controller  # noqa: SLF001
    bot.send_finish_downloading_group.assert_awaited_once()
    kwargs = bot.send_finish_downloading_group.await_args.kwargs
    assert kwargs["files"][0].media_url.endswith("P1.jpg?name=large")
    assert kwargs["description"] == "Seyi Vibez"
    assert kwargs["message_id"] == 5
    controller._send_fallback_link.assert_not_awaited()  # noqa: SLF001
    controller._create_history_entry.assert_awaited_once()  # noqa: SLF001


@pytest.mark.anyio
async def test_single_photo_tweet_is_sent_as_a_photo() -> None:
    """One photo goes as a photo."""
    controller = _controller(PHOTO_URL)

    await _run(controller, _photo_payload(1))

    bot = controller._telegram_bot_controller  # noqa: SLF001
    bot.send_finish_downloading_photo.assert_awaited_once()
    bot.send_finish_downloading_group.assert_not_awaited()
    controller._send_fallback_link.assert_not_awaited()  # noqa: SLF001


@pytest.mark.anyio
async def test_text_tweet_and_inline_mode_keep_the_fixupx_link() -> None:
    """No photos, no FxTwitter answer or inline mode: the link as before."""
    for controller, payload in (
        (_controller(PHOTO_URL), {"tweet": {"text": "hi"}}),
        (_controller(PHOTO_URL), None),
        (_controller(PHOTO_URL, inline="q"), _photo_payload(2)),
    ):
        assert await _run(controller, payload) is None
        controller._send_fallback_link.assert_awaited_once()  # noqa: SLF001
        controller._telegram_bot_controller.send_finish_downloading_group.assert_not_awaited()  # noqa: SLF001


def test_tweet_with_two_videos_gives_one_video() -> None:
    """Prod 09-10.12: yt-dlp's playlist of two videos broke the download."""
    playlist = {"_type": "playlist", "entries": [{"id": "a"}, {"id": "b"}]}
    url = "https://x.com/itzbasito/status/2130527596274430362"

    assert _controller(url)._prepare_info(playlist) == {"id": "a"}  # noqa: SLF001
    assert _controller(f"{url}/video/2")._prepare_info(playlist) == {"id": "b"}  # noqa: SLF001
    assert _controller(f"{url}/video/9")._prepare_info(playlist) == {"id": "a"}  # noqa: SLF001
    assert _controller(url)._prepare_info({"id": "c"}) == {"id": "c"}  # noqa: SLF001


VX_ANSWER: dict[str, Any] = {
    "tweetID": "2132497051951013974",
    "text": "Oh Lord Have Mercy",
    "user_name": "Unstoppable Dj Cyber",
    "user_screen_name": "DjcyberMedia",
    "media_extended": [
        {
            "type": "video",
            "url": "https://video.twimg.com/amplify_video/1/vid/avc1/676x1202/a.mp4",
            "size": {"width": 676, "height": 1202},
            "duration_millis": 16833,
            "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
        },
        {"type": "image", "url": "https://pbs.twimg.com/media/P1.jpg"},
    ],
}


def test_vxtwitter_answer_gives_the_video_and_photos() -> None:
    """Prod 15.12: FxTwitter 404, vxTwitter has the tweet."""
    from saver_backend.services.downloaders.x_ydl_source import (
        payload_from_vxtwitter,
    )

    payload = payload_from_vxtwitter(VX_ANSWER)
    assert payload is not None
    url = "https://x.com/DjcyberMedia/status/2132497051951013974"

    info = fxtwitter_info(payload, url)
    assert info is not None
    assert info["url"].endswith("/676x1202/a.mp4")
    assert (info["width"], info["height"], info["duration"]) == (676, 1202, 16.833)
    assert info["title"] == "Oh Lord Have Mercy"
    assert info["uploader_id"] == "DjcyberMedia"
    links, _ = fxtwitter_photos(payload, url)
    assert links == ["https://pbs.twimg.com/media/P1.jpg?name=large"]
    assert payload_from_vxtwitter({"error": "not found"}) is None


@pytest.mark.anyio
async def test_fxtwitter_404_falls_back_to_vxtwitter() -> None:
    """FxTwitter's 404 no longer ends with the fixupx link."""
    import httpx

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.fxtwitter.com":
            return httpx.Response(404, json={"code": 404})
        return httpx.Response(200, json=VX_ANSWER)

    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        return real_client(transport=httpx.MockTransport(answer), **kwargs)

    controller = _controller("https://x.com/DjcyberMedia/status/2132497051951013974")
    with patch(
        "saver_backend.services.downloaders.x_ydl_source.AsyncClient",
        client,
    ):
        payload = await controller._fxtwitter_payload()  # noqa: SLF001

    assert payload is not None
    assert payload["tweet"]["media"]["videos"][0]["width"] == 676

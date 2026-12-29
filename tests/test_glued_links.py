"""Links glued together or with something typed after them (prod 15-22.12)."""

import pytest

from saver_backend.entities.enums import InstagramContentTypeEnum, SourceEnum
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.glued_links import first_link
from saver_backend.services.link_unwrap import wrapped_link


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://vt.tiktok.com/ZSGakkKAU/https://vt.tiktok.com/ZSGakkKAU/",
            "https://vt.tiktok.com/ZSGakkKAU/",
        ),
        (
            "https://vt.tiktok.com/ZSGHnSX66/https://vt.tiktok.com/ZSGHnjf8X/",
            "https://vt.tiktok.com/ZSGHnSX66/",
        ),
        (
            (
                "https://vm.tiktok.com/ZN8Vuw4oA/https://vm.tiktok.com/ZN8Vuw4oA/"
                "https://vm.tiktok.com/ZN8Vuw4oA/"
            ),
            "https://vm.tiktok.com/ZN8Vuw4oA/",
        ),
        (
            "https://www.instagram.com/share/FN-qisDxahttps://www.instagram.com/share/FN-qisDxa",
            "https://www.instagram.com/share/FN-qisDxa",
        ),
        (
            "https://youtu.be/CEDLKb3fYab?si=HDip0NaQzKhttps://youtu.be/CEDLKb3fYab?si=HDip0NaQzK",
            "https://youtu.be/CEDLKb3fYab?si=HDip0NaQzK",
        ),
        # a link in a parameter and a link of another site stay as they are
        (
            "https://www.google.com/url?q=https://www.google.com/x",
            "https://www.google.com/url?q=https://www.google.com/x",
        ),
        (
            "https://web.archive.org/web/2020/https://vt.tiktok.com/ZSGakkKAU/",
            "https://web.archive.org/web/2020/https://vt.tiktok.com/ZSGakkKAU/",
        ),
        ("https://vt.tiktok.com/ZSGakkKAU/", "https://vt.tiktok.com/ZSGakkKAU/"),
    ],
)
def test_first_link(url: str, expected: str) -> None:
    """Only a link of the same site glued straight after is cut off."""
    assert first_link(url) == expected


@pytest.mark.parametrize(
    ("text", "source", "expected_url"),
    [
        (
            "https://vt.tiktok.com/ZSGHnSX66/https://vt.tiktok.com/ZSGHnjf8X/",
            SourceEnum.TIKTOK,
            "https://vt.tiktok.com/ZSGHnSX66/",
        ),
        (
            "https://vt.tiktok.com/ZSGuFQmeS/l",
            SourceEnum.TIKTOK,
            "https://vt.tiktok.com/ZSGuFQmeS/",
        ),
        (
            "https://vt.tiktok.com/ZSGs6mPYV/ф",
            SourceEnum.TIKTOK,
            "https://vt.tiktok.com/ZSGs6mPYV/",
        ),
        (
            "https://www.youtube.com/watch%3Fv%3DYzXk3Aqnthg%26xstg%3DCAM&sa=U&ved=2ah",
            SourceEnum.YOUTUBE_VIDEO_YDL,
            "https://youtu.be/YzXk3Aqnthg",
        ),
        (
            "https://www.instagram.com/video/DhMi7wdgHLL/?cnvx=MXQwNHAzMnJzMmR1Yw==",
            SourceEnum.INSTAGRAM_INDOWN,
            "https://www.instagram.com/reel/DhMi7wdgHLL/",
        ),
        (
            "https://www.instagram.com/reel/DaZQVx_o2Ww/bqrl=cm9td3NncGN4dDB",
            SourceEnum.INSTAGRAM_INDOWN,
            "https://www.instagram.com/reel/DaZQVx_o2Ww/",
        ),
        (
            "смотри https://youtu.be/CEDLKb3fYab?si=xhttps://youtu.be/CEDLKb3fYab?si=x",
            SourceEnum.YOUTUBE_VIDEO_YDL,
            "https://youtu.be/CEDLKb3fYab",
        ),
    ],
)
def test_resolved(text: str, source: SourceEnum, expected_url: str) -> None:
    """Glued and tailed links resolve to the first clean link."""
    resolution = SourceResolver().resolve(text)
    assert resolution.source == source
    assert resolution.url == expected_url


def test_instagram_video_is_reel() -> None:
    """instagram.com/video/<code>/ is the reel <code>."""
    resolution = SourceResolver().resolve(
        "https://www.instagram.com/video/DhON8qnCS2v/"
    )
    assert resolution.metadata["type"] == InstagramContentTypeEnum.REELS
    assert resolution.metadata["code"] == "DhON8qnCS2v"


def test_tiktok_profile_stays_unsupported() -> None:
    """Short-link tails are taken only on the short-link hosts."""
    resolution = SourceResolver().resolve("https://www.tiktok.com/discover/ab")
    assert resolution.source == SourceEnum.UNSUPPORTED


def test_glued_share_link_is_unwrapped() -> None:
    """A glued Instagram share link is unwrapped as the first one."""
    text = "https://www.instagram.com/share/FN-qisDxahttps://www.instagram.com/share/FN-qisDxa"
    assert wrapped_link(text) == "https://www.instagram.com/share/FN-qisDxa"

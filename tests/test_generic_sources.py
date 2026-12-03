import pytest

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.language_resolver import LanguageResolver


@pytest.mark.parametrize(
    ("url", "kind", "code"),
    [
        (
            "https://clips.twitch.tv/FaintLightGullWholeWheat",
            "twitch_clip",
            "FaintLightGullWholeWheat",
        ),
        (
            "https://www.twitch.tv/vanillatv/clip/FaintLightGullWholeWheat?a=1",
            "twitch_clip",
            "FaintLightGullWholeWheat",
        ),
        ("https://m.twitch.tv/videos/2345678901", "twitch_video", "2345678901"),
        (
            "https://medal.tv/games/fortnite/clips/nZ5tEUUDrQXVFWx2g?invite=cr-abc",
            "medal_clip",
            "nZ5tEUUDrQXVFWx2g",
        ),
        (
            "https://medal.tv/ru/clips/nZ5tEUUDrQXVFWx2g",
            "medal_clip",
            "nZ5tEUUDrQXVFWx2g",
        ),
    ],
)
def test_single_videos_of_twitch_and_medal_are_taken(
    url: str,
    kind: str,
    code: str,
) -> None:
    """These links were answered «not supported» although yt-dlp reads them."""
    resolution = SourceResolver().resolve(url)

    assert resolution.source == SourceEnum.GENERIC_YDL
    assert resolution.metadata["type"] == kind
    assert resolution.metadata["code"] == code


@pytest.mark.parametrize(
    "url",
    [
        "https://www.twitch.tv/vanillatv",
        "https://www.twitch.tv/directory/game/Fortnite",
        "https://medal.tv/games/fortnite",
        "https://clips.twitch.tv/a/b",
    ],
)
def test_channels_and_game_pages_are_not_downloads(url: str) -> None:
    """A page without one video stays «not supported»."""
    assert SourceResolver().resolve(url).source == SourceEnum.UNSUPPORTED


@pytest.mark.parametrize("code", ["kk", "fa", "ar", "he", "en", "ru"])
def test_language_has_a_flag(code: str) -> None:
    """Dubbed videos listed Kazakh and Persian tracks without a flag."""
    assert LanguageResolver(code).flag_name


SPOTLIGHT = "W7_EDlXWTBiXAEEniNoMPwAAYdWVydnp4eG1yAZtG6KM6AZtG6JoVAAAAAQ"


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.snapchat.com/spotlight/{SPOTLIGHT}?share_id=X&locale=en",
        f"https://www.snapchat.com/@jjeelliill/spotlight/{SPOTLIGHT}?type=t2",
        f"https://story.snapchat.com/o/{SPOTLIGHT}?invite_id=5imZnNG6",
    ],
)
def test_snapchat_spotlight_is_taken(url: str) -> None:
    """Prod 26.11-03.12: 40 Snapchat links were answered «not supported»."""
    resolution = SourceResolver().resolve(url)
    assert resolution.source == SourceEnum.GENERIC_YDL
    assert resolution.url == f"https://www.snapchat.com/@snapchat/spotlight/{SPOTLIGHT}"
    assert resolution.metadata == {"type": "snapchat_spotlight", "code": SPOTLIGHT}


@pytest.mark.parametrize(
    "url",
    [
        "https://www.snapchat.com/add/someone",
        "https://share.snapchat.com/m/jpzI-9HqRlyQgeXmA7lrCgGiHrwgbXubvWRWENPSBdc",
    ],
)
def test_snapchat_profiles_and_memories_are_not_taken(url: str) -> None:
    """A profile is not one video; a memory is private."""
    assert SourceResolver().resolve(url).source == SourceEnum.UNSUPPORTED


@pytest.mark.anyio
async def test_snapchat_file_gets_mp4_and_a_title() -> None:
    """The file address ends with a code that yt-dlp took for the extension."""
    from unittest.mock import AsyncMock, MagicMock

    from saver_backend.entities.resolution import Resolution
    from saver_backend.services.downloaders.generic_ydl_source import (
        GenericYdlController,
    )

    controller = GenericYdlController(
        resolution=Resolution(
            source=SourceEnum.GENERIC_YDL,
            url=f"https://www.snapchat.com/spotlight/{SPOTLIGHT}",
            metadata={"type": "snapchat_spotlight", "code": SPOTLIGHT},
        ),
        telegram_bot_controller=MagicMock(),
        telegram_id=1,
        user_dao=AsyncMock(),
        history_dao=AsyncMock(),
        cache_dao=AsyncMock(),
        message_id=1,
    )
    info = controller._prepare_info(  # noqa: SLF001
        {
            "ext": "IRZXSOY",
            "title": "26.7K likes, 138 comments | 💔 (@jjeelliill",
            "fulltitle": "26.7K likes, 138 comments | 💔 (@jjeelliill",
            "formats": [{"format_id": "0", "ext": "IRZXSOY"}],
            "thumbnails": [{"id": "0", "url": "https://cf-st.sc-cdn.net/d/x?uc=46"}],
        },
    )
    assert info["ext"] == "mp4"
    assert info["formats"][0]["ext"] == "mp4"
    # Dev 03.12: the cover kept the code for an extension and yt-dlp refused it
    assert info["thumbnails"][0]["ext"] == "jpg"
    assert info["title"] == "Spotlight by @jjeelliill"
    assert info["fulltitle"] == "Spotlight by @jjeelliill"
    await controller.close()

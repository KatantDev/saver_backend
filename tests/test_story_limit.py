"""Daily limit of Instagram stories (prod 12-26.12: one script, 3 656 requests)."""

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.utils.i18n import I18n
from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po
from redis.asyncio import ConnectionPool, Redis

from saver_backend.entities.enums import InstagramContentTypeEnum, SourceEnum
from saver_backend.entities.resolution import Resolution
from saver_backend.services import story_limit
from saver_backend.services.telegram.bot_controller import TelegramBotController
from saver_backend.task_manager import tasks

LOCALES = Path(__file__).resolve().parent.parent / "locales"
DAY = story_limit.WINDOW_SECONDS


def _story(
    kind: Any = "stories",
    source: SourceEnum = SourceEnum.INSTAGRAM_INDOWN,
) -> Resolution:
    return Resolution(
        source=source,
        url="https://www.instagram.com/stories/someone/3790000000000000000/",
        metadata={"type": kind, "code": "3790000000000000000"},
    )


@pytest.mark.parametrize(
    ("resolution", "expected"),
    [
        (_story(), True),
        (_story(InstagramContentTypeEnum.STORIES), True),
        (_story("highlights"), True),
        (_story("stories", SourceEnum.INSTAGRAM_INSTALOADER), True),
        (_story("reels"), False),
        (_story("post"), False),
        (_story("stories", SourceEnum.TIKTOK), False),
    ],
)
def test_only_stories_and_highlights_are_limited(
    resolution: Resolution,
    expected: bool,
) -> None:
    """Videos, reels and posts of Instagram are not counted."""
    assert story_limit.is_story(resolution) is expected


@pytest.mark.anyio
async def test_fifty_a_day_then_the_wait_until_the_oldest_leaves(
    fake_redis_pool: ConnectionPool,
) -> None:
    """The 51st story in 24 hours is refused; the wait is to the oldest + 24 h."""
    redis = Redis(connection_pool=fake_redis_pool)
    start = 1_000_000.0
    for n in range(story_limit.STORY_LIMIT):
        assert await story_limit.take_story_slot(redis, 1, now=start + n * 60) == 0

    later = start + 3600 * 5
    wait = await story_limit.take_story_slot(redis, 1, now=later)

    assert wait == int(start + DAY - later)
    # another user is not affected
    assert await story_limit.take_story_slot(redis, 2, now=later) == 0


@pytest.mark.anyio
async def test_refusals_are_not_counted_and_the_window_slides(
    fake_redis_pool: ConnectionPool,
) -> None:
    """A script hammering the bot does not push its own wait further."""
    redis = Redis(connection_pool=fake_redis_pool)
    start = 2_000_000.0
    for n in range(story_limit.STORY_LIMIT):
        await story_limit.take_story_slot(redis, 1, now=start + n)
    for n in range(100):
        assert await story_limit.take_story_slot(redis, 1, now=start + 100 + n)

    # the first request left the window: one more story goes through
    assert await story_limit.take_story_slot(redis, 1, now=start + DAY + 0.5) == 0
    assert await story_limit.take_story_slot(redis, 1, now=start + DAY + 0.6) > 0


@pytest.mark.parametrize(
    ("seconds", "parts"),
    [(19_200, (5, 20)), (19_201, (5, 21)), (60, (0, 1)), (3600, (1, 0))],
)
def test_wait_is_rounded_up_to_a_minute(seconds: int, parts: tuple[int, int]) -> None:
    """«Try again in 0 min» is never shown."""
    assert story_limit.wait_parts(seconds) == parts


@pytest.mark.parametrize(
    ("locale", "seconds", "text"),
    [
        (
            "en",
            19_200,
            (
                "You've reached today's limit for Instagram stories: up to 50 a day. "
                "Try again in 5 h 20 min. "
                "Instagram videos, reels and posts still download as usual."
            ),
        ),
        (
            "ru",
            1_500,
            (
                "Лимит сторис Instagram на сегодня исчерпан: можно скачать не больше "
                "50 в сутки. Попробуйте снова через 25 мин. Видео, рилсы и посты "
                "из Instagram скачиваются как обычно."
            ),
        ),
    ],
)
def test_limit_text_in_the_users_language(
    locale: str,
    seconds: int,
    text: str,
    tmp_path: Path,
) -> None:
    """The text agreed on 26.12, with the wait of this user."""
    controller = MagicMock(spec=TelegramBotController)
    controller.language = locale
    # CI has no compiled catalogs: the .po files are compiled here
    for language in ("en", "ru"):
        folder = tmp_path / language / "LC_MESSAGES"
        folder.mkdir(parents=True)
        source = LOCALES / language / "LC_MESSAGES" / "messages.po"
        with source.open("rb") as po, (folder / "messages.mo").open("wb") as mo:
            write_mo(mo, read_po(po))
    i18n = I18n(path=tmp_path, default_locale="en", domain="messages")

    with i18n.context():
        result = TelegramBotController.story_limit_text(controller, seconds, locale)

    assert result == text


def _state(wait: int) -> MagicMock:
    state = MagicMock()
    state.telegram_bot_controller.take_story_slot = AsyncMock(return_value=wait)
    state.telegram_bot_controller.send_story_limit = AsyncMock(
        side_effect=lambda *_a, **_kw: story_limit_mark(),
    )
    state.telegram_bot_controller.answer_inline_query_error = AsyncMock()
    state.telegram_bot_controller.story_limit_text = MagicMock(return_value="limit")
    return state


def story_limit_mark() -> None:
    """What send_story_limit does to the request's failure mark."""
    tasks.failure_log.mark_failed("story_limit")


def _db(lang: str = "en") -> MagicMock:
    db = MagicMock()
    db.user_dao.get_by_id = AsyncMock(return_value=MagicMock(lang=lang))
    db.session.rollback = AsyncMock()
    db.failed_request_dao.create = AsyncMock()
    return db


@pytest.mark.anyio
async def test_story_within_the_limit_goes_on() -> None:
    """Nothing is sent or recorded while the user is under the limit."""
    state, db = _state(0), _db()

    refused = await tasks._over_story_limit(state, db, _story(), 1)  # noqa: SLF001

    assert refused is False
    state.telegram_bot_controller.send_story_limit.assert_not_awaited()
    db.failed_request_dao.create.assert_not_awaited()


@pytest.mark.anyio
async def test_story_over_the_limit_is_answered_and_recorded() -> None:
    """The user gets the limit text; failed_request keeps reason story_limit."""
    state, db = _state(19_200), _db("ru")

    refused = await tasks._over_story_limit(state, db, _story(), 6381263947)  # noqa: SLF001

    assert refused is True
    state.telegram_bot_controller.send_story_limit.assert_awaited_once_with(
        6381263947,
        19_200,
        "ru",
    )
    record = db.failed_request_dao.create.await_args.kwargs
    assert record["reason"] == "story_limit"
    assert record["stage"] == "story_limit"
    assert record["telegram_id"] == 6381263947


@pytest.mark.anyio
async def test_inline_story_over_the_limit_gets_the_text_inline() -> None:
    """Inline the refusal is an inline answer, recorded as story_limit too."""
    state, db = _state(600), _db()

    refused = await tasks._over_story_limit(  # noqa: SLF001
        state,
        db,
        _story(),
        1,
        inline_query_id="q1",
    )

    assert refused is True
    state.telegram_bot_controller.answer_inline_query_error.assert_awaited_once_with(
        "q1",
        error_text="limit",
    )
    assert db.failed_request_dao.create.await_args.kwargs["reason"] == "story_limit"


@pytest.mark.anyio
async def test_reels_are_never_checked() -> None:
    """A reel does not touch the counter at all."""
    state, db = _state(19_200), _db()

    refused = await tasks._over_story_limit(state, db, _story("reels"), 1)  # noqa: SLF001

    assert refused is False
    state.telegram_bot_controller.take_story_slot.assert_not_awaited()

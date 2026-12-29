"""Daily report of the Instagram story limit for Saver [DEV] (Bulat, 26.12)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from saver_backend.db.dao.failed_request_dao import FailedRequestDAO
from saver_backend.db.dao.user_dao import UserDAO
from saver_backend.entities.enums import SourceEnum
from saver_backend.services import story_limit
from saver_backend.task_manager import tasks


def test_period_is_yesterday_in_almaty() -> None:
    """At 05:00 UTC on 27.12 (10:00 Almaty) the report is for 26.12."""
    start, end = story_limit.report_period(datetime(2026, 12, 27, 5, tzinfo=UTC))

    assert start == datetime(2026, 12, 25, 19, tzinfo=UTC)
    assert end - start == timedelta(days=1)
    assert f"{start.astimezone(story_limit.REPORT_TIMEZONE):%d.%m}" == "26.12"


def test_report_when_nobody_reached_the_limit() -> None:
    """One line when there were no refusals."""
    day = datetime(2026, 12, 26, tzinfo=story_limit.REPORT_TIMEZONE)

    assert story_limit.report_text(day, []) == (
        "Saver, лимит сторис Instagram (50 в сутки), 26.12: никто не упёрся."
    )


def test_report_lists_users_with_names_and_counts() -> None:
    """A nick if there is one, else the first name, else only the id."""
    day = datetime(2026, 12, 26, tzinfo=story_limit.REPORT_TIMEZONE)
    rows = [
        (6381263947, "eslam_elshereef", "Eslam", 213),
        (2, None, "A<b>", 3),
        (3, None, None, 1),
    ]

    assert story_limit.report_text(day, rows).split("\n") == [
        "Saver, лимит сторис Instagram (50 в сутки), 26.12",
        "Упёрлись: 3 польз., отказов всего 217.",
        "- @eslam_elshereef (6381263947): 213 отказов",
        "- A&lt;b&gt; (2): 3 отказов",
        "- 3: 1 отказов",
    ]


def test_long_report_is_cut_after_twenty_users() -> None:
    """The rest is one line with the number of users and refusals."""
    day = datetime(2026, 12, 26, tzinfo=story_limit.REPORT_TIMEZONE)
    rows = [(n, f"u{n}", None, 2) for n in range(25)]

    lines = story_limit.report_text(day, rows).split("\n")

    assert len(lines) == 2 + 20 + 1
    assert lines[-1] == "и ещё 5 польз., 10 отказов"


@pytest.mark.anyio
@pytest.mark.parametrize(("environment", "sent"), [("prod", True), ("dev", False)])
async def test_report_is_sent_from_prod_only(environment: str, sent: bool) -> None:
    """The dev bot does not post its own report into the team chat."""
    state = MagicMock()
    state.telegram_bot_controller.send_report = AsyncMock()
    db = MagicMock()
    db.failed_request_dao.get_users_by_reason = AsyncMock(
        return_value=[(1, "user", "U", 4)],
    )

    with (
        patch.object(tasks.settings, "environment", environment),
        patch.object(tasks.settings, "story_limit_report_chat_id", -100500),
    ):
        await tasks.story_limit_report_task(state=state, db=db)

    if not sent:
        state.telegram_bot_controller.send_report.assert_not_awaited()
        return
    kwargs = state.telegram_bot_controller.send_report.await_args.kwargs
    assert kwargs["chat_id"] == -100500
    assert "- @user (1): 4 отказов" in kwargs["text"]
    reason = db.failed_request_dao.get_users_by_reason.await_args.args[0]
    assert reason == "story_limit"


@pytest.mark.anyio
async def test_dao_counts_refusals_per_user_in_the_period(
    dbsession: AsyncSession,
) -> None:
    """Only story_limit refusals of the period, joined with the user's names."""
    await UserDAO(dbsession).create(
        telegram_id=7001,
        first_name="Eslam",
        last_name=None,
        username="eslam",
        language_code="en",
    )
    dao = FailedRequestDAO(dbsession)
    for reason in ("story_limit", "story_limit", "not_found"):
        await dao.create(
            telegram_id=7001,
            source=SourceEnum.INSTAGRAM_INDOWN,
            host="instagram.com",
            url="https://www.instagram.com/stories/x/1/",
            stage="story_limit",
            reason=reason,
        )
    await dao.create(
        telegram_id=7002,
        source=SourceEnum.INSTAGRAM_INDOWN,
        host="instagram.com",
        url="https://www.instagram.com/stories/y/2/",
        stage="story_limit",
        reason="story_limit",
    )
    now = datetime.now(UTC)

    rows = await dao.get_users_by_reason(
        "story_limit",
        created_after=now - timedelta(hours=1),
        created_before=now + timedelta(hours=1),
    )
    old = await dao.get_users_by_reason(
        "story_limit",
        created_after=now - timedelta(days=2),
        created_before=now - timedelta(days=1),
    )

    assert rows == [(7001, "eslam", "Eslam", 2), (7002, None, None, 1)]
    assert old == []

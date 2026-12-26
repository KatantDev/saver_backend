"""
Daily limit of Instagram stories per user.

Prod 12-26.12: one user's script asked for 3 656 stories of strangers around
the clock (half of them failed), spending the indown.io quota of 50 requests a
day per proxy that everybody shares. The 99th percentile of all users is about
10 links a day for every site together, so 50 stories a day stops only such
scripts.
"""

import html
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from redis.asyncio import Redis

from saver_backend.entities.enums import InstagramContentTypeEnum, SourceEnum
from saver_backend.entities.resolution import Resolution

STORY_LIMIT = 50
# Sliding 24 hours: the user is told when the oldest request leaves the window
WINDOW_SECONDS = 24 * 3600
# The shortest wait shown: «in 0 min» reads as a broken limit
MIN_WAIT_SECONDS = 60

_SOURCES = frozenset({SourceEnum.INSTAGRAM_INDOWN, SourceEnum.INSTAGRAM_INSTALOADER})
_TYPES = frozenset(
    {InstagramContentTypeEnum.STORIES.value, InstagramContentTypeEnum.HIGHLIGHTS.value},
)


def _key(telegram_id: int) -> str:
    return f"story_limit:{telegram_id}"


def is_story(resolution: Resolution) -> bool:
    """
    Tell a story or a highlight of Instagram from other links.

    :param resolution: Resolution of the link.
    :return: True for a story or a highlight.
    """
    kind: Any = resolution.metadata.get("type")
    kind = getattr(kind, "value", kind)
    return resolution.source in _SOURCES and kind in _TYPES


async def take_story_slot(
    redis: Redis,
    telegram_id: int,
    now: float | None = None,
) -> int:
    """
    Count a story request of the user, or refuse it over the limit.

    A refused request is not counted, so the wait shown stays true.

    :param redis: Redis client.
    :param telegram_id: Telegram ID of the user.
    :param now: Current time, for tests.
    :return: 0 when the request is let through, else seconds to wait.
    """
    now = time.time() if now is None else now
    key = _key(telegram_id)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(key, 0, now - WINDOW_SECONDS)
        pipe.zcard(key)
        pipe.zrange(key, 0, 0, withscores=True)
        _removed, count, oldest = await pipe.execute()
    if count >= STORY_LIMIT:
        oldest_at = oldest[0][1] if oldest else now
        return max(MIN_WAIT_SECONDS, int(oldest_at + WINDOW_SECONDS - now))
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zadd(key, {f"{now}:{uuid.uuid4().hex[:8]}": now})
        pipe.expire(key, WINDOW_SECONDS)
        await pipe.execute()
    return 0


def wait_parts(seconds: int) -> tuple[int, int]:
    """
    Hours and minutes of a wait, minutes rounded up.

    :param seconds: The wait.
    :return: Hours and minutes.
    """
    minutes = -(-seconds // 60)
    return divmod(minutes, 60)


# The daily report of who reached the limit (Bulat 26.12: «we need to see how
# many users reach the limit») goes to the team chat Saver [DEV] at 10:00 Almaty
REPORT_TIMEZONE = timezone(timedelta(hours=5))
REPORT_MAX_USERS = 20


def report_period(now: datetime) -> tuple[datetime, datetime]:
    """
    The previous day in Almaty time.

    :param now: Current time with a time zone.
    :return: Start and end of the day, the end excluded.
    """
    today = now.astimezone(REPORT_TIMEZONE).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    return today - timedelta(days=1), today


def report_text(
    day: datetime,
    rows: list[tuple[int, str | None, str | None, int]],
) -> str:
    """
    Text of the daily report: who reached the story limit and how often.

    :param day: The day of the report.
    :param rows: (telegram_id, username, first_name, refusals), most first.
    :return: HTML text for Telegram.
    """
    head = f"Saver, лимит сторис Instagram ({STORY_LIMIT} в сутки), {day:%d.%m}"
    if not rows:
        return f"{head}: никто не упёрся."
    total = sum(row[3] for row in rows)
    lines = [head, f"Упёрлись: {len(rows)} польз., отказов всего {total}."]
    for telegram_id, username, first_name, refusals in rows[:REPORT_MAX_USERS]:
        if username:
            who = f"@{html.escape(username)} ({telegram_id})"
        elif first_name:
            who = f"{html.escape(first_name)} ({telegram_id})"
        else:
            who = str(telegram_id)
        lines.append(f"- {who}: {refusals} отказов")
    rest = rows[REPORT_MAX_USERS:]
    if rest:
        lines.append(
            f"и ещё {len(rest)} польз., {sum(row[3] for row in rest)} отказов",
        )
    return "\n".join(lines)

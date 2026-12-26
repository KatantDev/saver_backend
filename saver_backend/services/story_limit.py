"""
Daily limit of Instagram stories per user.

Prod 12-26.12: one user's script asked for 3 656 stories of strangers around
the clock (half of them failed), spending the indown.io quota of 50 requests a
day per proxy that everybody shares. The 99th percentile of all users is about
10 links a day for every site together, so 50 stories a day stops only such
scripts.
"""

import time
import uuid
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

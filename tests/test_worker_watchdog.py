import json
from typing import Any

import pytest

from saver_backend.services import worker_watchdog as wd


class FakeRedis:
    """Broker database with a queue of a given length."""

    def __init__(self, queue_length: int) -> None:
        self.queue_length = queue_length
        self.marks: dict[str, str] = {}

    def llen(self, name: str) -> int:
        """Queue length."""
        assert name == wd.QUEUE_KEY
        return self.queue_length

    def set(self, name: str, value: str, ex: int) -> None:
        """Keep the mark."""
        self.marks[name] = value


def _idle(seconds: float) -> wd.Heartbeat:
    beat = wd.Heartbeat()
    beat.last_start -= seconds
    return beat


@pytest.mark.parametrize(
    ("queue_length", "idle", "stalled"),
    [
        (0, 3600, False),  # nothing to do at night
        (40, 60, False),  # busy, tasks still start
        (40, wd.STALL_SECONDS, True),  # prod 18.12: queue grows, nothing starts
    ],
)
def test_is_stalled(queue_length: int, idle: float, stalled: bool) -> None:
    """Stuck only when tasks wait and none starts."""
    assert wd.is_stalled(queue_length, idle) is stalled


def test_stuck_worker_leaves_a_mark_and_exits() -> None:
    """Prod 18.12: the process ends and the next one can report it."""
    redis = FakeRedis(queue_length=57)
    exits: list[int] = []

    assert wd.check_once(redis, _idle(wd.STALL_SECONDS + 1), exits.append)

    assert exits == [1]
    mark = json.loads(redis.marks[wd.STALL_MARK_KEY])
    assert mark["queue_length"] == 57
    assert mark["idle_seconds"] >= wd.STALL_SECONDS


def test_working_worker_is_left_alone() -> None:
    """A busy worker that still starts tasks is not touched."""
    redis = FakeRedis(queue_length=57)
    exits: list[int] = []

    assert not wd.check_once(redis, _idle(10), exits.append)

    assert exits == []
    assert redis.marks == {}


def test_exits_even_if_the_mark_cannot_be_written() -> None:
    """Restart matters more than the report."""

    class BrokenSet(FakeRedis):
        def set(self, name: str, value: str, ex: int) -> None:
            """Redis is down."""
            raise ConnectionError("redis is down")

    exits: list[int] = []
    wd.check_once(BrokenSet(5), _idle(wd.STALL_SECONDS), exits.append)

    assert exits == [1]


def test_task_start_feeds_the_heartbeat(monkeypatch: Any) -> None:
    """Every task start resets the idle time."""
    beat = _idle(1000)
    monkeypatch.setattr(wd, "heartbeat", beat)

    message: Any = object()
    assert wd.TaskStartMiddleware().pre_execute(message) is message

    assert beat.idle_seconds() < 5
    assert beat.started == 1


def test_describe_stall() -> None:
    """The admin chat gets the numbers of the stall."""
    raw = json.dumps(
        {"at": "2026-12-18T05:08:17+00:00", "idle_seconds": 300, "queue_length": 57}
    )
    text = wd.describe_stall(raw)

    assert text is not None
    assert "300 s" in text
    assert "57 tasks" in text
    assert wd.describe_stall(None) is None

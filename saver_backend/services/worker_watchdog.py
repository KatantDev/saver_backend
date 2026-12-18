"""
Restart the worker process when it stops taking tasks.

A worker runs at most 100 tasks at a time. On prod on 18.12 76 requests hung
on a silent SOCKS proxy, the rest of the places filled up and the worker took
no links from 05:03 to 07:17 UTC while the process looked alive: the container
was up, the event loop idle, the queue in Redis growing.

A thread (it works even if the event loop itself is stuck) checks every 30 s:
tasks are waiting in the queue and no task has started for 5 minutes means the
worker is stuck. It leaves a mark in Redis and ends the process; taskiq starts
a new one. The new process finds the mark, logs an error (it goes to the error
journal and the daily digest) and tells the admin chat.
"""

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from taskiq import TaskiqMessage, TaskiqMiddleware

from saver_backend.settings import settings

QUEUE_KEY = "taskiq"
STALL_SECONDS = 5 * 60
CHECK_INTERVAL_SECONDS = 30
STALL_MARK_KEY = "saver:worker_stall"
STALL_MARK_TTL_SECONDS = 7 * 24 * 60 * 60


class SyncRedis(Protocol):
    """The part of the sync Redis client the watchdog uses."""

    def llen(self, name: str) -> Any:
        """Length of a list."""

    def set(self, name: str, value: str, ex: int) -> Any:
        """Set a key with an expiry."""


class Heartbeat:
    """When the worker last started a task."""

    def __init__(self) -> None:
        self.last_start = time.monotonic()
        self.started = 0

    def beat(self) -> None:
        """Note that a task has started."""
        self.last_start = time.monotonic()
        self.started += 1

    def idle_seconds(self) -> float:
        """Seconds since the last task started."""
        return time.monotonic() - self.last_start


heartbeat = Heartbeat()


class TaskStartMiddleware(TaskiqMiddleware):
    """Feeds the heartbeat; runs in the worker before every task."""

    def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        """
        Note the start of a task.

        :param message: Task message, passed on unchanged.
        :return: The same message.
        """
        heartbeat.beat()
        return message


def is_stalled(queue_length: int, idle_seconds: float) -> bool:
    """
    Whether the worker is stuck.

    :param queue_length: Tasks waiting in the queue.
    :param idle_seconds: Seconds since the last task started.
    :return: True when tasks wait and none has started for too long.
    """
    return queue_length > 0 and idle_seconds >= STALL_SECONDS


def check_once(
    redis: SyncRedis,
    beat: Heartbeat,
    exit_process: Callable[[int], None],
) -> bool:
    """
    One check; ends the process when the worker is stuck.

    :param redis: Client of the broker's Redis database.
    :param beat: Heartbeat of this process.
    :param exit_process: Ends the process (os._exit in the worker).
    :return: True when the worker was found stuck.
    """
    queue_length = int(redis.llen(QUEUE_KEY))
    idle = beat.idle_seconds()
    if not is_stalled(queue_length, idle):
        return False
    mark = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "idle_seconds": int(idle),
        "queue_length": queue_length,
        "started": beat.started,
    }
    try:
        redis.set(STALL_MARK_KEY, json.dumps(mark), ex=STALL_MARK_TTL_SECONDS)
    except Exception as error:
        logging.warning("Could not leave the stall mark: %s", error)
    logging.critical(
        "Worker is stuck: no task started for %s s, %s waiting; restarting",
        int(idle),
        queue_length,
    )
    for handler in logging.getLogger().handlers:
        handler.flush()
    exit_process(1)
    return True


def _watch(redis: SyncRedis) -> None:
    while True:
        time.sleep(CHECK_INTERVAL_SECONDS)
        try:
            check_once(redis, heartbeat, os._exit)
        except Exception as error:
            logging.warning("Worker watchdog check failed: %s", error)


def start_watchdog() -> threading.Thread:
    """
    Start the watchdog thread of this worker process.

    :return: The daemon thread.
    """
    from redis import Redis

    redis = Redis.from_url(
        str(settings.redis_url.with_path("/1")),
        socket_timeout=10,
        socket_connect_timeout=10,
    )
    thread = threading.Thread(
        target=_watch,
        args=(redis,),
        name="worker-watchdog",
        daemon=True,
    )
    thread.start()
    return thread


def describe_stall(raw: str | bytes | None) -> str | None:
    """
    Text about the previous restart, from the mark the watchdog left.

    :param raw: Value of the mark in Redis.
    :return: Text for the log and the admin chat, None without a mark.
    """
    if not raw:
        return None
    try:
        mark = json.loads(raw)
    except ValueError:
        return "Worker was restarted by the watchdog (mark unreadable)"
    return (
        f"Worker was restarted by the watchdog at {mark.get('at')} UTC: "
        f"no task started for {mark.get('idle_seconds')} s, "
        f"{mark.get('queue_length')} tasks were waiting"
    )

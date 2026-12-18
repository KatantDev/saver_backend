import logging

from aiogram.utils.i18n import I18n
from redis.asyncio import Redis
from taskiq import TaskiqEvents, TaskiqState

from saver_backend.db.lifespan import init_db, shutdown_db
from saver_backend.services.downloaders.instagram_session import request_session_check
from saver_backend.services.error_journal import start_error_journal, stop_error_journal
from saver_backend.services.telegram.bot_controller import TelegramBotController
from saver_backend.services.telegram.startup_check import get_bot_user
from saver_backend.services.worker_watchdog import (
    STALL_MARK_KEY,
    describe_stall,
    start_watchdog,
)
from saver_backend.settings import settings
from saver_backend.tkq import broker

logging.basicConfig(level=logging.INFO)


@broker.on_event(TaskiqEvents.WORKER_STARTUP)
async def startup(state: TaskiqState) -> None:
    """
    Startup worker.

    :param state: taskiq state.
    """
    session_factory = init_db(state)
    state.error_journal, state.error_journal_task = start_error_journal(
        "worker",
        session_factory,
    )

    i18n = I18n(path="locales", default_locale="en", domain="messages")
    state.i18n = i18n

    telegram_bot_controller = TelegramBotController(i18n=i18n)
    me = await get_bot_user(telegram_bot_controller.bot, "worker")
    state.telegram_bot_controller = telegram_bot_controller
    logging.info(f"Bot {me.username} ({me.full_name}) started.")

    # Log in to Instagram now instead of waiting for the 6-hourly schedule
    try:
        await request_session_check()
    except Exception:
        logging.exception("Could not queue the Instagram session check")

    await _report_previous_stall(telegram_bot_controller)
    start_watchdog()

    logging.info("Taskiq worker startup")


async def _report_previous_stall(controller: TelegramBotController) -> None:
    """Tell the admin chat when the watchdog restarted the previous process."""
    try:
        redis = Redis.from_url(str(settings.redis_url.with_path("/1")))
        try:
            raw = await redis.get(STALL_MARK_KEY)
            if raw:
                await redis.delete(STALL_MARK_KEY)
        finally:
            await redis.aclose()
    except Exception as error:
        logging.warning("Could not read the stall mark: %s", error)
        return
    text = describe_stall(raw)
    if text is None:
        return
    logging.error(text)
    try:
        await controller.send_admin_message(text)
    except Exception as error:
        logging.warning("Could not tell the admin chat about the restart: %s", error)


@broker.on_event(TaskiqEvents.WORKER_SHUTDOWN)
async def shutdown(state: TaskiqState) -> None:
    """
    Shutdown worker.

    :param state: taskiq state.
    """
    if hasattr(state, "error_journal"):
        await stop_error_journal(
            state.error_journal,
            state.error_journal_task,
            state.db_session_factory,
        )
    await shutdown_db(state)

    if hasattr(state, "telegram_bot_controller"):
        await state.telegram_bot_controller.close()

    logging.info("Taskiq worker shutdown")

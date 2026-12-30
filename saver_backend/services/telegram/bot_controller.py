import asyncio
import html
import json
import logging
import os
import tempfile
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Sequence, cast

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    AiogramError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods.send_media_group import MediaUnion
from aiogram.types import (
    Audio,
    FSInputFile,
    InlineQueryResultArticle,
    InlineQueryResultCachedVideo,
    InlineQueryResultsButton,
    InlineQueryResultVideo,
    InputFile,
    InputTextMessageContent,
    Message,
    Update,
    URLInputFile,
    Video,
)
from aiogram.utils.i18n import I18n
from aiogram.utils.media_group import MediaGroupBuilder
from redis.asyncio import Redis
from sentry_sdk import capture_exception, new_scope
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from saver_backend.db.models.cache_model import CacheModel
from saver_backend.entities.enums import ContentTypeEnum
from saver_backend.services import story_limit
from saver_backend.services.consts import TELEGRAM_UPLOAD_LIMIT_BYTES
from saver_backend.services.downloaders.schema import (
    AudioDTO,
    PhotoDTO,
    VideoDTO,
    caption_description,
)
from saver_backend.services.failure_log import mark_failed
from saver_backend.services.i18n import gettext as _
from saver_backend.services.telegram.delivery import DeliveryMiddleware
from saver_backend.services.telegram.retry_after import RetryAfterMiddleware
from saver_backend.services.telegram.upload_session import UploadSession
from saver_backend.services.telegram.video_meta import (
    BrokenCachedVideoError,
    is_broken_video,
)
from saver_backend.settings import settings
from saver_backend.telegram_bot.keyboards import inline
from saver_backend.telegram_bot.middlewares.controller_provider import (
    ControllerProviderMiddleware,
)
from saver_backend.telegram_bot.middlewares.dao_provider import DAOProviderMiddleware
from saver_backend.telegram_bot.middlewares.database import DatabaseProviderMiddleware
from saver_backend.telegram_bot.middlewares.link_unwrap import LinkUnwrapMiddleware
from saver_backend.telegram_bot.middlewares.request_log import RequestLogMiddleware
from saver_backend.telegram_bot.middlewares.user import (
    UserI18nMiddleware,
    UserMiddleware,
)

if TYPE_CHECKING:
    from saver_backend.services.downloaders.youtube_playlist_source import (
        PlaylistPage,
    )

_LANGUAGE: ContextVar[str | None] = ContextVar("bot_language", default=None)
_LAST_MESSAGE_ID: ContextVar[int | None] = ContextVar(
    "bot_last_message_id",
    default=None,
)


async def _probe_video(url: str, timeout: float = 20) -> dict[str, int] | None:
    """
    Read the frame size and duration of a video with ffprobe.

    :param url: Path or URL of the video.
    :param timeout: Seconds to wait for ffprobe.
    :return: {"width", "height", "duration"} (duration may be 0 if unknown),
        or None if the frame size could not be read.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration:format=duration",
            "-of",
            "json",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        logging.warning("ffprobe could not start: %s", e)
        return None
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        logging.warning("ffprobe timed out on %s", url)
        return None
    try:
        data = json.loads(stdout.decode() or "{}")
        stream = (data.get("streams") or [{}])[0]
        width, height = int(stream["width"]), int(stream["height"])
    except ValueError, KeyError, TypeError, IndexError:
        logging.warning(
            "ffprobe could not read the frame size of %s: %s",
            url,
            stderr.decode(errors="replace").strip()[:300],
        )
        return None
    if width <= 0 or height <= 0:
        return None
    raw_duration = stream.get("duration") or (data.get("format") or {}).get("duration")
    try:
        duration = round(float(raw_duration)) if raw_duration else 0
    except ValueError:
        duration = 0
    return {"width": width, "height": height, "duration": duration}


async def _probe_video_size(url: str, timeout: float = 20) -> tuple[int, int] | None:
    """
    Read the frame size of a video with ffprobe.

    :param url: Path or URL of the video.
    :param timeout: Seconds to wait for ffprobe.
    :return: (width, height), or None if it could not be read.
    """
    probe = await _probe_video(url, timeout)
    return (probe["width"], probe["height"]) if probe else None


async def _fill_video_meta(path: str, kwargs: dict[str, Any]) -> None:
    """
    Fill missing width, height and duration of send_video kwargs from the file.

    Telegram does not read them from an uploaded file: without them the video
    is shown as a 320x320 square with a zero duration.

    :param path: Local path or URL of the video.
    :param kwargs: send_video arguments, updated in place.
    """
    if kwargs.get("width") and kwargs.get("height") and kwargs.get("duration"):
        return
    probe = await _probe_video(path)
    if probe is None:
        logging.warning(
            "Sending %s without frame size: Telegram will show it as 320x320",
            path,
        )
        return
    if not kwargs.get("width") or not kwargs.get("height"):
        kwargs["width"], kwargs["height"] = probe["width"], probe["height"]
    if not kwargs.get("duration") and probe["duration"]:
        kwargs["duration"] = probe["duration"]


async def _download_to_temp_file(url: str, timeout: float = 600) -> Path:
    """
    Download a file to a temporary path.

    :param url: Direct URL of the file.
    :param timeout: Seconds allowed for the whole download.
    :return: Path of the downloaded file; the caller deletes it.
    """
    fd, name = tempfile.mkstemp(prefix="saver_upload_", suffix=".mp4")
    os.close(fd)
    path = Path(name)
    try:
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as session,
            session.get(url) as response,
        ):
            response.raise_for_status()
            with path.open("wb") as file:
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    file.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


# Least seconds between two progress edits in one chat, whatever the number
# of downloads going on in it
PROGRESS_EDIT_INTERVAL = 1.5
PROGRESS_CHATS_REMEMBERED = 5000


# Seconds Telegram gets to fetch a video sent by link before the bot downloads
# and uploads the file itself; 99 of 100 such sends end within 30 seconds
URL_FETCH_TIMEOUT = 90


# How long a closed inline query is remembered; its download ends much sooner
INLINE_CLOSED_MEMORY_SECONDS = 15 * 60


def _cover_is_to_blame(cover: Any, error: TelegramBadRequest) -> bool:
    """
    Whether sending the same video again without the cover is worth a try.

    :param cover: Cover passed to send_video.
    :param error: Telegram's refusal.
    :return: True when the cover may be the reason of the refusal.
    """
    if cover is None:
        return False
    if isinstance(cover, str):
        # a URL Telegram downloads itself; any refusal may come from it
        return True
    # a cover file Telegram could not read as a picture (Pinterest, 21.11)
    return "IMAGE_PROCESS_FAILED" in (error.message or "")


# How Telegram says it could not download a link given instead of a file
TELEGRAM_FETCH_FAILURES = (
    "webpage_curl_failed",
    "webpage_media_empty",
    "failed to get http url content",
    "wrong type of the web page content",
    # A story or highlight whose link Telegram could not open (prod 25.11)
    "wrong file identifier/http url specified",
)


def _telegram_could_not_fetch(error: TelegramBadRequest) -> bool:
    """Whether Telegram failed to download a link it was given as a file."""
    message = (error.message or "").lower()
    return any(text in message for text in TELEGRAM_FETCH_FAILURES)


def _web_link(file: PhotoDTO | VideoDTO) -> str | None:
    """Web link the file goes to Telegram by; None for a local file or a file id."""
    link = file.media_url if isinstance(file, PhotoDTO) else file.direct_download_url
    return link if link and link.startswith("http") else None


def _has_links(chunk: Sequence[PhotoDTO | VideoDTO]) -> bool:
    """Whether a file of the chunk goes to Telegram as a web link."""
    return any(_web_link(file) for file in chunk)


async def _raise(error: Exception) -> None:
    """Raise inside a coroutine, so the common send wrapper reports the error."""
    raise error


async def _send_video_cover_optional(
    bot: Bot,
    video_input: FSInputFile | URLInputFile,
    kwargs: dict[str, Any],
) -> Message:
    """
    Send a file we upload ourselves; drop the cover if Telegram cannot fetch it.

    The cover is still a URL that Telegram downloads. When that fails, the whole
    video is refused with «failed to get HTTP URL content» although the file
    itself is fine (22 TikTok videos on prod on 21-23.11).

    :param bot: Bot to send with.
    :param video_input: File to send.
    :param kwargs: Other send_video arguments.
    :return: Sent message.
    """
    try:
        return await bot.send_video(video=video_input, **kwargs)
    except TelegramBadRequest as e:
        if not _cover_is_to_blame(kwargs.get("cover"), e):
            raise
        logging.info("Telegram refused the video with its cover (%s), no cover", e)
    return await bot.send_video(video=video_input, **{**kwargs, "cover": None})


class TelegramBotController:
    """
    Telegram bot controller.

    Features:
    - Configures bot and dispatcher.
    - Provides methods to send messages.
    - Provides method to set webhook.
    - Provides method to check if secret token is valid.
    """

    def __init__(
        self,
        i18n: I18n,
        default: DefaultBotProperties = DefaultBotProperties(parse_mode=ParseMode.HTML),
        **kwargs: Any,
    ) -> None:
        self._i18n = i18n
        # inline queries that already got the "still preparing" answer
        self._closed_inline_queries: dict[str, float] = {}
        self._session = UploadSession(
            api=TelegramAPIServer.from_base(base=settings.telegram_bot_api_url),
            timeout=180,
        )
        self._flood_control = RetryAfterMiddleware()
        # chat id -> monotonic time of its last progress edit
        self._progress_edited_at: dict[int, float] = {}
        self._session.middleware(self._flood_control)
        self._session.middleware(DeliveryMiddleware())
        self._bot = Bot(
            session=self._session,
            token=settings.telegram_bot_token,
            default=default,
            **kwargs,
        )

        self._redis = Redis.from_url(str(settings.redis_url))
        storage = RedisStorage(redis=self._redis)
        self._dispatcher = Dispatcher(
            main_bot=self._bot,
            storage=storage,
        )

    # One controller serves every request in the process, so per-user state
    # lives in context variables: each update and each task runs in its own
    # asyncio task and sees only the values it set itself.
    @property
    def language(self) -> str | None:
        """Language of the user whose request is being handled."""
        return _LANGUAGE.get()

    @language.setter
    def language(self, value: str | None) -> None:
        _LANGUAGE.set(value)

    @property
    def last_message_id(self) -> int | None:
        """Id of the last message sent while handling the current request."""
        return _LAST_MESSAGE_ID.get()

    @last_message_id.setter
    def last_message_id(self, value: int | None) -> None:
        _LAST_MESSAGE_ID.set(value)

    @property
    def bot(self) -> Bot:
        """
        Get bot instance.

        :return: Bot instance.
        """
        return self._bot

    @property
    def dispatcher(self) -> Dispatcher:
        """
        Get dispatcher instance.

        :return: Dispatcher instance.
        """
        return self._dispatcher

    @property
    def i18n(self) -> I18n:
        """
        Get I18n instance.

        :return: I18n instance.
        """
        return self._i18n

    async def close(self) -> None:
        """Close bot session."""
        await self._bot.session.close()
        await self._redis.close()

    async def startup(self, **kwargs: Any) -> bool:
        """
        Startup bot by setting the webhook.

        :param kwargs: Additional arguments.
        :return: True if bot was started successfully, False otherwise.
        """
        return await self._startup_bot(bot=self._bot, **kwargs)

    @staticmethod
    async def _startup_bot(
        bot: Bot,
        **kwargs: Any,
    ) -> bool:
        """
        Set webhook for telegram bot.

        :param kwargs: Additional arguments.
        :return: True if webhook was set successfully, False otherwise.
        """
        try:
            await bot.set_webhook(
                url=settings.webhook_telegram_url + f"/{bot.token}",
                secret_token=settings.telegram_secret_token,
                drop_pending_updates=settings.environment != "prod",
                **kwargs,
            )
        except TelegramRetryAfter:
            pass
        except TelegramAPIError as e:
            logging.exception(e)
            return False
        logging.info(f"Set webhook to {settings.webhook_telegram_url}")
        return True

    def setup_middlewares(
        self,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        """
        Setup middlewares for dispatcher.

        :param session_factory: Session factory.
        """
        self._dispatcher.update.outer_middleware(
            DatabaseProviderMiddleware(session_factory=session_factory),
        )
        self._dispatcher.update.outer_middleware(DAOProviderMiddleware())
        self._dispatcher.update.outer_middleware(
            ControllerProviderMiddleware(controller=self),
        )
        self._dispatcher.update.outer_middleware(UserMiddleware())
        self._dispatcher.update.outer_middleware(LinkUnwrapMiddleware())
        self._dispatcher.update.outer_middleware(RequestLogMiddleware())
        UserI18nMiddleware(self._i18n).setup(router=self._dispatcher)

    async def feed_update(self, update: Update) -> None:
        """
        Feed update to dispatcher.

        :param update: Update.
        """
        await self._dispatcher.feed_update(bot=self._bot, update=update)

    @staticmethod
    def is_valid_webhook_secret(secret_token: str | None) -> bool:
        """
        Check if secret token is valid.

        :param secret_token: Secret token.
        :return: True if secret token is valid, False otherwise
        """
        return settings.telegram_secret_token == secret_token

    # TelegramBadRequest substrings that indicate the target message
    # already disappeared / cannot be touched by us. These are benign races
    # (user deleted the message, message expired, edit window closed) and
    # must NOT be reported to Sentry — otherwise they spam the dashboard
    # without any actionable signal. See SAVER-BACKEND-7T.
    _BENIGN_BAD_REQUEST_FRAGMENTS = (
        "message to delete not found",
        "message to edit not found",
        "message can't be deleted",
        "message can't be edited",
        "message is not modified",
    )

    async def _send(self, coro: Awaitable[Any]) -> None:
        """
        Wrapper for request to telegram bot.

        :param coro: Coroutine to execute.
        """
        try:
            await coro
        except TelegramRetryAfter as e:
            # The session already waited and repeated the request
            # (RetryAfterMiddleware); a coroutine cannot be awaited twice.
            logging.warning("Telegram flood control, request dropped: %s", e)
        except TelegramBadRequest as e:
            message = (e.message or "").lower()
            if any(
                fragment in message for fragment in self._BENIGN_BAD_REQUEST_FRAGMENTS
            ):
                if settings.environment == "local":
                    logging.debug("Ignoring benign TelegramBadRequest: %s", e)
                return
            # Logged on every stand: failed_request keeps the last error text
            logging.exception("Telegram request failed: %s", e)
            capture_exception(e)
        except Exception as e:
            # Logged on every stand: failed_request keeps the last error text
            logging.exception("Telegram request failed: %s", e)
            capture_exception(e)

    async def set_fsm_data(
        self,
        user_id: int,
        chat_id: int,
        data: dict[str, Any],
    ) -> None:
        """
        Set data to FSM context for a specific user and chat.

        :param user_id: The user's Telegram ID.
        :param chat_id: The chat's Telegram ID.
        :param data: The data to store in FSM.
        """
        context = self._dispatcher.fsm.resolve_context(
            bot=self.bot,
            chat_id=chat_id,
            user_id=user_id,
        )
        if not context:
            logging.warning(
                "Failed to resolve FSM context for user_id=%s, chat_id=%s",
                user_id,
                chat_id,
            )
            return

        await context.set_data(data)

    async def update_fsm_data(
        self,
        user_id: int,
        chat_id: int,
        data: dict[str, Any],
    ) -> None:
        """
        Update data in FSM context for a specific user and chat.

        :param user_id: The user's Telegram ID.
        :param chat_id: The chat's Telegram ID.
        :param data: The data to update in FSM (merged with existing data).
        """
        context = self._dispatcher.fsm.resolve_context(
            bot=self.bot,
            chat_id=chat_id,
            user_id=user_id,
        )
        if not context:
            logging.warning(
                "Failed to resolve FSM context for user_id=%s, chat_id=%s",
                user_id,
                chat_id,
            )
            return

        await context.update_data(data)

    async def clear_fsm_data(
        self,
        user_id: int,
        chat_id: int,
    ) -> None:
        """
        Clears FSM context for a specific user and chat.

        :param user_id: The user's Telegram ID.
        :param chat_id: The chat's Telegram ID.
        """
        context = self._dispatcher.fsm.resolve_context(
            bot=self.bot,
            chat_id=chat_id,
            user_id=user_id,
        )
        if not context:
            logging.warning(
                "Failed to resolve FSM context for user_id=%s, chat_id=%s",
                user_id,
                chat_id,
            )
            return

        await context.clear()

    async def get_fsm_data(
        self,
        user_id: int,
        chat_id: int,
    ) -> dict[str, Any] | None:
        """
        Get FSM data for a specific user and chat.

        :param user_id: The user's Telegram ID.
        :param chat_id: The chat's Telegram ID.
        :return: Dictionary with FSM data or None if context resolution fails.
        """
        context = self._dispatcher.fsm.resolve_context(
            bot=self.bot,
            chat_id=chat_id,
            user_id=user_id,
        )
        if not context:
            logging.warning(
                "Failed to resolve FSM context for user_id=%s, chat_id=%s",
                user_id,
                chat_id,
            )
            return None

        return await context.get_data()

    async def get_username(self) -> str:
        """
        Get username of bot.

        :return: Username of bot.
        """
        me = await self._bot.me()
        return cast(str, me.username)

    async def send_welcome_message(
        self,
        chat_id: int,
        language: str | None = None,
    ) -> None:
        """
        Send welcome message.

        :param chat_id: Chat id.
        :param language: Language code.
        """
        coro = self._bot.send_message(
            chat_id=chat_id,
            text=_("welcome message", locale=language or self.language),
        )
        return await self._send(coro)

    async def send_start_downloading(
        self,
        telegram_id: int,
        percent: int,
    ) -> int | None:
        """
        Send start downloading message.

        :param telegram_id: Telegram ID of the user.
        :param percent: Percent of the video.
        """
        try:
            message = await self._bot.send_message(
                chat_id=telegram_id,
                text=_("downloading progress", locale=self.language).format(
                    percent=percent,
                ),
            )
            return message.message_id
        except AiogramError as e:
            logging.error(e)
            return None

    async def send_update_downloading(
        self,
        telegram_id: int,
        message_id: int,
        percent: int,
    ) -> None:
        """
        Send update downloading message.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param percent: Percent of the video.
        """
        if self._flood_control.pause_left(telegram_id):
            # Telegram asked to wait in this chat: the progress line is not
            # worth a request that would push the file itself further back
            return
        if not self._progress_edit_is_due(telegram_id):
            return
        try:
            await self._bot.edit_message_text(
                chat_id=telegram_id,
                message_id=message_id,
                text=_("downloading progress", locale=self.language).format(
                    percent=percent,
                ),
            )
        except Exception as e:
            # The progress line is decoration: the message may be gone or
            # replaced already. Not logged as an error, otherwise this text
            # replaces the real reason of a failed request in the journal.
            logging.debug("Progress message was not updated: %s", e)

    def _progress_edit_is_due(self, telegram_id: int) -> bool:
        """
        Whether the chat may get one more progress edit now.

        Flood control counts requests per chat. Several downloads of one user
        edit their progress lines at the same moments (eight at once on prod on
        25.11), Telegram pauses the chat and then refuses the files too.

        :param telegram_id: Chat the progress line is in.
        :return: False when the chat got a progress edit a moment ago.
        """
        now = time.monotonic()
        last = self._progress_edited_at.get(telegram_id)
        if last is not None and now - last < PROGRESS_EDIT_INTERVAL:
            return False
        if len(self._progress_edited_at) > PROGRESS_CHATS_REMEMBERED:
            self._progress_edited_at.clear()
        self._progress_edited_at[telegram_id] = now
        return True

    def _inline_is_closed(self, inline_query_id: str) -> bool:
        """
        Whether the inline query already got the "still preparing" answer.

        :param inline_query_id: ID of the inline query.
        :return: True when another answer would only be refused by Telegram.
        """
        return inline_query_id in self._closed_inline_queries

    async def answer_inline_query_preparing(self, inline_query_id: str) -> None:
        """
        Tell the user the video is not ready yet and close the inline query.

        Telegram takes an answer only for a few seconds. A download that needs
        longer used to end with «query is too old» and an empty list on the
        user's side. The download goes on and fills the cache, so the same
        query repeated a moment later is answered at once.

        :param inline_query_id: ID of the inline query.
        """
        now = time.monotonic()
        self._closed_inline_queries = {
            query_id: closed_at
            for query_id, closed_at in self._closed_inline_queries.items()
            if now - closed_at < INLINE_CLOSED_MEMORY_SECONDS
        }
        self._closed_inline_queries[inline_query_id] = now
        mark_failed("inline_slow")
        text = _("inline query preparing text")
        result = InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title=_("inline query preparing title"),
            description=text,
            input_message_content=InputTextMessageContent(message_text=text),
        )
        coro = self._bot.answer_inline_query(
            inline_query_id=inline_query_id,
            results=[result],
            cache_time=0,
        )
        await self._send(coro)

    async def answer_inline_query_cached_video(
        self,
        inline_query_id: str,
        video_dto: VideoDTO,
        file_id: str,
    ) -> None:
        """
        Answer an inline query with a cached video using file_id.

        :param inline_query_id: ID of the inline query.
        :param video_dto: DTO of the video.
        :param file_id: ID of the file.
        """
        if self._inline_is_closed(inline_query_id):
            return
        result = InlineQueryResultCachedVideo(
            id=str(uuid.uuid4()),
            video_file_id=file_id,
            title=video_dto.title or "Video",
            description=video_dto.description,
            caption=_("result direct message").format(
                url="",
                title=video_dto.title_html,
            ),
        )
        coro = self._bot.answer_inline_query(
            inline_query_id=inline_query_id,
            results=[result],
            cache_time=0,
        )
        await self._send(coro)

    async def answer_inline_query_video(
        self,
        inline_query_id: str,
        video_dto: VideoDTO,
    ) -> None:
        """
        Answer an inline query with a video using a direct URL.

        :param inline_query_id: ID of the inline query.
        :param video_dto: DTO of the video.
        """
        if self._inline_is_closed(inline_query_id):
            return
        if not video_dto.direct_download_url or not video_dto.thumbnail_url:
            await self.answer_inline_query_error(inline_query_id)
            return

        result = InlineQueryResultVideo(
            id=str(uuid.uuid4()),
            video_url=video_dto.direct_download_url,
            thumbnail_url=video_dto.thumbnail_url,
            mime_type="video/mp4",
            title=video_dto.title or "Video",
            description=video_dto.description or "via @saver",
            caption=_("result direct message").format(url=video_dto.url, title=""),
        )
        coro = self._bot.answer_inline_query(
            inline_query_id=inline_query_id,
            results=[result],
            cache_time=0,
        )
        await self._send(coro)

    async def answer_inline_query_error(
        self,
        inline_query_id: str,
        error_text: str | None = None,
        start_button: bool = False,
    ) -> None:
        """
        Answer an inline query with an error message.

        :param inline_query_id: ID of the inline query.
        :param error_text: Error message.
        :param start_button: Show the button that opens the chat with the bot,
            for a user who has not started the bot or has blocked it.
        """
        if self._inline_is_closed(inline_query_id):
            return
        mark_failed("bot_not_started" if start_button else "inline_error")
        text = error_text or _("error downloading inline query")

        result = InlineQueryResultArticle(
            id=str(uuid.uuid4()),
            title=_("error inline query"),
            description=text,
            input_message_content=InputTextMessageContent(
                message_text=text,
                parse_mode=self._bot.default.parse_mode,
            ),
        )
        button = (
            InlineQueryResultsButton(
                text=_("inline start bot button"),
                start_parameter="inline",
            )
            if start_button
            else None
        )
        coro = self._bot.answer_inline_query(
            inline_query_id=inline_query_id,
            results=[result],
            cache_time=0,
            button=button,
        )
        await self._send(coro)

    async def _build_and_send_media_chunk(
        self,
        chunk: Sequence[PhotoDTO | VideoDTO],
        chat_id: int,
        caption: str | None = None,
    ) -> None:
        """
        Build a MediaGroup from a chunk of files and send it.

        Links go to Telegram as they are. When Telegram cannot fetch one of
        them (WEBPAGE_CURL_FAILED on a VK photo, prod 25.11), the same files
        are downloaded by the bot and uploaded.

        :param chunk: A list of PhotoDTO or VideoDTO objects (max 10).
        :param chat_id: The chat ID to send the media group to.
        :param caption: The caption for the media group (if any).
        """
        media = self._media_group(chunk, caption, upload_links=False)
        if not media:
            return
        try:
            await self._bot.send_media_group(chat_id=chat_id, media=media)
        except TelegramBadRequest as e:
            if not _telegram_could_not_fetch(e) or not _has_links(chunk):
                await self._send(_raise(e))
                return
            logging.info("Telegram could not fetch a link of the group (%s)", e)
        except Exception as e:
            await self._send(_raise(e))
            return
        else:
            return
        media = self._media_group(chunk, caption, upload_links=True)
        await self._send(self._bot.send_media_group(chat_id=chat_id, media=media))

    @staticmethod
    def _media_group(
        chunk: Sequence[PhotoDTO | VideoDTO],
        caption: str | None,
        upload_links: bool,
    ) -> list[MediaUnion]:
        """
        Put files of one chunk into a media group.

        :param chunk: A list of PhotoDTO or VideoDTO objects (max 10).
        :param caption: The caption for the media group (if any).
        :param upload_links: Download links here and upload the files instead
            of leaving the download to Telegram.
        :return: Items for send_media_group, empty when nothing can be sent.
        """
        media_group = MediaGroupBuilder(caption=caption)
        for file in chunk:
            link = (
                file.media_url
                if isinstance(file, PhotoDTO)
                else file.direct_download_url
            )
            web_link = _web_link(file)
            media_input: str | FSInputFile | URLInputFile | None = None
            if web_link and upload_links:
                media_input = URLInputFile(url=web_link, timeout=60)
            elif link:
                media_input = link
            elif file.path:
                media_input = FSInputFile(path=file.path)

            if not media_input:
                continue

            if isinstance(file, PhotoDTO):
                media_group.add_photo(media=media_input)
            elif isinstance(file, VideoDTO):
                media_group.add_video(
                    media=media_input,
                    width=file.width,
                    height=file.height,
                    duration=file.duration,
                    thumbnail=(
                        FSInputFile(path=file.thumbnail) if file.thumbnail else None
                    ),
                    supports_streaming=True,
                )
        return cast(list[MediaUnion], media_group.build())

    async def send_finish_downloading_group(
        self,
        files: Sequence[PhotoDTO | VideoDTO],
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
        description: str | None = None,
    ) -> None:
        """
        Send finish downloading group message.

        :param files: List of files.
        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language code.
        :param description: Text of the post, shown under the link.
        """
        chunk_size = 10
        total_files = len(files)

        caption = _(
            "result direct message",
            locale=language or self.language,
        ).format(url=files[0].url, title=caption_description(description))

        for i in range(0, total_files, chunk_size):
            chunk = files[i : i + chunk_size]

            await self._build_and_send_media_chunk(
                chunk=chunk,
                chat_id=telegram_id,
                caption=caption,
            )

        if message_id is not None:
            coro2 = self._bot.delete_message(
                message_id=message_id,
                chat_id=telegram_id,
            )
            await self._send(coro2)

    def _get_thumbnail(self, audio: AudioDTO) -> FSInputFile | URLInputFile | None:
        """
        Get thumbnail input for audio.

        :param audio: AudioDTO object.
        :return: Thumbnail input or None.
        """
        if isinstance(audio, AudioDTO):
            if audio.thumbnail:
                return FSInputFile(path=audio.thumbnail)
            if audio.thumbnail_url:
                return URLInputFile(url=audio.thumbnail_url, timeout=60)
        return None

    async def _send_audio_with_media_input(
        self,
        audio_input: str | URLInputFile | FSInputFile,
        thumbnail_input: URLInputFile | FSInputFile | None,
        audio: AudioDTO,
        telegram_id: int,
        language: str | None = None,
    ) -> Audio | None:
        """
        Send audio with prepared media input.

        :param audio_input: Prepared audio input (URL, FSInputFile, or URLInputFile).
        :param thumbnail_input: Prepared thumbnail input or None.
        :param audio: Audio DTO.
        :param telegram_id: Telegram ID of the user.
        :param language: Language code.
        :return: Sent Audio object or None.
        """
        caption = "\u200b\n" + _(
            "result direct message",
            locale=language or self.language,
        ).format(
            url=audio.url,
            title="",
        )
        try:
            message = await self._bot.send_audio(
                chat_id=telegram_id,
                audio=audio_input,
                caption=caption,
                title=audio.track,
                duration=int(audio.duration or 0),
                performer=(audio.artist or "Unknown")
                + settings.telegram_filename_sufix,
                thumbnail=thumbnail_input,
            )
            self.last_message_id = message.message_id
            return message.audio
        except (TelegramForbiddenError, TelegramBadRequest) as e:
            logging.warning(
                "Failed to send audio to user %s: %s",
                telegram_id,
                e,
            )
            return None
        except TelegramNetworkError as e:
            logging.warning(
                "Network error while sending audio to user %s: %s",
                telegram_id,
                e,
            )
            return None
        except Exception as e:
            # Logged on every stand: failed_request keeps the last error text
            logging.exception("Telegram request failed: %s", e)
            with new_scope() as scope:
                scope.set_tag("url", audio.url)
                capture_exception(e)
            capture_exception(e)
            return None

    async def send_finish_downloading_audio(
        self,
        audio: AudioDTO,
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
    ) -> Audio | None:
        """
        Send finish downloading audio message.

        :param audio: Audio DTO.
        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID to delete after sending.
        :param language: Language code.
        :return: Sent Audio object or None.
        """
        audio_input: str | URLInputFile | FSInputFile | None = None
        thumbnail_input = self._get_thumbnail(audio)
        ext = (
            ".flac"
            if audio.flac
            else ".mp3"
            if audio.quality in ["best", "mp3"]
            else ".m4a"
        )

        if audio.direct_download_url is not None:
            audio_input = audio.direct_download_url
            thumbnail_input = None
        elif audio.media_url is not None:
            audio_input = URLInputFile(
                url=audio.media_url,
                filename=(audio.title or "audio")
                + settings.telegram_filename_sufix
                + ext,
            )
        elif audio.path is not None:
            audio_input = FSInputFile(
                path=audio.path,
                filename=(audio.title or "audio")
                + settings.telegram_filename_sufix
                + ext,
            )

        if not audio_input:
            logging.error(
                "Cannot send audio: No media_url or valid file path provided.",
            )
            if message_id:
                await self.delete_message(telegram_id, message_id)
            return None

        message_audio = await self._send_audio_with_media_input(
            audio_input=audio_input,
            thumbnail_input=thumbnail_input,
            audio=audio,
            telegram_id=telegram_id,
            language=language,
        )

        if message_id is not None and message_audio is not None:
            coro2 = self._bot.delete_message(
                message_id=message_id,
                chat_id=telegram_id,
            )
            await self._send(coro2)

        return message_audio

    async def send_finish_downloading_photo(
        self,
        photo: PhotoDTO,
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
    ) -> None:
        """
        Send finish downloading message.

        :param photo: Photo.
        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language of the photo.
        """
        photo_input = photo.media_url or (
            FSInputFile(path=photo.path) if photo.path else None
        )
        if not photo_input:
            logging.error("Cannot send photo: No media_url or path provided.")
            return

        coro = self._bot.send_photo(
            chat_id=telegram_id,
            photo=photo_input,
            caption=_(
                "result direct message",
                locale=language or self.language,
            ).format(url=photo.url, title=caption_description(photo.description)),
        )
        await self._send(coro)
        if message_id is not None:
            coro2 = self._bot.delete_message(
                message_id=message_id,
                chat_id=telegram_id,
            )
            await self._send(coro2)

    async def send_finish_downloading_audio_group(
        self,
        files: Sequence[AudioDTO],
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
    ) -> list[Message]:
        """
        Send finish downloading document group message.

        :param files: List of AudioDTO objects.
        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID to delete after sending.
        :param language: Language code.
        """
        chunk_size = 10
        total_audios = len(files)
        messages: list[Message] = []

        for i in range(0, total_audios, chunk_size):
            chunk = files[i : i + chunk_size]
            media_group = self._build_audio_media_group(chunk, language)

            if media_group.build():
                tg_messages = await self._bot.send_media_group(
                    chat_id=telegram_id,
                    media=cast(list[MediaUnion], media_group.build()),
                )
                messages.extend(tg_messages)

        if message_id is not None:
            coro = self._bot.delete_message(
                message_id=message_id,
                chat_id=telegram_id,
            )
            await self._send(coro)
        return messages

    async def send_finish_downloading_gif(
        self,
        animation: PhotoDTO,
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
    ) -> None:
        """
        Send finish downloading message.

        :param animation: PhotoDTO.
        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language of the animation.
        """
        photo_input = animation.media_url or (
            FSInputFile(path=animation.path) if animation.path else None
        )
        if not photo_input:
            logging.error("Cannot send photo: No media_url or path provided.")
            return

        coro = self._bot.send_animation(
            chat_id=telegram_id,
            animation=photo_input,
            caption=_(
                "result direct message",
                locale=language or self.language,
            ).format(url=animation.url, title=""),
        )
        await self._send(coro)
        if message_id is not None:
            coro2 = self._bot.delete_message(
                message_id=message_id,
                chat_id=telegram_id,
            )
            await self._send(coro2)

    def _build_audio_media_group(
        self,
        chunk: Sequence[AudioDTO],
        language: str | None = None,
    ) -> MediaGroupBuilder:
        """
        Build a media group for audio files.

        :param chunk: A chunk of audio files (max 10).
        :param language: Language for captions.
        :return: MediaGroupBuilder with added audio files.
        """
        media_group = MediaGroupBuilder()

        for ind, audio in enumerate(chunk):
            audio_input: str | URLInputFile | InputFile | None = None

            ext = (
                ".flac"
                if audio.flac
                else ".mp3"
                if audio.quality in ["best", "mp3"]
                else ".m4a"
            )
            # Prepare audio data based on type
            if isinstance(audio, CacheModel) and isinstance(
                audio.meta_data_dto,
                AudioDTO,
            ):
                audio_input = audio.file_id
                duration = audio.meta_data_dto.duration or 0
                track = (
                    audio.meta_data_dto.track
                    if hasattr(audio.meta_data_dto, "track")
                    else None
                )
                thumbnail_input = None
                url = audio.meta_data_dto.url
            else:
                url = audio.url
                track = audio.track
                duration = audio.duration or 0
                thumbnail_input = (
                    URLInputFile(url=audio.thumbnail_url)
                    if audio.thumbnail_url
                    else None
                )
                if audio.direct_download_url:
                    audio_input = audio.direct_download_url
                elif audio.media_url:
                    audio_input = URLInputFile(
                        url=audio.media_url,
                        filename=(audio.title or "audio")
                        + settings.telegram_filename_sufix
                        + ext,
                    )
                elif audio.path:
                    audio_input = FSInputFile(
                        path=audio.path,
                        filename=(audio.title or "audio")
                        + settings.telegram_filename_sufix
                        + ext,
                    )

            if not audio_input:
                logging.error(
                    "Cannot send audio document: "
                    "No media_url or valid file path provided.",
                )
                continue

            if ind < len(chunk) - 1:
                caption = "\u200b"
            else:
                caption = "\u200b\n" + _(
                    "result direct message",
                    locale=language or self.language,
                ).format(url=url, title="")

            # Add audio to media group
            performer = None
            if isinstance(audio, AudioDTO):
                performer = (
                    audio.artist or "Unknown"
                ) + settings.telegram_filename_sufix

            media_group.add_audio(
                media=audio_input,
                duration=int(duration or 0),
                caption=caption,
                performer=performer,
                title=track,
                parse_mode=self._bot.default.parse_mode,
                thumbnail=thumbnail_input,
            )

        return media_group

    async def _upload_with_meta(
        self,
        video: VideoDTO,
        video_input: URLInputFile,
        kwargs: dict[str, Any],
    ) -> Message | None:
        """
        Download a video sent by URL, fill its size and duration, upload the file.

        :param video: VideoDTO with direct_download_url.
        :param video_input: URLInputFile the caller wanted to send.
        :param kwargs: send_video arguments, updated in place.
        :return: Sent message, or None if the file could not be downloaded.
        """
        url = video.direct_download_url or ""
        try:
            path = await _download_to_temp_file(url)
        except Exception as e:
            logging.warning("Could not download %s to read its size: %s", url, e)
            return None
        try:
            await _fill_video_meta(str(path), kwargs)
            # The cover is still a link Telegram fetches; without it when that fails
            return await _send_video_cover_optional(
                self._bot,
                FSInputFile(path=path, filename=video_input.filename),
                kwargs,
            )
        finally:
            path.unlink(missing_ok=True)

    async def _send_video_or_upload(
        self,
        video: VideoDTO,
        video_input: str | FSInputFile | URLInputFile,
        **kwargs: Any,
    ) -> Message:
        """
        Send a video, uploading it ourselves if Telegram cannot fetch the URL.

        :param video: VideoDTO.
        :param video_input: URL or file to send.
        :param kwargs: Other send_video arguments.
        :return: Sent message.
        """
        # A file we upload ourselves carries no frame size, so without width and
        # height Telegram shows it as a 320x320 square. The source should fill the
        # size, but when its probe fails (e.g. indown + a flaky ffmpeg probe) read
        # it here from the local file before the upload.
        if isinstance(video_input, FSInputFile) and video.path:
            await _fill_video_meta(str(video.path), kwargs)
        elif (
            isinstance(video_input, URLInputFile)
            and video.direct_download_url
            and not (kwargs.get("width") and kwargs.get("height"))
        ):
            # aiogram would stream the URL to Telegram without a frame size and
            # Telegram would show a 320x320 square with no duration (indown falls
            # back to the URL when its own download fails). Download it here,
            # read the size and upload the file instead.
            sent = await self._upload_with_meta(video, video_input, kwargs)
            if sent is not None:
                return sent
        try:
            return await self._bot.send_video(
                video=video_input,
                **kwargs,
                # A link is fetched by Telegram itself, normally in seconds
                request_timeout=(
                    URL_FETCH_TIMEOUT if isinstance(video_input, str) else None
                ),
            )
        except TelegramNetworkError as e:
            # Telegram hung on the link: a TikTok video waited 10 minutes for
            # an answer on prod on 25.11 while the same file downloads in seconds
            if not isinstance(video_input, str) or not video.direct_download_url:
                raise
            logging.warning("No answer for a video sent by link (%s)", e)
        except TelegramBadRequest as e:
            if not isinstance(video_input, str) and _cover_is_to_blame(
                kwargs.get("cover"),
                e,
            ):
                logging.info("Telegram refused the cover (%s), sending without it", e)
                return await self._bot.send_video(
                    video=video_input,
                    **{**kwargs, "cover": None},
                )
            if not isinstance(video_input, str) or not video.direct_download_url:
                raise
        # Telegram fetches files by URL only up to 20 MB,
        # bigger ones have to be downloaded and uploaded by us.
        logging.info(
            "Telegram could not fetch the URL, uploading the file instead: user_id=%s",
            kwargs.get("chat_id"),
        )
        filename = video.filename or video.direct_download_url
        try:
            path = await _download_to_temp_file(video.direct_download_url)
        except Exception as e:
            logging.warning("Could not download %s for upload: %s", filename, e)
            return await _send_video_cover_optional(
                self._bot,
                URLInputFile(url=video.direct_download_url, filename=filename),
                kwargs,
            )
        try:
            # Telegram does not read the frame size of an uploaded file,
            # without it the video is shown as a 320x320 square.
            await _fill_video_meta(str(path), kwargs)
            return await _send_video_cover_optional(
                self._bot,
                FSInputFile(path=path, filename=filename),
                kwargs,
            )
        finally:
            path.unlink(missing_ok=True)

    async def send_finish_downloading(
        self,
        video: VideoDTO,
        telegram_id: int,
        message_id: int | None = None,
        supports_streaming: bool = True,
        language: str | None = None,
    ) -> Video | Message | None:
        """
        Send finish downloading message.

        :param video: VideoDTO.
        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param supports_streaming: Supports streaming.
        :param language: Language of the video.
        :return: Sent video, the whole message when Telegram accepted the file
            but did not call it a video, None on failure.
        """
        video_input: str | FSInputFile | URLInputFile
        thumbnail_input: str | FSInputFile | None = None
        if video.direct_download_url:
            logging.info(
                "Sending video via direct URL: %s, user_id=%s",
                video.direct_download_url,
                telegram_id,
            )
            video_input = (
                video.direct_download_url
                if video.duration and video.duration < 180
                else URLInputFile(
                    url=video.direct_download_url,
                    filename=(video.filename or video.direct_download_url),
                )
            )
            thumbnail_input = video.thumbnail_url
        elif video.path and video.path.exists():
            if video.path.stat().st_size > TELEGRAM_UPLOAD_LIMIT_BYTES:
                # Telegram would refuse it with FILE_PARTS_INVALID after the
                # whole upload; the size was unknown before the download.
                logging.error(
                    "The file of %s is over Telegram's limit: %s bytes",
                    video.source_id,
                    video.path.stat().st_size,
                )
                await self.send_file_too_large(telegram_id, message_id, language)
                return None
            logging.info(
                "Sending video via file upload: %s, user_id=%s", video.path, telegram_id
            )
            video_input = FSInputFile(
                path=video.path,
                filename=(video.filename or str(video.source_id)),
            )
            if video.thumbnail and Path(video.thumbnail).exists():
                thumbnail_input = FSInputFile(path=video.thumbnail)
        else:
            logging.error(
                "Cannot send video: No direct URL or valid file path provided.",
            )
            return None
        caption = _(
            "result direct message",
            locale=language or self.language,
        ).format(
            url="",
            title=video.title_html,
        )
        try:
            message = await self._send_video_or_upload(
                video=video,
                video_input=video_input,
                chat_id=telegram_id,
                caption=caption,
                width=video.width,
                height=video.height,
                duration=video.duration,
                cover=thumbnail_input,
                supports_streaming=supports_streaming,
            )
        except (TelegramForbiddenError, TelegramBadRequest, TelegramNetworkError) as e:
            # Logged so the failed request keeps Telegram's reason (TikTok links
            # failed on prod 21.11 in a second with nothing in the log)
            logging.error(
                "Telegram refused the video %s for user %s: %s",
                video.source_id,
                telegram_id,
                e,
            )
            return None
        except Exception as e:
            # Logged on every stand: failed_request keeps the last error text
            logging.exception("Telegram request failed: %s", e)
            with new_scope() as scope:
                scope.set_tag("url", video.url)
                capture_exception(e)
            return None

        if message_id is not None:
            coro2 = self._bot.delete_message(
                message_id=message_id,
                chat_id=telegram_id,
            )
            await self._send(coro2)
        logging.info(
            f"[sfd] Successfully sent source id: {video.source_id};"
            f" user_id={telegram_id}"
        )
        if message.video is None:
            # The file is in the chat. Without this the caller took it for a
            # failure and sent an error after it (30 TikTok links in 7 days on
            # prod 23-30.12, 27 people).
            logging.warning(
                "Telegram accepted the video %s as %s; user_id=%s",
                video.source_id,
                message.content_type,
                telegram_id,
            )
            return message
        return message.video

    async def send_video_by_file_id(
        self,
        telegram_id: int,
        cache_item: CacheModel,
        language: str | None = None,
    ) -> Video | None:
        """
        Send video by file_id from cache.

        :param telegram_id: Telegram ID of the user.
        :param cache_item: Cachable object
        :param language: The language of the caption.
        :return: The sent Video object or None on failure.
        """
        if not cache_item or not isinstance(cache_item.meta_data_dto, VideoDTO):
            return None
        file_id = cache_item.file_id
        try:
            message = await self._bot.send_video(
                chat_id=telegram_id,
                video=file_id,
                caption=_(
                    "result direct message",
                    locale=language or self.language,
                ).format(
                    url="",
                    title=cache_item.meta_data_dto.title_html,
                ),
            )
            dto = cache_item.meta_data_dto
            if is_broken_video(message.video, (dto.width, dto.height)):
                # Cached before the size fix: every user would get the square.
                # Take the message back; the caller re-downloads the video.
                await self._send(
                    self._bot.delete_message(
                        chat_id=telegram_id,
                        message_id=message.message_id,
                    ),
                )
                raise BrokenCachedVideoError(cache_item.source_id)
            logging.info(
                f"[sfbfd cache] Successfully sent source id:"
                f" {cache_item.source_id};"
                f"  user_id={telegram_id}"
            )
            return message.video
        except TelegramForbiddenError as e:
            logging.warning(
                "Failed to send video by file_id %s to user %s: %s",
                file_id,
                telegram_id,
                e,
            )
            return None
        except TelegramBadRequest, BrokenCachedVideoError:
            # Telegram rejected the cached file or it plays as a 320x320 square;
            # the caller drops the cache entry and downloads the video again.
            raise
        except Exception as e:
            # Logged on every stand: failed_request keeps the last error text
            logging.exception("Telegram request failed: %s", e)
            with new_scope() as scope:
                scope.set_tag("url", cache_item.meta_data_dto.url)
                capture_exception(e)
            return None

    async def send_x_fallback_message(
        self,
        telegram_id: int,
        fixed_url: str,
        language: str | None = None,
    ) -> None:
        """
        Send a fallback message with a modified URL for X/Twitter.

        :param telegram_id: Telegram ID of the user.
        :param fixed_url: The URL with the domain replaced by 'fixupx.com'.
        :param language: The language for the message.
        """
        mark_failed("x_fallback_link")
        text = _("result direct message", locale=language or self.language).format(
            url=fixed_url,
            title="",
        )
        coro = self._bot.send_message(chat_id=telegram_id, text=text)
        await self._send(coro)

    async def send_file_too_large(
        self,
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
    ) -> None:
        """
        Tell the user the file is over Telegram's 2 GB limit.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Progress message to remove.
        :param language: Language for the message.
        """
        mark_failed("file_too_large")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_("file too large", locale=language or self.language),
        )
        await self._send(coro)
        if message_id is not None:
            await self._send(
                self._bot.delete_message(chat_id=telegram_id, message_id=message_id),
            )

    async def send_content_not_found_error(
        self,
        telegram_id: int,
        language: str | None = None,
        reason: str = "not_found",
    ) -> None:
        """
        Send a message indicating the content is private, deleted or not found.

        :param telegram_id: Telegram ID of the user.
        :param language: Language for the message.
        :param reason: Why, for the failure journal: «login_required» tells
            closed-for-guests content from deleted content.
        """
        mark_failed(reason)
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_("content private or not found", locale=language or self.language),
        )
        await self._send(coro)

    async def send_region_blocked_error(
        self,
        telegram_id: int,
        language: str | None = None,
    ) -> None:
        """
        Tell the user the site keeps the video from the bot's servers.

        :param telegram_id: Telegram ID of the user.
        :param language: Language for the message.
        """
        mark_failed("region_blocked")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_("region blocked error", locale=language or self.language),
        )
        await self._send(coro)

    async def send_age_restricted_error(
        self,
        telegram_id: int,
        language: str | None = None,
    ) -> None:
        """
        Tell the user the video is age-restricted and needs an account.

        :param telegram_id: Telegram ID of the user.
        :param language: Language for the message.
        """
        mark_failed("age_restricted")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_("age restricted error", locale=language or self.language),
        )
        await self._send(coro)

    async def send_tiktok_error_downloading(
        self,
        telegram_id: int,
        language: str | None = None,
    ) -> None:
        """
        Send TikTok error downloading message.

        :param telegram_id: Telegram ID of the user.
        :param language: Language for message
        """
        mark_failed("tiktok_unsupported")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_("tiktok photo unsupported", locale=language or self.language),
        )
        await self._send(coro)

    async def send_error_downloading(
        self,
        telegram_id: int,
        resolution_url: str,
        language: str | None = None,
    ) -> None:
        """
        Send error downloading message.

        :param telegram_id: Telegram ID of the user.
        :param resolution_url: Resolution URL.
        :param language: Language for message.
        """
        mark_failed("download_error")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_(
                "error downloading",
                locale=language or self.language,
            ).format(url=resolution_url),
        )
        await self._send(coro)

    async def take_story_slot(self, telegram_id: int) -> int:
        """
        Count an Instagram story request of the user against the daily limit.

        :param telegram_id: Telegram ID of the user.
        :return: 0 when the request may go on, else seconds until it may.
        """
        try:
            return await story_limit.take_story_slot(self._redis, telegram_id)
        except Exception as error:
            # The limit is a guard, not a reason to refuse the download
            logging.warning("Story limit is not checked: %s", error)
            return 0

    def story_limit_text(self, wait_seconds: int, language: str | None = None) -> str:
        """
        Text for a user over the daily limit of Instagram stories.

        :param wait_seconds: Seconds until a story may be asked again.
        :param language: Language for the message.
        :return: The text.
        """
        locale = language or self.language
        hours, minutes = story_limit.wait_parts(wait_seconds)
        if hours:
            wait = _("wait hours minutes", locale=locale).format(
                hours=hours,
                minutes=minutes,
            )
        else:
            wait = _("wait minutes", locale=locale).format(minutes=minutes)
        return _("story limit reached", locale=locale).format(
            limit=story_limit.STORY_LIMIT,
            wait=wait,
        )

    async def send_story_limit(
        self,
        telegram_id: int,
        wait_seconds: int,
        language: str | None = None,
    ) -> None:
        """
        Tell the user the daily limit of Instagram stories is reached.

        :param telegram_id: Telegram ID of the user.
        :param wait_seconds: Seconds until a story may be asked again.
        :param language: Language for the message.
        """
        mark_failed("story_limit")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=self.story_limit_text(wait_seconds, language),
        )
        await self._send(coro)

    async def send_report(self, chat_id: int, text: str) -> None:
        """
        Send a service report to a team chat; a refusal is only logged.

        :param chat_id: The chat.
        :param text: HTML text.
        """
        coro = self._bot.send_message(chat_id=chat_id, text=text)
        await self._send(coro)

    async def send_admin_message(self, text: str) -> None:
        """
        Send a service message to the admin chat.

        :param text: Message text.
        """
        coro = self._bot.send_message(chat_id=settings.admin_chat_id, text=text)
        await self._send(coro)

    async def delete_message(self, telegram_id: int, message_id: int) -> None:
        """
        Delete message.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        """
        coro = self._bot.delete_message(
            message_id=message_id,
            chat_id=telegram_id,
        )
        await self._send(coro)

    async def edit_failed_video_info(
        self,
        telegram_id: int,
        message_id: int | None = None,
        language: str | None = None,
    ) -> None:
        """
        Edit failed video information.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language for message.
        """
        mark_failed("video_info_error")
        if not message_id:
            return

        coro = self._bot.edit_message_text(
            message_id=message_id,
            chat_id=telegram_id,
            text=_("failed to get video info", locale=language or self.language),
        )
        await self._send(coro)

    async def edit_video_no_formats(
        self,
        telegram_id: int,
        message_id: int,
        language: str | None = None,
    ) -> None:
        """
        Edit failed video information.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language for message.
        """
        mark_failed("no_formats")
        coro = self._bot.edit_message_text(
            message_id=message_id,
            chat_id=telegram_id,
            text=_("video info without formats", locale=language or self.language),
        )
        await self._send(coro)

    async def edit_video_too_long(
        self,
        telegram_id: int,
        message_id: int,
        language: str | None = None,
    ) -> None:
        """
        Tell the user every quality of the video is over Telegram's limit.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language for message.
        """
        mark_failed("file_too_large")
        coro = self._bot.edit_message_text(
            message_id=message_id,
            chat_id=telegram_id,
            text=_("every quality too large", locale=language or self.language),
        )
        await self._send(coro)

    async def send_post_without_media(
        self,
        telegram_id: int,
        language: str | None = None,
    ) -> None:
        """
        Tell the user the post has nothing to download: only text or links.

        :param telegram_id: Telegram ID of the user.
        :param language: Language for the message.
        """
        mark_failed("no_media")
        coro = self._bot.send_message(
            chat_id=telegram_id,
            text=_("post without media", locale=language or self.language),
        )
        await self._send(coro)

    async def edit_video_is_live(
        self,
        telegram_id: int,
        message_id: int,
        language: str | None = None,
    ) -> None:
        """
        Tell the user that a live stream can only be saved after it ends.

        :param telegram_id: Telegram ID of the user.
        :param message_id: Message ID.
        :param language: Language for message.
        """
        mark_failed("live_stream")
        coro = self._bot.edit_message_text(
            message_id=message_id,
            chat_id=telegram_id,
            text=_("video is live", locale=language or self.language),
        )
        await self._send(coro)

    async def edit_playlist_page(
        self,
        telegram_id: int,
        message_id: int,
        page: "PlaylistPage",
        language: str | None = None,
    ) -> None:
        """
        Turn the «processing» message into the menu of a playlist page.

        :param telegram_id: Telegram ID of the user.
        :param message_id: The «processing» message or the menu itself.
        :param page: The playlist page.
        :param language: Language for the message.
        """
        locale = language or self.language
        if not page.entries:
            mark_failed("playlist_empty")
            coro = self._bot.edit_message_text(
                chat_id=telegram_id,
                message_id=message_id,
                text=_("playlist empty", locale=locale),
            )
            await self._send(coro)
            return
        if page.pages:
            details = _("playlist details", locale=locale).format(
                count=page.count,
                page=page.page + 1,
                pages=page.pages,
            )
        else:
            details = _("playlist details mix", locale=locale).format(
                page=page.page + 1,
            )
        text = _("playlist menu", locale=locale).format(
            title=html.escape(page.title),
            details=details,
        )
        coro = self._bot.edit_message_text(
            chat_id=telegram_id,
            message_id=message_id,
            text=text,
            reply_markup=inline.get_playlist_keyboard(page, locale),
        )
        await self._send(coro)

    async def send_choose_quality(
        self,
        telegram_id: int,
        video_dto: VideoDTO,
        language: str | None = None,
        contenttype: ContentTypeEnum = ContentTypeEnum.VIDEO,
    ) -> Message | None:
        """
        Send choose quality.

        If thumbnail_url is provided, message will include photo.
        Otherwise, just text.

        :param telegram_id: Telegram ID of the user.
        :param video_dto: Video DTO.
        :param language: The language of the caption.
        :param contenttype: ContentType enum.
        """
        text = _(
            "choose quality",
            locale=language or self.language,
        ).format(title=video_dto.title_html)
        reply_markup = inline.get_video_formats_keyboard(
            labels=video_dto.unique_labels,
            contenttype=contenttype,
        )

        message: Message | None = None

        if video_dto.thumbnail_url:
            try:
                message = await self._bot.send_photo(
                    chat_id=telegram_id,
                    photo=video_dto.thumbnail_url,
                    caption=text,
                    reply_markup=reply_markup,
                )
            except (TelegramBadRequest, AiogramError) as e:
                logging.warning(
                    "Failed to send quality selection with photo for user %s: %s. "
                    "Falling back to text-only message.",
                    telegram_id,
                    e,
                )

        if not message:
            try:
                message = await self._bot.send_message(
                    chat_id=telegram_id,
                    text=text,
                    reply_markup=reply_markup,
                )
            except AiogramError as e:
                logging.error(
                    "Failed to send text-only quality selection to user %s: %s",
                    telegram_id,
                    e,
                )
                with new_scope() as scope:
                    scope.set_tag("url", video_dto.url)
                    capture_exception(e)
                return None

        return message

    async def send_hq_button(
        self,
        telegram_id: int,
        message_id: int,
        audio_dto: AudioDTO,
    ) -> None:
        """
        Send flac button.

        :param telegram_id: Telegram ID of the user.
        :param message_id:
        :param audio_dto:
        """
        reply_markup = inline.get_hq_keyboard(
            item_id=audio_dto.source_id or "",
        )

        try:
            await self._bot.edit_message_reply_markup(
                chat_id=telegram_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
        except (TelegramBadRequest, AiogramError) as e:
            logging.warning(
                "Failed to send flac button for user %s: %s. ",
                telegram_id,
                e,
            )
            with new_scope() as scope:
                scope.set_tag("url", audio_dto.url)
                capture_exception(e)
            return

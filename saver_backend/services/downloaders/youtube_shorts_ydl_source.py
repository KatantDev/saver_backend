import logging
from typing import Any, ClassVar

from yt_dlp import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.ydl_source import YtDlpController
from saver_backend.services.downloaders.youtube_video_ydl_source import (
    YOUTUBE_CHUNK_SIZE,
    YOUTUBE_DOWNLOAD_RETRIES,
    YOUTUBE_H264_FORMAT,
    YOUTUBE_PLAYER_CLIENTS,
    YOUTUBE_SOCKET_TIMEOUT,
    YouTubeClientRotationMixin,
    is_age_restricted,
    is_bot_check,
    is_gone,
    youtube_extractor_args,
)


class YouTubeShortsYdlController(YouTubeClientRotationMixin, YtDlpController):
    """Asynchronous controller for downloading videos from YT Shorts through yt-dlp."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.YOUTUBE_SHORTS_YDL
    # Prod drops ~1 in 5 YouTube downloads once while a retry passes (task 24)
    RETRIES_ON_ERROR: ClassVar[int] = 1
    # A blocked proxy gives 403 while the server itself can reach YouTube
    DIRECT_FALLBACK: ClassVar[bool] = True
    # Evenings: files time out through the server and the foreign proxies
    RU_FALLBACK: ClassVar[bool] = True
    COOKIES: ClassVar[bool] = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with custom yt-dlp parameters for YouTube."""
        super().__init__(*args, **kwargs)

        youtube_params = {
            "format": YOUTUBE_H264_FORMAT,
            "merge_output_format": "mp4",
            "extractor_args": youtube_extractor_args(YOUTUBE_PLAYER_CLIENTS[0]),
            "remote_components": ["ejs:github"],
            "http_chunk_size": YOUTUBE_CHUNK_SIZE,
            "retries": YOUTUBE_DOWNLOAD_RETRIES,
            "fragment_retries": YOUTUBE_DOWNLOAD_RETRIES,
            "socket_timeout": YOUTUBE_SOCKET_TIMEOUT,
        }
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=youtube_params["format"]
        )
        self._yt_dlp.params.update(youtube_params)

    async def get_video_info(self, url: str) -> dict[str, Any] | None:
        """
        Get video info, with specific handling for private/restricted videos.

        :param url: URL of the video.
        :return: Dictionary with video information or None on failure.
        """
        await self._prepare_routes()
        try:
            return await super().get_video_info(url)
        except DownloadError as e:
            await self._note_bot_check(e)
            # Prod 12-15.12: 550 shorts (195 people) failed with «Sign in to
            # confirm you're not a bot»; shorts tried 4 of 13 routes, while a
            # probe found each video on 3-4 of them. Every proxy, the server,
            # then every Russian proxy.
            if is_bot_check(e) and (
                self._next_route(bot_check=True) or self._retry_through_ru(e)
            ):
                return await self.get_video_info(url)
            if self._retry_without_embed(e):
                return await self.get_video_info(url)
            # Through a proxy seen as a Russian address music shorts answer
            # «blocked due to the claimed content»; 6 of 8 such shorts opened
            # from the server (prod 21-23.11)
            if self._retry_from_server(e):
                return await self.get_video_info(url)
            if await self._answer_region_blocked(e, url):
                return None
            age_restricted = is_age_restricted(e)
            if age_restricted or is_gone(e):
                logging.info("YouTube short is closed or gone: %s (%s)", url, e)
                await self.delete_processing_message()
                bot = self._telegram_bot_controller
                # Prod 17-31.12: 9 shorts for adults got the general error
                if age_restricted:
                    await bot.send_age_restricted_error(telegram_id=self._telegram_id)
                else:
                    await bot.send_content_not_found_error(
                        telegram_id=self._telegram_id,
                    )
                return None
            raise

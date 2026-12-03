import asyncio
import logging
from pathlib import Path
from typing import Any, ClassVar

from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.schema import AudioDTO
from saver_backend.services.downloaders.ydl_source import YtDlpController

# yt-dlp's answers for a track that is gone or closed
NOT_FOUND_HINTS = ("404", "not found", "private", "not available")


class SoundCloudYdlController(YtDlpController):
    """
    A SoundCloud track, sent as an audio file.

    Prod 24.11-03.12: 12 SoundCloud links were answered «not supported».
    SoundCloud gives a track only as an HLS stream of AAC, so it is downloaded
    by yt-dlp and sent as .m4a.
    """

    SOURCE: ClassVar[SourceEnum] = SourceEnum.SOUNDCLOUD_YDL
    COOKIES: ClassVar[bool] = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with an audio-only format."""
        super().__init__(*args, **kwargs)
        params = {
            "format": "bestaudio[ext=m4a]/bestaudio",
            "writethumbnail": False,
        }
        self._yt_dlp.params.update(params)
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=params["format"],
        )

    async def download_video(self) -> None:
        """Download the track and send it."""
        self._process_percent(16)
        try:
            info = await asyncio.to_thread(
                self._yt_dlp.extract_info,
                self._resolution.url,
                download=True,
            )
        except DownloadError as e:
            if any(hint in str(e).lower() for hint in NOT_FOUND_HINTS):
                logging.info("SoundCloud track not available: %s", self._resolution.url)
                await self.delete_processing_message()
                await self._telegram_bot_controller.send_content_not_found_error(
                    telegram_id=self._telegram_id,
                )
                return
            logging.error(
                "[soundcloud] download failed for %s: %s",
                self._resolution.url,
                e,
            )
            await self._send_error_message()
            return

        audio = self._audio_from_info(info or {})
        if audio is None:
            logging.error(
                "[soundcloud] no file after download: %s", self._resolution.url
            )
            await self._send_error_message()
            return
        try:
            self._process_percent(86)
            message = await self._telegram_bot_controller.send_finish_downloading_audio(
                audio=audio,
                telegram_id=self._telegram_id,
                message_id=self._message_id,
            )
            if message is None:
                await self._send_error_message()
        finally:
            Path(str(audio.path)).unlink(missing_ok=True)

    def _audio_from_info(self, info: dict[str, Any]) -> AudioDTO | None:
        downloads = info.get("requested_downloads") or []
        path = downloads[0].get("filepath") if downloads else None
        if not path or not Path(path).exists():
            return None
        artist = str(info.get("uploader") or "SoundCloud")
        track = str(info.get("title") or "Track")
        duration = info.get("duration")
        return AudioDTO(
            path=path,
            url=self._resolution.url,
            title=f"{artist} - {track}",
            artist=artist,
            track=track,
            duration=int(duration) if duration else None,
            source_id=str(info.get("id") or ""),
            quality="m4a",
            codec="aac",
        )

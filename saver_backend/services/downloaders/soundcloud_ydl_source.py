import asyncio
import logging
import re
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException
from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.schema import AudioDTO
from saver_backend.services.downloaders.ydl_source import YtDlpController

# yt-dlp's answers for a track that is gone or closed
NOT_FOUND_HINTS = ("404", "not found", "private", "not available")
# yt-dlp reads the site's public client id from soundcloud.com, and the prod
# server and its proxies get an AWS WAF challenge page there instead (03.12)
NO_CLIENT_ID = "Unable to extract client id"
WIDGET_URL = "https://w.soundcloud.com/player/?url="
WIDGET_SCRIPT_PREFIX = "https://widget.sndcdn.com/"
SCRIPT_RE = re.compile(r'<script[^>]+src="([^"]+)"')
# «client_id:a?"<id>":"<id>"» in the player's script; the last id is taken
CLIENT_ID_RE = re.compile(
    r'client_id:(?:\w+\?"[0-9a-zA-Z]{32}":)?"([0-9a-zA-Z]{32})"',
)
WIDGET_TIMEOUT = 20


async def widget_client_id(track_url: str) -> str | None:
    """
    The public client id from SoundCloud's embedded player.

    The player (w.soundcloud.com) is not behind the challenge, and the id
    in its script works with the API the same way.

    :param track_url: The track the player is opened for.
    :return: The id, or None when the player did not give it.
    """
    try:
        async with AsyncSession(
            impersonate="chrome", timeout=WIDGET_TIMEOUT
        ) as session:
            page = await session.get(WIDGET_URL + quote(track_url, safe=""))
            for src in reversed(SCRIPT_RE.findall(page.text)):
                if not src.startswith(WIDGET_SCRIPT_PREFIX):
                    continue
                script = await session.get(src)
                match = CLIENT_ID_RE.search(script.text)
                if match:
                    return match.group(1)
    except RequestException as e:
        logging.warning("[soundcloud] the player did not answer: %s", e)
    return None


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

    async def _extract(self) -> dict[str, Any] | None:
        """
        Download the track with yt-dlp.

        When yt-dlp cannot read the client id from soundcloud.com, the id is
        taken from the player and put in yt-dlp's cache, and it tries again.
        """
        try:
            return await asyncio.to_thread(
                self._yt_dlp.extract_info,
                self._resolution.url,
                download=True,
            )
        except DownloadError as e:
            if NO_CLIENT_ID not in str(e):
                raise
            client_id = await widget_client_id(self._resolution.url)
            if not client_id:
                raise
            logging.info("[soundcloud] client id taken from the player")
            self._yt_dlp.cache.store("soundcloud", "client_id", client_id)
        return await asyncio.to_thread(
            self._yt_dlp.extract_info,
            self._resolution.url,
            download=True,
        )

    async def download_video(self) -> None:
        """Download the track and send it."""
        self._process_percent(16)
        try:
            info = await self._extract()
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

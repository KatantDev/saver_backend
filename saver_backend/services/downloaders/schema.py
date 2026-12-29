import html
import json
import logging
import math
import re
import uuid
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union, cast

import ffmpeg
from instaloader import Post, PostSidecarNode, StoryItem
from pydantic import BaseModel, Field
from ymdantic.models import TrackType

from saver_backend.entities.enums import SourceEnum, VideoTheatreEnum
from saver_backend.entities.resolution import Resolution
from saver_backend.services.consts import MAX_FILE_SIZE_BYTES
from saver_backend.services.language_resolver import LanguageResolver
from saver_backend.settings import settings
from saver_backend.telegram_bot.keyboards.callback import VideoTranslationCallback

if TYPE_CHECKING:
    from aiogram.types import Audio as TgAudio
    from aiogram.types import Video as TgVideo


# yt-dlp ``live_status`` values for a stream that cannot be saved yet.
# «post_live» is not one of them: the broadcast is over and YouTube already
# gives its recording while it prepares the final file, sometimes for hours.
# 31 of 34 «the broadcast is not over» answers on prod on 21-23.11 were such.
LIVE_STATUSES = frozenset({"is_live", "is_upcoming"})


def is_live_stream(info: dict[str, Any]) -> bool:
    """
    Tell whether yt-dlp returned a live, scheduled or still processing stream.

    Such a page only has an endless HLS feed, so the quality menu is empty and
    the user used to get «No formats available» without the reason.

    :param info: yt-dlp info dict.
    :return: True when the video can only be saved after the broadcast ends.
    """
    return bool(info.get("is_live")) or info.get("live_status") in LIVE_STATUSES


# YouTube refuses a scheduled stream or premiere with an error, not an info dict
LIVE_ERROR_HINTS = ("live event will begin", "premieres in", "premiere will begin")


def is_live_error(error: BaseException) -> bool:
    """
    Tell whether yt-dlp failed because the stream has not started yet.

    :param error: Exception raised while getting the video info.
    :return: True for a scheduled live event or premiere.
    """
    message = str(error).lower()
    return any(hint in message for hint in LIVE_ERROR_HINTS)


# Telegram refuses a caption over 1024 characters («message caption is too
# long», 24 TikTok videos on prod on 21-23.11: the title there is the whole
# description with hashtags). The rest of the caption (link, channel, signature)
# needs under 200.
MAX_CAPTION_TITLE_LENGTH = 800
# yt-dlp has no title for an Instagram post and makes one up from the author:
# «Video by name», «Post by name», «Story by name». Since posts are read
# through yt-dlp (24.11) captions showed it; the caption is the link instead,
# as before (Bulat 28.11)
INSTAGRAM_PLACEHOLDER_TITLE_RE = re.compile(r"^(?:Video|Post|Story) by [\w.]+$")


def is_placeholder_title(title: str | None, url: str | None) -> bool:
    """
    Tell a title yt-dlp made up for an Instagram post.

    :param title: Title of the content.
    :param url: Link the user sent.
    :return: True for «Video by name» and the like on an Instagram link.
    """
    if not title or "instagram" not in (url or ""):
        return False
    return INSTAGRAM_PLACEHOLDER_TITLE_RE.match(title.strip()) is not None


def caption_title(title: str | None) -> str:
    """
    Title as it is shown in a caption, cut so the caption fits Telegram's limit.

    :param title: Full title of the content.
    :return: The title, at most MAX_CAPTION_TITLE_LENGTH characters.
    """
    title = title or ""
    if len(title) <= MAX_CAPTION_TITLE_LENGTH:
        return title
    return title[: MAX_CAPTION_TITLE_LENGTH - 1].rstrip() + "…"


def caption_description(description: str | None) -> str:
    """
    Text of the post under the link, folded after a few lines.

    Bulat 28.11: people keep the text of a post too (a recipe, say). A long one
    is folded so the caption does not turn into an essay under the video;
    the user opens it with a tap.

    :param description: Text of the post as the site gives it.
    :return: HTML for the caption, empty when the post has no text.
    """
    text = (description or "").strip()
    if not text:
        return ""
    # Cut first, then escape: Telegram counts the limit on the shown text.
    # The leading line break leaves an empty line under the link, so the
    # quote does not stick to it (Bulat 01.12)
    return f"\n<blockquote expandable>{html_text(caption_title(text))}</blockquote>\n"


def html_text(text: str | None) -> str:
    """
    Text made safe for a message sent in HTML mode.

    Titles come from the sites as plain text; one with «<3» in it made Telegram
    refuse the whole message («can't parse entities: Unsupported start tag "3"»,
    TikTok on prod on 22-23.11).

    :param text: Plain text from a site.
    :return: The text with «&», «<», «>» and quotes written as HTML entities.
    """
    return html.escape(text or "", quote=True)


class BaseContentDTO(BaseModel):
    """Base DTO for any cachable content."""

    source_id: str | None = None
    url: str | None = None
    title: str | None = None
    # Text of the post, shown under the link where the title says nothing
    description: str | None = None
    quality: str | None = "best"

    @property
    def filename(self) -> str:
        """Generate a sanitized filename for tg upload with length constraints."""

        # Line breaks and other control characters too: the name goes into an
        # upload header, and with one in it the request is refused before it is
        # sent («Forbidden control character detected in headers», dev 23.11, a
        # tweet with a multi-line text).
        filename = re.sub(
            r'[\\/*?:"<>|;\x00-\x1f\x7f]',
            " ",
            self.title or self.source_id or "media_file",
        )
        len_filename = len(filename)
        len_suffix = len(settings.telegram_filename_sufix)
        if len_filename + len_suffix > 60:
            filename = (
                filename[: 60 - len_filename - len_suffix]
                + settings.telegram_filename_sufix
            )
            filename = re.sub(r"[\.\[\]\(\)]*", "", re.sub(r" +", "_", filename))
        else:
            filename = filename + settings.telegram_filename_sufix

        return filename


class FormatDTO(BaseModel):
    """Data Transfer Object for a specific video format."""

    format_id: str
    resolution: str
    fps: float = 30.0
    language: str | None = None
    filesize: int | None = None  # bytes

    @property
    def label(self) -> str:
        """
        Generate a user-friendly label for this format's quality (e.g., '1080p').

        This label should NOT include language, as it's used for grouping.

        :return: A string label like '1080p'.
        """
        try:
            parts = self.resolution.split("x")
            if len(parts) == 2:
                height = int(parts[1])
                return f"{height}p"
        except ValueError, IndexError:
            pass
        return self.resolution

    @property
    def height(self) -> int:
        """
        Extract the video height from the resolution string safely.

        :return: The integer value of the height, or 0 if it cannot be parsed.
        """
        try:
            # Extracts '1080' from '1920x1080'
            return int(self.resolution.split("x")[1])
        except ValueError, IndexError:
            # Return 0 for non-standard resolutions like "audio only"
            return 0

    @property
    def language_button_text(self) -> str:
        """
        Generate a user-friendly button text for language selection.

        :return: A string for the button, e.g., "English".
        """
        if self.language is None:
            return "Default"
        return LanguageResolver(language=self.language).display_name

    @property
    def formatted_filesize(self) -> str | None:
        """
        Return a human-readable filesize string (e.g., '15.7 MB').

        :return: Human-readable string or None if filesize is not set.
        """
        if self.filesize is None or self.filesize == 0:
            return None
        size_bytes = self.filesize
        if size_bytes == 0:
            return "0 B"
        size_name = ("B", "KB", "MB", "GB", "TB")
        i = math.floor(math.log(size_bytes, 1024))
        p = math.pow(1024, i)
        s = round(size_bytes / p, 2)
        return f"{s} {size_name[i]}"

    @classmethod
    def from_yt_dlp(
        cls,
        format_info: dict[str, Any],
        duration: float | None,
    ) -> Optional["FormatDTO"]:
        """
        Create a FormatDTO instance from a yt-dlp format info dictionary.

        :param format_info: The dictionary from yt_dlp.extract_info for a single format.
        :param duration: The total duration of the video in seconds.
        :return: A FormatDTO instance or None if essential data is missing.
        """
        format_id = format_info.get("format_id")
        resolution = format_info.get("resolution")
        height = format_info.get("height")
        if isinstance(height, int) and (not resolution or "x" not in resolution):
            # VK's plain https files say «720p» and no width: still a quality
            resolution = f"{format_info.get('width') or 0}x{height}"
        if not resolution or len(resolution.split("x")) != 2:
            return None
        if not format_id:
            return None

        filesize = format_info.get("filesize") or format_info.get("filesize_approx")
        if not filesize and duration:
            vbr = format_info.get("vbr") or 0
            abr = format_info.get("abr") or 0
            tbr = format_info.get("tbr") or 0
            total_bitrate_kbps = (vbr + abr) or tbr

            if total_bitrate_kbps > 0:
                total_bitrate_bps = total_bitrate_kbps * 1000 / 8
                filesize = int(total_bitrate_bps * duration)

        return cls(
            format_id=format_id,
            resolution=resolution,
            fps=format_info.get("fps") or 30.0,
            language=format_info.get("language"),
            filesize=filesize,
        )


def every_quality_is_oversized(info: dict[str, Any]) -> bool:
    """
    Whether the video has qualities and each one is over Telegram's limit.

    A recording of 20-30 hours is over 2 GB even in 144p. The menu came out
    empty and the bot said «no formats, try later» (3 on prod on 24-25.11).

    :param info: The dictionary from yt_dlp.extract_info.
    :return: True when sizes are known and none fits.
    """
    duration = info.get("duration")
    sizes = []
    for format_info in info.get("formats") or []:
        if "none" in (format_info.get("vcodec"), format_info.get("acodec")):
            continue
        dto = FormatDTO.from_yt_dlp(format_info, duration)
        if dto and dto.filesize:
            sizes.append(dto.filesize)
    return bool(sizes) and all(size > MAX_FILE_SIZE_BYTES for size in sizes)


class VideoDTO(BaseContentDTO):
    """Data Transfer Object for Video."""

    path: Path | None = None
    thumbnail: str | Path | None = None
    thumbnail_url: str | None = None

    channel: str | None = None
    channel_id: str | None = None
    channel_url: str | None = None

    duration: int | None = None
    width: int | None = None
    height: int | None = None
    ext: str | None = None
    season: str | None = None
    translation: str | None = None
    episode: str | None = None
    direct_download_url: str | None = None
    # Instagram gave the video without any sound track (it mutes licensed
    # music for some regions)
    no_audio: bool = False

    formats: list[FormatDTO] = Field(default_factory=list)

    @property
    def unique_formats(self) -> dict[str, list[FormatDTO]]:
        """
        Group available formats by a unique display label (e.g., '1080p').

        This helps in creating a clean UI where one button can represent
        multiple underlying formats (e.g., same resolution with different languages).

        :return: A dictionary mapping a label to a list of matching FormatDTOs.
        """
        grouped: dict[str, list[FormatDTO]] = defaultdict(list)
        for fmt in self.formats:
            if "audio only" not in fmt.resolution:
                grouped[fmt.label].append(fmt)
        sorted_grouped = sorted(
            grouped.items(),
            key=lambda item: item[1][0].height if item[1] else 0,
            reverse=True,
        )
        return dict(sorted_grouped)

    def get_formats_by_label(self, label: str) -> list[FormatDTO]:
        """
        Get a list of available formats by label.

        :param label: The label to get available formats for.
        :return: A list of available formats.
        """
        return self.unique_formats.get(label) or []

    @property
    def unique_labels(self) -> list[str]:
        """
        Return a set of unique labels (e.g., '1080p', '720p', etc).

        :return: A set of unique labels.
        """
        return list(self.unique_formats.keys())

    @property
    def title_html(self) -> str:
        """
        Return the title of the video formatted as html.

        :return: html string
        """
        if is_placeholder_title(self.title, self.url):
            return f"{html_text(self.url)}\n{caption_description(self.description)}"
        return self._titled_html()

    def _titled_html(self) -> str:
        if self.quality is not None and self.quality not in ["best", "default"]:
            qualities = {}
            for key, formats in self.unique_formats.items():
                for fmt in formats:
                    qualities[fmt.format_id] = key
            if qualities:
                # Empty when the file came under another id than the menu had
                label = qualities.get(self.quality, "")
                quality = f"[{label}]".replace("p", "") if label else ""
            else:
                quality = f"[{self.quality}]".replace("p", "")
        else:
            quality = ""
        # Cut first, then escape: Telegram counts the limit on the shown text
        title = html_text(caption_title(self.title))
        url = html_text(self.url)
        if self.channel and self.channel_url:
            title_html = (
                f'<b>{title}\u00a0<a href="{url}">{quality or "→"}</a></b>'
                f"\n\n"
                f"#{html_text(self.channel.replace(' ', '_'))}"
                f'<a href="{html_text(self.channel_url)}">\u00a0→</a>'
                f"\n"
            )
        elif self.title:
            if quality:
                title_html = f'<b>{title}\u00a0<a href="{url}">{quality}\n</a></b>'
            else:
                title_html = f'<b>{title}\u00a0<a href="{url}">→\n</a></b>'

            for line in (self.season, self.episode, self.translation):
                title_html += f"› {html_text(str(line))}\n" if line else ""  # noqa RUF001

        else:
            title_html = f"{url}\n"
        return title_html

    def get_format_by_id(self, format_id: str) -> FormatDTO | None:
        """
        Get a FormatDTO by its ID.

        :param format_id: The ID of the format to get.
        :return: A FormatDTO instance.
        """
        return next(
            (fmt for fmt in self.formats if fmt.format_id == format_id),
            None,
        )

    @classmethod
    def get_video_dimensions_ffmpeg(
        cls,
        file_path: Path,
    ) -> tuple[int | None, int | None]:
        """
        Get video dimensions (width and height) using ffmpeg probe.

        Args:
            file_path (Path): Path to the video file.

        Returns:
            tuple: A tuple (width, height) as integers if successful,
                   otherwise (None, None)
        """
        try:
            if not file_path.exists():
                return None, None
            probe = ffmpeg.probe(str(file_path))
            video_stream = next(
                (
                    stream
                    for stream in probe["streams"]
                    if stream["codec_type"] == "video"
                ),
                None,
            )
            if video_stream:
                w = int(video_stream["width"])
                h = int(video_stream["height"])
                return w, h
        except Exception as e:
            logging.warning(f"Ошибка: {e}")
        return None, None

    @classmethod
    def from_yt_dlp(
        cls,
        info: dict[str, Any],
        quality: str = "best",
        file_path: Path | None = None,
        extract_direct_links: bool = False,
    ) -> "VideoDTO":
        """
        Create a VideoDTO instance from a yt-dlp info dictionary.

        :param info: The dictionary from yt_dlp.extract_info.
        :param quality: The quality of the video.
        :param file_path: The path to the downloaded video file.
        :param extract_direct_links: Whether to extract direct links.
        :return: A VideoDTO instance.
        """
        if not file_path:
            file_path = Path("dummy")

        direct_download_url = info.get("url") if extract_direct_links else None
        title = info.get("fulltitle") or info.get("title")
        channel = info.get("channel", "")
        channel_id = info.get("uploader_id", "")
        channel_url = info.get("uploader_url", "")
        duration = info.get("duration")

        available_formats = []
        # Qualities whose stream is over Telegram's limit: the plain file of
        # the same quality has no size of its own and is as big
        oversized_heights = set()
        for format_info in info.get("formats", []):
            vcodec = format_info.get("vcodec")
            acodec = format_info.get("acodec")
            if vcodec == "none":
                continue
            if acodec == "none":
                continue
            dto = FormatDTO.from_yt_dlp(format_info, duration)
            if not dto:
                continue

            if dto.filesize and dto.filesize > MAX_FILE_SIZE_BYTES:
                logging.info(
                    "Skipping format %s due to size limit: %s > %s",
                    dto.format_id,
                    dto.filesize,
                    MAX_FILE_SIZE_BYTES,
                )
                if dto.height:
                    oversized_heights.add(dto.height)
                continue

            available_formats.append(dto)

        available_formats = [
            fmt
            for fmt in available_formats
            if not (
                fmt.resolution.startswith("0x")
                and not fmt.filesize
                and fmt.height in oversized_heights
            )
        ]

        # VK lists a plain https file (no width) next to the stream of the same
        # quality. Both landed under one button, and after picking a quality
        # the bot asked to choose between two «Default» languages (dev and prod
        # on 24.11). The stream stays: it is faster and its size is known.
        stream_heights = {
            fmt.height
            for fmt in available_formats
            if not fmt.resolution.startswith("0x")
        }
        available_formats = [
            fmt
            for fmt in available_formats
            if not (fmt.resolution.startswith("0x") and fmt.height in stream_heights)
        ]

        unique_formats = list(
            {(f.resolution, f.language): f for f in available_formats}.values(),
        )
        _width = int(w) if (w := info.get("width")) else None
        _height = int(h) if (h := info.get("height")) else None
        if file_path and (_width is None or _height is None):
            _width, _height = cls.get_video_dimensions_ffmpeg(file_path)

        return cls(
            path=file_path,
            thumbnail_url=info.get("thumbnail"),
            title=title,
            channel=channel,
            channel_id=channel_id,
            channel_url=channel_url,
            direct_download_url=direct_download_url,
            url=info.get("original_url"),
            source_id=info.get("id"),
            width=_width,
            height=_height,
            quality=quality,
            formats=unique_formats,
            duration=int(duration) if duration else None,
            ext=info.get("ext"),
        )

    @classmethod
    def from_tikwm(
        cls,
        data: "TikWMData",
        url: str,
        quality: str = "default",
    ) -> "VideoDTO":
        """
        Create a VideoDTO instance from TikWM API data.

        :param data: The 'data' object from the TikWM API response.
        :param url: The original URL provided by the user.
        :param quality: The quality identifier for this video.
        :return: A populated VideoDTO instance.
        """
        return cls(
            direct_download_url=data.play,
            thumbnail_url=data.cover or None,
            title=data.title,
            filename=data.title,
            description=data.author_name,
            url=url,
            source_id=data.id,
            duration=data.duration,
            quality=quality,
        )

    @classmethod
    def from_instaloader(
        cls,
        item: Post | StoryItem | PostSidecarNode,
        url: str,
        source_id: str,
        caption: str | None = None,
    ) -> "VideoDTO":
        """Creates a VideoDTO from an Instaloader Post or StoryItem."""
        duration: int | None = None
        direct_download_url: str | None = None

        if item.video_url:
            direct_download_url = item.video_url

        if isinstance(item, Post) and item.is_video:
            duration = int(item.video_duration) if item.video_duration else None

        thumbnail_url = getattr(item, "url", getattr(item, "display_url", None))

        title = caption or getattr(item, "caption", None)

        return cls(
            url=url,
            source_id=source_id,
            title=title,
            filename=title,
            duration=duration,
            direct_download_url=direct_download_url,
            thumbnail_url=thumbnail_url,
        )

    @classmethod
    def from_kinovod(
        cls,
        video_dto: "VideoDTO",
        videotheatre_dto: "VideoTheatreDTO",
        resolution: Resolution,
    ) -> "VideoDTO":
        """Creates a VideoDTO from Kinovod fsm data."""
        url = resolution.url
        season_label = videotheatre_dto.selected_season_title
        episode_label = videotheatre_dto.selected_episode_title

        if resolution.metadata["type"] == VideoTheatreEnum.FILM:
            season_label = ""
            episode_label = ""

        title = videotheatre_dto.title

        if video_dto.path:
            (video_dto.width, video_dto.height) = cls.get_video_dimensions_ffmpeg(
                video_dto.path,
            )

        return cls(
            path=video_dto.path,
            source_id=videotheatre_dto.source_id,
            url=url,
            width=video_dto.width,
            height=video_dto.height,
            ext=video_dto.ext,
            title=title,
            filename=(title or "") + (videotheatre_dto.suffix or ""),
            quality=videotheatre_dto.quality_real,
            thumbnail_url=videotheatre_dto.thumbnail_url,
            season=season_label or "",
            translation=videotheatre_dto.selected_translation or "",
            episode=episode_label or "",
        )

    @classmethod
    def from_seekinai(
        cls,
        video_dto: "VideoDTO",
        seekinaifj: "SeekinAiFromJson",
        source_id: str,
        resolution_url: str,
    ) -> "VideoDTO":
        """Creates a VideoDTO from SeekinAi object."""
        return cls(
            path=video_dto.path,
            width=video_dto.width,
            height=video_dto.height,
            source_id=source_id,
            url=resolution_url,
            ext="mp4",
            title=seekinaifj.title or "",
            filename=seekinaifj.title or "",
            quality="best",
            thumbnail_url=seekinaifj.image_url,
        )


class PhotoDTO(BaseContentDTO):
    """Data Transfer Object for Photo."""

    path: Path | None = None
    media_url: str | None = None

    @classmethod
    def from_tikwm(
        cls,
        image_url: str,
        data: "TikWMData",
        resolution_url: str,
    ) -> "PhotoDTO":
        """Create a PhotoDTO instance from TikWM API data."""
        return cls(
            media_url=image_url,
            url=resolution_url,
            title=data.title,
            source_id=data.id,
        )

    @classmethod
    def from_vk_api(
        cls,
        photo_data: dict[str, Any],
        resolution_url: str,
    ) -> Optional["PhotoDTO"]:
        """
        Create PhotoDTO from VK API photo object.

        Automatically selects the best quality size.
        """
        sizes = photo_data.get("sizes", [])
        if not sizes:
            return None

        type_priority = {"w": 10, "z": 9, "y": 8, "x": 7, "m": 5, "s": 1}
        sorted_sizes = sorted(
            sizes,
            key=lambda s: (
                s.get("width", 0),
                type_priority.get(str(s.get("type", "")), 0),
            ),
            reverse=True,
        )
        best_url = sorted_sizes[0].get("url")

        if not best_url:
            return None

        return cls(
            media_url=best_url,
            url=resolution_url,
            source_id=str(photo_data.get("id", "")),
        )

    @classmethod
    def from_instaloader(
        cls,
        item: Post | StoryItem | PostSidecarNode,
        url: str,
        source_id: str,
        caption: str | None = None,
    ) -> "PhotoDTO":
        """
        Creates a PhotoDTO from Instaloader metadata WITHOUT a local file path.

        This is used for direct URL downloads.
        """
        media_url = getattr(item, "url", getattr(item, "display_url", None))

        return cls(
            url=url,
            source_id=source_id,
            title=caption or getattr(item, "caption", None),
            media_url=media_url,
        )

    @classmethod
    def from_url(
        cls,
        image_url: str,
        source_id: str,
        resolution_url: str,
    ) -> "PhotoDTO":
        """Create a PhotoDTO instance from url."""
        return cls(
            media_url=image_url,
            url=resolution_url,
            title="",
            source_id=source_id,
        )


class AudioDTO(BaseContentDTO):
    """Data Transfer Object for Audio."""

    path: str | Path | None = None
    media_url: str | None = None
    duration: int | None = None
    artist: str | None = None
    track: str | None = None
    track_url: str | None = None
    album_url: str | None = None
    thumbnail_url: str | None = None
    thumbnail: str | Path | None = None
    flac: bool = False
    codec: str = "mp3"

    direct_download_url: str | None = None

    @classmethod
    def from_tikwm(cls, data: "TikWMData", resolution_url: str) -> "AudioDTO | None":
        """Create an AudioDTO instance from TikWM API data."""
        if not data.music:
            return None

        return cls(
            media_url=data.music,
            title=cls._get_audio_title(data, resolution_url),
            duration=data.duration,
            url=resolution_url,
            source_id=data.id,
        )

    @staticmethod
    def _get_audio_title(data: "TikWMData", resolution_url: str) -> str:
        """Generate a meaningful title for the audio track."""
        url_match = re.search(r"/([\w-]+)/?$", resolution_url)
        base_name = url_match.group(1) if url_match else (data.title or data.id)
        # Remove invalid characters for most filesystems
        safe_name = re.sub(r'[\\/*?:"<>|]', "", base_name)
        # Truncate to avoid "Filename too long" errors
        return safe_name[:150].strip() or str(uuid.uuid4())

    @classmethod
    def from_vk_api(
        cls,
        audio_data: dict[str, Any],
        resolution_url: str,
    ) -> Optional["AudioDTO"]:
        """Create AudioDTO from VK API audio object."""
        owner_id = audio_data.get("owner_id")
        aid = audio_data.get("id")

        if not owner_id or not aid:
            return None

        source_id = f"{owner_id}_{aid}"
        audio_url = audio_data.get("url")

        if not audio_url:
            # URL может отсутствовать из-за ограничений правообладателя
            return None

        artist = audio_data.get("artist") or "Unknown"
        title = audio_data.get("title") or "Track"
        full_title = f"{artist} - {title}"

        return cls(
            media_url=audio_url,
            url=resolution_url,
            title=full_title,
            # Telegram shows these as the performer and the track name;
            # without them the player said «Unknown»
            artist=artist,
            track=title,
            duration=audio_data.get("duration"),
            source_id=source_id,
        )

    @classmethod
    def from_yandexmusic(
        cls,
        audio_data: dict[str, Any],
        resolution_url: str,
    ) -> Optional["AudioDTO"]:
        """Create AudioDTO from yandex music audio object."""
        source_id = audio_data.get("id")

        if not source_id:
            return None

        duration = audio_data.get("duration")
        if isinstance(duration, float):
            duration = int(duration)

        audio_url = audio_data.get("url", "")

        track_url = audio_data.get("original_url", "")
        album_url = track_url.split("/track")[0]
        track = audio_data.get("track")
        entries = audio_data.get("entries", [])
        if entries:
            thumbnail_url = entries[0].get("thumbnail")
            artist = entries[0].get("artist")
        else:
            thumbnail_url = audio_data.get("thumbnail")
            artist = audio_data.get("artist")
        title = f"{artist} — {track}"
        thumbnail_url = thumbnail_url.replace("/orig", "/300x300")
        return cls(
            media_url=audio_url,
            url=resolution_url,
            title=title,
            duration=duration,
            source_id=source_id,
            artist=artist,
            track=track,
            track_url=track_url,
            album_url=album_url,
            thumbnail_url=thumbnail_url,
        )

    @classmethod
    def from_yandmatic(
        cls,
        track: TrackType,
        audio_url: str,
        resolution_url: str,
        album_id: Optional[str] = None,
        quality: str = "mp3",
        codec: str = "mp3",
    ) -> Optional["AudioDTO"]:
        """Create AudioDTO from yndmatic audio object."""
        if track.id is None:
            return None
        title = f"{track.artists_names} — {track.title}"
        thumbnail_url = None
        # check for thumbnail in albums if available, it may differ from track thumb
        if album_id and track.albums:
            for album in track.albums:
                if str(album.id) == str(album_id):
                    if album.cover_uri:
                        thumbnail_url = album.cover_uri
                    break
        # take default thumbnail from track model
        if thumbnail_url is None:
            thumbnail_url = track.cover_uri
        if thumbnail_url is not None:
            thumbnail_url = thumbnail_url.replace("%%", "300x300")
            thumbnail_url = (
                thumbnail_url
                if thumbnail_url.startswith("http")
                else "https://" + thumbnail_url
            )

        if "/track/" in resolution_url:
            album_url = resolution_url.split("/track/", maxsplit=1)[0]
        else:
            album_url = resolution_url
        isflac = quality == "flac"
        return cls(
            media_url=audio_url,
            url=resolution_url,
            title=title,
            duration=int(track.duration_ms / 1000) if track.duration_ms else None,
            source_id=str(track.id),
            artist=track.artists_names,
            track=(track.title or "")
            + (" [FLAC]" if isflac else f" [{quality.upper()}]"),
            track_url=resolution_url,
            album_url=album_url,
            thumbnail_url=thumbnail_url,
            quality=quality,
            flac=isflac,
            codec=codec,
        )

    @property
    def title_html(self) -> Optional[str]:
        """Make html title string."""
        track_url = self.track_url
        if track_url:
            _title_html = (
                f"<a href='{html_text(track_url)}'>{html_text(self.track)}</a>"
            )
        else:
            _title_html = f"<a href='{html_text(self.url)}'>{html_text(self.title)}</a>"
        return _title_html


class PhotoListDTO(BaseContentDTO):
    """Data Transfer Object for a list of photos (slideshow)."""

    photos: list[PhotoDTO]
    audio: AudioDTO | None = None

    @classmethod
    def from_tikwm(cls, data: "TikWMData", resolution_url: str) -> "PhotoListDTO":
        """
        Create a PhotoListDTO instance from TikWM API data.

        This method encapsulates the logic for building the entire slideshow object.
        """
        photos = []
        if data.images:
            photos = [
                PhotoDTO.from_tikwm(
                    image_url=img_url,
                    data=data,
                    resolution_url=resolution_url,
                )
                for img_url in data.images
            ]

        audio = AudioDTO.from_tikwm(data=data, resolution_url=resolution_url)

        return cls(
            photos=photos,
            audio=audio,
            source_id=data.id,
            url=resolution_url,
            title=data.title,
        )


class VideoTheatreItemDTO(BaseModel):
    """Data Transfer Object for a video theater item."""

    title: Optional[str] = None

    @staticmethod
    def _get_crc_32(text: str) -> str:
        import zlib

        """Returns a deterministic 32-bit hash for a string."""
        hash_int = zlib.crc32(text.encode("utf-8"))
        return str(hash_int & 0xFFFFFFFF)

    @property
    def label(self) -> str:
        """Get the label for TG buttons: title of season or episode."""
        if not self.title:
            return ""
        if len(self.title.encode()) > 54 or ":" in self.title:
            return self._get_crc_32(self.title)

        return self.title or ""


class VideoTrackDTO(VideoTheatreItemDTO):
    """Data Transfer Object for a video track in EpisodeDTO."""

    quality: Optional[str] = None
    translation: str = ""
    urls: list[str] = []

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)
        self.title = self.translation

    def _normalize_translation_key(self, translation_name: str) -> str:
        """Normalize length of translation key."""
        if not translation_name:
            return "Unknown"

        prefix = VideoTranslationCallback.__prefix__
        encoded_len = len(f"{prefix}:{translation_name}".encode())
        if encoded_len > 64:
            _translation = re.sub(
                r'[^A-Za-z0-9\s!@#$%^&*()_+\-=\[\]{};:\'",.<>/?\\|`~]',
                "",
                translation_name,
            ).strip()

            pattern = r'^[0-9\s!@#$%^&*()_+\-=\[\]{};:\'",.<>/?\\|`~]+$'

            if not _translation or bool(re.match(pattern, _translation)):
                _translation = self._get_crc_32(translation_name)
        else:
            _translation = translation_name
        return _translation.lower()


class EpisodeDTO(VideoTheatreItemDTO):
    """Data Transfer Object for episodes in online theaters."""

    id: Optional[int] = None
    video_tracks: list[VideoTrackDTO] = [VideoTrackDTO()]


class SeasonDTO(VideoTheatreItemDTO):
    """Data Transfer Object for seasons in online theaters."""

    episodes: list[EpisodeDTO] = []


class VideoTheatreDTO(BaseContentDTO):
    """Data Transfer Object for Video from online theaters."""

    raw_data: Optional[str] = None
    dto_dict: dict[str, Any] = {}
    suffix: Optional[str] = None
    thumbnail_url: Optional[str] = None
    perevod_from_html: Optional[str] = None
    proxy: Optional[str] = None
    qualities: list[str] = []
    quality_real: Optional[str] = None
    seasons: list[SeasonDTO] = []
    selected_season: SeasonDTO = SeasonDTO()
    episodes: list[EpisodeDTO] = []
    selected_episode: EpisodeDTO = EpisodeDTO()
    selected_translation: Optional[str] = None
    available_translations: dict[str, Any] = {}
    selected_season_title: Optional[str] = None
    translation_label: Optional[str] = None
    selected_episode_title: Optional[str] = None
    selected_track: VideoTrackDTO = VideoTrackDTO()

    @classmethod
    def from_raw_data(
        cls,
        raw_data: str,
        resolution_url: str,
        title: str,
        thumbnail_url: str,
        proxy: str,
        perevod_from_html: Optional[str] = None,
    ) -> "VideoTheatreDTO":
        """
        Create a VideoTheatreDTO from raw scraping data.

        This factory method is used when building the DTO from directly scraped
        HTML/JSON data before any user interaction (seasons/qualities selection).

        Args:
            raw_data: Raw scraped data (typically JSON string containing video info)
            resolution_url: URL pointing to the video resolution/playlist
            title: Title of the video content
            thumbnail_url: URL of the video thumbnail image
            proxy: Proxy server URL to use for requests
            perevod_from_html: Optional translation info extracted from HTML

        Returns:
            VideoTheatreDTO: Populated DTO instance with source_id derived from URL
        """
        source_id = resolution_url.rsplit("/", maxsplit=1)[-1]
        return cls(
            title=title,
            url=resolution_url,
            source_id=source_id,
            thumbnail_url=thumbnail_url,
            perevod_from_html=perevod_from_html,
            proxy=proxy,
            raw_data=raw_data,
        )

    @classmethod
    def from_fsm_data(
        cls,
        fsm_data: dict[str, Any],
        resolution: Resolution,
    ) -> "VideoTheatreDTO":
        """
        Create a VideoTheatreDTO from FSM context data.

        This factory method reconstructs the DTO after user selections have been
        made in an FSM workflow (e.g., chosen season, episode, quality, translation).

        The method extracts nested data from the FSM context, builds a unique
        source_id by appending suffixes from user selections, and populates
        all video navigation fields.

        Args:
            fsm_data: Dictionary from FSM context containing:
                - quality_label: User-selected quality (e.g., '1080p')
                - season_label: User-selected season (e.g., 'Season 1')
                - translation_label: User-selected translation/voiceover
                - episode_label: User-selected episode (e.g., 'Episode 1')
                - dto_dict: JSON string containing nested structure with:
                    - title: Video title
                    - thumbnail_url: Thumbnail URL
                    - perevod_from_html: Translation info
                    - videotheatre_dto: Contains proxy and original dto_dict
                        with seasons and translations data
            resolution: the video resolution

        Returns:
            VideoTheatreDTO: Populated DTO instance with all selection fields
                            and a source_id that includes user choices as suffix.

        """
        quality_label = fsm_data.get("quality_label", "")
        season_label = fsm_data.get("season_label", "")
        translation_label = fsm_data.get("translation_label", "")
        episode_label = fsm_data.get("episode_label", "")

        videotheatre_fsm = VideoTheatreDTO.model_validate(
            json.loads(fsm_data.get("videotheatre_dto", "{}")),
        )
        videotheatre_dto = VideoTheatreDTO.model_validate(videotheatre_fsm.dto_dict)
        title = videotheatre_fsm.title
        thumbnail_url = videotheatre_fsm.thumbnail_url
        perevod_from_html = videotheatre_fsm.perevod_from_html

        seasons = videotheatre_dto.seasons

        selected_season = cast(
            SeasonDTO,
            cls.get_selected_season_or_episode(seasons, season_label),
        )
        episodes = selected_season.episodes
        selected_episode = cast(
            EpisodeDTO,
            cls.get_selected_season_or_episode(episodes, episode_label),
        )

        selected_season_title = selected_season.title or ""
        selected_episode_title = selected_episode.title or ""

        available_translations, quality_real = cls.get_translations(
            episode=selected_episode,
            qualities=videotheatre_dto.qualities,
            quality_label=quality_label,
        )

        suffix = ""
        if season_label:
            suffix += "_" + selected_season_title.replace(" сезон", "")
        if episode_label:
            suffix += "_" + selected_episode_title.replace(" серия", "").replace(
                " выпуск",
                "",
            )

        if translation_label:
            suffix += "_" + available_translations[translation_label]

        if resolution.metadata["type"] == VideoTheatreEnum.FILM:
            selected_season_title = ""
            selected_episode_title = ""

        source_id = resolution.url.split("/")[-1]

        if "," in (perevod_from_html or ""):
            perevod_from_html = ""

        selected_track = cls.get_selected_track(
            selected_episode=selected_episode,
            quality_label=quality_real,
            translation_label=translation_label,
        )

        return cls(
            title=title,
            source_id=source_id + suffix,
            suffix=suffix,
            url=resolution.url,
            thumbnail_url=thumbnail_url,
            perevod_from_html=perevod_from_html,
            proxy=videotheatre_fsm.proxy,
            quality=quality_label,
            quality_real=quality_real,
            qualities=videotheatre_dto.qualities,
            seasons=seasons,
            selected_season=selected_season,
            episodes=episodes,
            selected_episode=selected_episode,
            available_translations=available_translations,
            selected_season_title=selected_season_title,
            translation_label=translation_label,
            selected_episode_title=selected_episode_title,
            selected_translation=selected_track.translation,
            selected_track=selected_track,
        )

    @staticmethod
    def get_selected_season_or_episode(
        video_items: Union[list[SeasonDTO], list[EpisodeDTO]],
        item_label: str | None,
    ) -> Union[SeasonDTO | EpisodeDTO]:
        """Return season or episode by its label."""
        if item_label:
            result = next(item for item in video_items if item.label == item_label)
        else:
            result = video_items[0]

        return result

    @classmethod
    def get_translations(
        cls,
        episode: EpisodeDTO,
        qualities: list[str],
        quality_label: str,
    ) -> tuple[dict[str, Any], str]:
        """Return translations by selected quality, season, episode."""
        for quality in [quality_label] + [q for q in qualities if q != quality_label]:
            result = {
                track.label: track.translation
                for track in episode.video_tracks
                if track.quality == quality
            }
            if result:
                return result, quality

        return {}, quality_label

    @classmethod
    def get_selected_track(
        cls,
        selected_episode: EpisodeDTO,
        quality_label: str,
        translation_label: str,
    ) -> VideoTrackDTO:
        """Return video track from selected episode."""
        if translation_label:
            return next(
                track
                for track in selected_episode.video_tracks
                if track.quality == quality_label and track.label == translation_label
            )

        return VideoTrackDTO()


CacheableDTO = Union[VideoDTO, PhotoDTO, AudioDTO, PhotoListDTO, VideoTheatreDTO]


class CacheDTO(BaseModel):
    """
    Data Transfer Object for creating a video cache entry.

    This is the data contract for the VideoCacheDAO.create method.
    """

    source: SourceEnum
    source_id: str
    file_id: str
    file_unique_id: str
    quality: str
    meta_data: VideoDTO | PhotoDTO | AudioDTO | PhotoListDTO | VideoTheatreDTO

    @classmethod
    def from_telegram_object(
        cls,
        source: SourceEnum,
        telegram_video: Union["TgVideo", "TgAudio"],
        content_dto: VideoDTO | PhotoDTO | AudioDTO | PhotoListDTO,
        quality: str | None,
    ) -> Optional["CacheDTO"]:
        """
        Create a CacheDTO instance from a telegram object and content DTO.

        :param source: The source of the content.
        :param telegram_video: The Video object from aiogram after sending.
        :param content_dto: The original DTO of the content.
        :param quality: The quality of the content.
        :return: A CacheDTO instance or None if not possible.
        """
        source_id = getattr(content_dto, "source_id", None)
        if not source_id:
            logging.warning(
                "Cannot create cache: source_id not found in content DTO.",
            )
            return None

        return cls(
            source=source,
            source_id=source_id,
            quality=quality or "best",
            meta_data=content_dto,
            file_id=telegram_video.file_id,
            file_unique_id=telegram_video.file_unique_id,
        )

    @classmethod
    def from_dto_object(
        cls,
        source: SourceEnum,
        content_dto: VideoTheatreDTO,
    ) -> Optional["CacheDTO"]:
        """
        Create a CacheDTO instance from a content DTO object.

        :param source: The source of the content.
        :param content_dto: The original DTO of the content.
        :return: A CacheDTO instance or None if not possible.
        """
        source_id = getattr(content_dto, "source_id", None)
        if not source_id:
            logging.warning(
                "Cannot create cache: source_id not found in content DTO.",
            )
            return None

        return cls(
            source=source,
            source_id=source_id,
            quality="best",
            meta_data=content_dto,
            file_id=str(uuid.uuid4()),
            file_unique_id=str(uuid.uuid4()),
        )


class TikWMAuthor(BaseModel):
    """Data Transfer Object for TikWM."""

    unique_id: str | None = None
    nickname: str | None = None


class TikWMData(BaseModel):
    """Pydantic model for the 'data' part of the TikWM API response."""

    id: str
    title: str | None = None
    duration: int = 0
    play: str | None = None
    music: str | None = None
    images: list[str] | None = None
    cover: str | None = None
    author: TikWMAuthor | None = None

    @property
    def author_name(self) -> str | None:
        """
        Get author's name or None.

        :return: Author name or None.
        """
        if not self.author:
            return None
        return self.author.nickname or self.author.unique_id


class TikWMResponse(BaseModel):
    """Pydantic model for the full TikWM API response."""

    code: int
    msg: str
    data: TikWMData | None = None


class SeekinAiResponse(BaseModel):
    """Pydantic model for the full SeekinAi API response."""

    code: str
    msg: str | None = None
    data: dict[str, Any] | None = None


class SeekinAiFromJson(BaseModel):
    """Pydantic model for the field data from SeekinAiResponse."""

    title: str | None = None
    image_url: str | None = Field(alias="imageUrl", default=None)
    medias: list[SeekinAiMedias] = Field(default_factory=list)


class SeekinAiMedias(BaseModel):
    """Pydantic model for the medias data from SeekinAiResponse."""

    format: str | None = None
    url: str
    file_size: int | None = Field(alias="fileSize", default=None)

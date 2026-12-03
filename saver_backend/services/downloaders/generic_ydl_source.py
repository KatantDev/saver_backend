import re
from typing import Any, ClassVar

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.ydl_source import YtDlpController

# The smaller side of the picture is capped: a stream recording may be 4K
GENERIC_MAX_RESOLUTION = 1080
SNAPCHAT_SPOTLIGHT = "snapchat_spotlight"
# The page title of a Spotlight video: «26.7K likes, ... | <text> (@user»
SNAPCHAT_AUTHOR_RE = re.compile(r"\(@([A-Za-z0-9._-]+)")


class GenericYdlController(YtDlpController):
    """
    Sites yt-dlp reads without anything special on our side.

    Twitch clips and recordings and medal.tv clips were answered «not
    supported» although the same download as for other sites works for them.
    A site is added here through the detector's list, not by default: yt-dlp
    knows a thousand sites and most of them were never checked with the bot.
    """

    SOURCE: ClassVar[SourceEnum] = SourceEnum.GENERIC_YDL
    COOKIES: ClassVar[bool] = False
    RETRIES_ON_ERROR: ClassVar[int] = 1
    DIRECT_FALLBACK: ClassVar[bool] = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with a format that plays in Telegram."""
        super().__init__(*args, **kwargs)

        params = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "format_sort": [f"res:{GENERIC_MAX_RESOLUTION}"],
            "merge_output_format": "mp4",
        }
        self._yt_dlp.params.update(params)
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=params["format"],
        )

    @property
    def _is_snapchat(self) -> bool:
        return self._resolution.metadata.get("type") == SNAPCHAT_SPOTLIGHT

    def _prepare_info(self, info_dict: dict[str, Any]) -> dict[str, Any]:
        """
        Name a Snapchat file .mp4 and give it a readable title.

        The file and cover addresses end with a code, not an extension, and
        yt-dlp took the code for the extension (.IRZXSOY) and refused to save
        the cover; the page title is the count of likes and shares.
        """
        if not self._is_snapchat:
            return info_dict
        for fmt in info_dict.get("formats") or []:
            fmt["ext"] = "mp4"
            fmt["video_ext"] = "mp4"
        info_dict["ext"] = "mp4"
        info_dict["video_ext"] = "mp4"
        for thumbnail in info_dict.get("thumbnails") or []:
            thumbnail["ext"] = "jpg"
        author = SNAPCHAT_AUTHOR_RE.search(str(info_dict.get("title") or ""))
        title = f"Spotlight by @{author.group(1)}" if author else "Snapchat Spotlight"
        # The caption reads fulltitle first: on dev it was still the likes count
        info_dict["title"] = info_dict["fulltitle"] = title
        return info_dict

import json
import logging
import re
from typing import Any, ClassVar

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.ydl_source import YtDlpController

# The smaller side of the picture is capped: a stream recording may be 4K
GENERIC_MAX_RESOLUTION = 1080
SNAPCHAT_SPOTLIGHT = "snapchat_spotlight"
SNAPCHAT_STORY = "snapchat_story"
SNAPCHAT_TYPES = (SNAPCHAT_SPOTLIGHT, SNAPCHAT_STORY)
# Prod 16-21.12: snapchat.com answers 403 to yt-dlp, even when yt-dlp
# impersonates a browser, and gives the page to curl_cffi as Chrome. The
# page is read here and yt-dlp gets the file address, which opens for anyone.
SNAPCHAT_PAGE_TIMEOUT = 20
LD_JSON_RE = re.compile(
    r'<script type="application/ld\+json">(.*?)</script>', re.DOTALL
)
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

    # The name of the video on the Spotlight page, for the caption
    _snapchat_name: str = ""

    @property
    def _is_snapchat(self) -> bool:
        return self._resolution.metadata.get("type") in SNAPCHAT_TYPES

    async def get_video_info(self, url: str) -> dict[str, Any] | None:
        """Read a Snapchat page ourselves and give yt-dlp the file address."""
        if not self._is_snapchat or url != self._resolution.url:
            return await super().get_video_info(url)
        file_url = await self._snapchat_file_url()
        if not file_url:
            await self.delete_processing_message()
            await self._telegram_bot_controller.send_content_not_found_error(
                telegram_id=self._telegram_id,
            )
            return None
        return await super().get_video_info(file_url)

    async def _snapchat_page(self) -> str | None:
        for proxy in dict.fromkeys([None, self._proxy]):
            try:
                async with AsyncSession(
                    impersonate="chrome",
                    timeout=SNAPCHAT_PAGE_TIMEOUT,
                    proxy=proxy,
                ) as session:
                    response = await session.get(self._resolution.url)
            except RequestException as e:
                logging.warning("Snapchat page was not read: %s", type(e).__name__)
                continue
            if response.status_code == 200:
                return response.text
            logging.warning("Snapchat page answered %s", response.status_code)
        return None

    async def _snapchat_file_url(self) -> str | None:
        page = await self._snapchat_page()
        if page is None:
            return None
        code = str(self._resolution.metadata["code"])
        if self._resolution.metadata["type"] == SNAPCHAT_STORY:
            return story_file_url(page, code)
        video = spotlight_video(page, code)
        if not video:
            return None
        self._snapchat_name = str(video.get("name") or "").strip()
        return str(video["contentUrl"])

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
        # The file address has its own code; the snap's keeps the cache apart,
        # and the caption's link leads to the snap, not to the file
        info_dict["id"] = self._resolution.metadata["code"]
        info_dict["original_url"] = self._resolution.url
        if self._resolution.metadata["type"] == SNAPCHAT_STORY:
            title = f"Story by @{self._resolution.metadata['user']}"
        elif self._snapchat_name:
            title = self._snapchat_name
        else:
            author = SNAPCHAT_AUTHOR_RE.search(str(info_dict.get("title") or ""))
            title = (
                f"Spotlight by @{author.group(1)}" if author else "Snapchat Spotlight"
            )
        # The caption reads fulltitle first: on dev it was still the likes count
        info_dict["title"] = info_dict["fulltitle"] = title
        return info_dict


def spotlight_video(page: str, code: str) -> dict[str, Any] | None:
    """
    The description of the video on a Spotlight page.

    :param page: HTML of the page.
    :param code: The Spotlight id.
    :return: Its schema.org VideoObject (contentUrl is the file, name the
        video's name), None when the page has no video.
    """
    videos: list[dict[str, Any]] = []
    for found in LD_JSON_RE.finditer(page):
        try:
            data = json.loads(found.group(1))
        except ValueError:
            continue
        if (
            isinstance(data, dict)
            and data.get("@type") == "VideoObject"
            and data.get("contentUrl")
        ):
            videos.append(data)
    for video in videos:
        if code in json.dumps(video.get("mainEntityOfPage") or video.get("url")):
            return video
    # The page of one Spotlight describes that video first
    return videos[0] if videos else None


def story_file_url(page: str, code: str) -> str | None:
    """
    The video file of one snap of a public story.

    The page lists the story's snaps in its React data as kind, id and src,
    with every quote escaped by a backslash.

    :param page: HTML of the page.
    :param code: The snap id.
    :return: The file address, None when the snap is not a video or is gone.
    """
    found = re.search(
        r'\\"kind\\":\\"video\\",\\"id\\":\\"'
        + re.escape(code)
        + r'\\",\\"src\\":\\"(https://[^"\\]+(?:\\u0026[^"\\]+)*)',
        page,
    )
    if not found:
        return None
    return found.group(1).replace("\\u0026", "&")

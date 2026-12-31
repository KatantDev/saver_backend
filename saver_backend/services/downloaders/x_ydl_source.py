import asyncio
import logging
import re
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from httpx import AsyncClient, HTTPError
from yt_dlp.utils import DownloadError

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.downloaders.schema import PhotoDTO, VideoDTO
from saver_backend.services.downloaders.ydl_source import YtDlpController

# X serves up to 4K (160 MB for 86 s), far more than a phone needs. The cap is
# on the smaller side of the frame, so vertical videos also stay at 1080x1920.
X_MAX_RESOLUTION = 1080

# Prod 21-23.11: 143 of 347 X requests ended with the fixupx link instead of a
# video, because yt-dlp answered «No video could be found in this tweet» (X hides
# sensitive and some other tweets from guests). FxTwitter returns a direct mp4
# link for the same tweets.
FXTWITTER_API = "https://api.fxtwitter.com/i/status/{tweet_id}"
FXTWITTER_USER_AGENT = "Mozilla/5.0 (compatible; saver-bot)"
# Prod 11-15.12: FxTwitter answered 404 for tweets it gives a minute later
# (99 times in a day), and the user got the fixupx link. vxTwitter answered
# every one of them; its answer is turned into FxTwitter's form.
VXTWITTER_API = "https://api.vxtwitter.com/Twitter/status/{tweet_id}"
TWEET_ID_RE = re.compile(r"/status/(\d+)")
VIDEO_INDEX_RE = re.compile(r"/video/(\d+)")
PHOTO_INDEX_RE = re.compile(r"/photo/(\d+)")
# X's own answers about a tweet nobody can open: the author is suspended or the
# account is closed. The fixupx link showed nothing for them either: on prod
# 23-31.12 FxTwitter and vxTwitter refused 15 of 16 such requests too.
GONE_TWEET_RE = re.compile(
    r": (?:Suspended|Bounced)\b|not authorized to view this protected tweet",
)
MAX_TITLE_LENGTH = 200
# Prod 08-10.12: 44 «fixupx» links for 19 people; almost all were tweets with
# photos only (1 to 20). The photos are sent instead, at the «large» size
# (up to 2048 px), which Telegram takes by link.
PHOTO_SIZE = "large"


def tweet_id_of(url: str) -> str | None:
    """Tweet id from an X link."""
    match = TWEET_ID_RE.search(url)
    return match.group(1) if match else None


def video_index_of(url: str) -> int:
    """Zero-based index of the video an X link points at (…/video/2 is 1)."""
    match = VIDEO_INDEX_RE.search(url)
    return max(int(match.group(1)) - 1, 0) if match else 0


def photo_index_of(url: str) -> int | None:
    """Zero-based index of the photo an X link points at, None for the whole tweet."""
    match = PHOTO_INDEX_RE.search(url)
    return max(int(match.group(1)) - 1, 0) if match else None


def is_gone_tweet(error: BaseException) -> bool:
    """Whether X said the tweet is closed or gone, not only hidden from guests."""
    return bool(GONE_TWEET_RE.search(str(error)))


def _sized(url: str) -> str:
    """Photo link at PHOTO_SIZE instead of the original."""
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query))
    query["name"] = PHOTO_SIZE
    return urlunparse(parsed._replace(query=urlencode(query)))


def fxtwitter_photos(payload: dict[str, Any], url: str) -> tuple[list[str], str]:
    """
    Photos of a tweet from FxTwitter's answer.

    :param payload: JSON returned by the FxTwitter API.
    :param url: The X link the user sent; …/photo/2 asks for the second photo only.
    :return: Photo links and the tweet text; no links when the tweet has no photos.
    """
    tweet = payload.get("tweet") or {}
    photos = (tweet.get("media") or {}).get("photos") or []
    links = [_sized(photo["url"]) for photo in photos if photo.get("url")]
    index = photo_index_of(url)
    if index is not None and index < len(links):
        links = [links[index]]
    return links, (tweet.get("text") or "").strip()


def payload_from_vxtwitter(data: dict[str, Any]) -> dict[str, Any] | None:
    """
    Turn vxTwitter's answer about a tweet into FxTwitter's form.

    :param data: JSON returned by the vxTwitter API.
    :return: FxTwitter-like payload, None when the answer is not a tweet.
    """
    if not data.get("tweetID"):
        return None
    videos, photos = [], []
    for media in data.get("media_extended") or []:
        url = media.get("url")
        if not url:
            continue
        size = media.get("size") or {}
        if media.get("type") in ("video", "gif"):
            millis = media.get("duration_millis")
            videos.append(
                {
                    "url": url,
                    "width": size.get("width"),
                    "height": size.get("height"),
                    "duration": millis / 1000 if millis else None,
                    "thumbnail_url": media.get("thumbnail_url"),
                },
            )
        elif media.get("type") == "image":
            photos.append({"url": url})
    return {
        "code": 200,
        "tweet": {
            "text": data.get("text") or "",
            "author": {
                "name": data.get("user_name"),
                "screen_name": data.get("user_screen_name"),
            },
            "media": {"videos": videos, "photos": photos},
        },
    }


def fxtwitter_info(payload: dict[str, Any], url: str) -> dict[str, Any] | None:
    """
    Build yt-dlp style info of a tweet's video from FxTwitter's answer.

    :param payload: JSON returned by the FxTwitter API.
    :param url: The X link the user sent.
    :return: Info for yt-dlp, None when the tweet has no video.
    """
    tweet = payload.get("tweet") or {}
    videos = (tweet.get("media") or {}).get("videos") or []
    tweet_id = tweet_id_of(url)
    if not videos or not tweet_id:
        return None
    index = video_index_of(url)
    video = videos[index] if index < len(videos) else videos[0]
    file_url = video.get("url")
    if not file_url:
        return None
    author = tweet.get("author") or {}
    title = (tweet.get("text") or "").strip() or author.get("name") or tweet_id
    width, height = video.get("width"), video.get("height")
    return {
        "id": tweet_id if index == 0 else f"{tweet_id}_{index + 1}",
        "title": title[:MAX_TITLE_LENGTH],
        "url": file_url,
        "ext": "mp4",
        "vcodec": "h264",
        "acodec": "aac",
        "width": width,
        "height": height,
        "resolution": f"{width}x{height}" if width and height else None,
        "duration": video.get("duration"),
        "thumbnail": video.get("thumbnail_url"),
        "webpage_url": url,
        "uploader": author.get("name"),
        "uploader_id": author.get("screen_name"),
        "extractor": "twitter",
        "extractor_key": "Twitter",
    }


class XYdlController(YtDlpController):
    """Controller for downloading videos from X/Twitter with a text fallback."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.X_YDL
    COOKIES: ClassVar[bool] = False
    MAX_RESOLUTION: ClassVar[int | None] = X_MAX_RESOLUTION

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the controller with specific yt-dlp parameters for X."""
        super().__init__(*args, **kwargs)

        x_params = {
            "format": "bestvideo+bestaudio/best",
            # Best formats up to 1080p come first; a bigger one only if nothing else
            "format_sort": [f"res:{X_MAX_RESOLUTION}"],
            "downloader": "aria2c",
            "downloader_args": ["-x", "16", "-s", "16", "-k", "1M"],
        }
        self._yt_dlp.params.update(x_params)
        self._yt_dlp.format_selector = self._yt_dlp.build_format_selector(
            format_spec=x_params["format"],
        )

    def _prepare_info(self, info_dict: dict[str, Any]) -> dict[str, Any]:
        """
        Take one video of a tweet that has several.

        Prod 09-10.12: for a tweet with two videos yt-dlp returns a playlist and
        the download failed with AssertionError (16 times). The link's
        …/video/N picks the video, otherwise the first one is sent.
        """
        if info_dict.get("_type") != "playlist":
            return info_dict
        entries = [entry for entry in info_dict.get("entries") or [] if entry]
        if not entries:
            return info_dict
        index = video_index_of(self._resolution.url)
        return entries[index] if index < len(entries) else entries[0]

    async def get_video_info(self, url: str) -> dict[str, Any] | None:
        """
        Attempt to get video info from X.

        When yt-dlp finds no video, FxTwitter is asked: its video is
        downloaded, a tweet with photos gets its photos. A tweet X calls closed
        or gone is answered so, anything else gets the fixupx link. None stops
        the download process.
        """
        try:
            return await super().get_video_info(url)
        except DownloadError as e:
            logging.warning(
                "Could not download video from X URL %s: %s. Asking FxTwitter.",
                self._resolution.url,
                e.msg,
            )
            payload = await self._fxtwitter_payload()
            if payload is not None:
                info = await self._info_from_fxtwitter(payload)
                if info is not None:
                    return info
                links, text = fxtwitter_photos(payload, self._resolution.url)
                if links and not self._inline_query_id:
                    await self._send_photos(links, text)
                    return None
            if payload is None and is_gone_tweet(e):
                await self._answer_gone()
            else:
                await self._send_fallback_link()
            return None

    async def _fxtwitter_payload(self) -> dict[str, Any] | None:
        """FxTwitter's answer about the tweet, else vxTwitter's; None when neither."""
        tweet_id = tweet_id_of(self._resolution.url)
        if not tweet_id:
            return None
        async with AsyncClient(
            proxy=self._proxy or None,
            timeout=20,
            headers={"User-Agent": FXTWITTER_USER_AGENT},
            follow_redirects=True,
        ) as client:
            try:
                response = await client.get(FXTWITTER_API.format(tweet_id=tweet_id))
                response.raise_for_status()
                payload: dict[str, Any] = response.json()
                return payload
            except (HTTPError, ValueError) as e:
                logging.warning("FxTwitter did not answer for %s: %s", tweet_id, e)
            try:
                response = await client.get(VXTWITTER_API.format(tweet_id=tweet_id))
                response.raise_for_status()
                vx_payload = payload_from_vxtwitter(response.json())
            except (HTTPError, ValueError) as e:
                logging.warning("vxTwitter did not answer for %s: %s", tweet_id, e)
                return None
        if vx_payload is not None:
            logging.info("X tweet %s is read from vxTwitter", tweet_id)
        return vx_payload

    async def _info_from_fxtwitter(
        self, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """
        Read the tweet's video from FxTwitter when yt-dlp could not.

        :return: Info ready for the download, None when FxTwitter has no video.
        """
        raw_info = fxtwitter_info(payload, self._resolution.url)
        if raw_info is None:
            return None
        tweet_id = raw_info["id"]
        try:
            info: dict[str, Any] = await asyncio.to_thread(
                self._yt_dlp.process_ie_result,
                raw_info,
                download=False,
            )
        except DownloadError as e:
            logging.warning("FxTwitter video of %s was not accepted: %s", tweet_id, e)
            return None
        logging.info("X video %s is taken from FxTwitter", tweet_id)
        self._video = VideoDTO.from_yt_dlp(
            info=info,
            file_path=self._download_directory
            / f"{info['id']}.{self._download_token}.{info['ext']}",
            extract_direct_links=self.DIRECT_URL_DOWNLOAD,
            quality=self._selected_format_id or "best",
        )
        return info

    async def _send_photos(self, links: list[str], text: str) -> None:
        """Send the photos of a tweet without video: one photo or albums of 10."""
        tweet_id = tweet_id_of(self._resolution.url) or ""
        photos = [
            PhotoDTO(
                url=self._resolution.url,
                source_id=tweet_id,
                description=text or None,
                media_url=link,
            )
            for link in links
        ]
        logging.info("X tweet %s has no video, %s photo(s) sent", tweet_id, len(photos))
        if len(photos) == 1:
            await self._telegram_bot_controller.send_finish_downloading_photo(
                photos[0],
                telegram_id=self._telegram_id,
                message_id=self._message_id,
            )
        else:
            await self._telegram_bot_controller.send_finish_downloading_group(
                files=photos,
                telegram_id=self._telegram_id,
                message_id=self._message_id,
                description=text,
            )
        self._message_id = None
        await self._create_history_entry()

    async def _answer_gone(self) -> None:
        """Tell the user the tweet is private or deleted."""
        logging.info("X tweet is closed or gone: %s", self._resolution.url)
        await self.delete_processing_message()
        await self._telegram_bot_controller.send_content_not_found_error(
            telegram_id=self._telegram_id,
        )

    async def _send_fallback_link(self) -> None:
        """Replace the domain with 'fixupx.com' and send it to the user."""
        parsed_url = urlparse(self._resolution.url)
        # Replace netloc (domain) and keep everything else
        fixed_url = urlunparse(
            (
                parsed_url.scheme,
                "fixupx.com",
                parsed_url.path,
                parsed_url.params,
                parsed_url.query,
                parsed_url.fragment,
            ),
        )
        await self._telegram_bot_controller.send_x_fallback_message(
            telegram_id=self._telegram_id,
            fixed_url=fixed_url,
        )

        # Clean up processing message and create history entry
        await self.delete_processing_message()
        await self._create_history_entry()

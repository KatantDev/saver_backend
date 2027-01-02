import base64
import binascii
import ipaddress
import re
from abc import ABC, abstractmethod
from typing import Callable, ClassVar, Iterable, Optional, Type, TypeVar
from urllib.parse import parse_qs, urlparse, urlunparse

from saver_backend.entities.enums import (
    InstagramContentTypeEnum,
    SourceEnum,
    YandexMusicContentTypeEnum,
)
from saver_backend.entities.resolution import Resolution
from saver_backend.services.downloaders.adult_ydl_source import AdultYdlController
from saver_backend.services.downloaders.base_source import BaseSourceController
from saver_backend.services.downloaders.dzen_ydl import (
    DzenYdlController,
)
from saver_backend.services.downloaders.facebook_ydl_source import (
    FacebookYdlController,
)
from saver_backend.services.downloaders.generic_ydl_source import (
    GenericYdlController,
)
from saver_backend.services.downloaders.instagram_indown_source import (
    InstagramInDownController,
)
from saver_backend.services.downloaders.instagram_instaloader_source import (
    InstagramInstaloaderController,
)
from saver_backend.services.downloaders.instagram_ydl_source import (
    InstagramYdlController,
)
from saver_backend.services.downloaders.kinovod_ydl_source import (
    KinovodYdlController,
)
from saver_backend.services.downloaders.m3u8_ydl_source import M3U8YdlController
from saver_backend.services.downloaders.ok_ydl_source import (
    OkYdlController,
)
from saver_backend.services.downloaders.pinterest_ydl_source import (
    PinterestYdlController,
)
from saver_backend.services.downloaders.reddit_ydl_source import RedditYdlController
from saver_backend.services.downloaders.rutube_ydl_source import (
    RutubeYdlController,
)
from saver_backend.services.downloaders.seekinai_source import (
    DouyinController,
    KuaishouController,
    KwaiController,
)
from saver_backend.services.downloaders.soundcloud_ydl_source import (
    SoundCloudYdlController,
)
from saver_backend.services.downloaders.tiktok_api_source import TikTokAPIController
from saver_backend.services.downloaders.vk_api_source import (
    VKAPIController,
)
from saver_backend.services.downloaders.vk_clips_ydl_source import (
    VKClipsYdlController,
)
from saver_backend.services.downloaders.vk_video_ydl_source import (
    VKVideoYdlController,
)
from saver_backend.services.downloaders.x_ydl_source import (
    XYdlController,
)
from saver_backend.services.downloaders.yandex_ymdantic import (
    YmdanticController,
)
from saver_backend.services.downloaders.youtube_playlist_source import (
    YouTubePlaylistController,
    playlist_url,
)
from saver_backend.services.downloaders.youtube_post_source import (
    YouTubePostController,
)
from saver_backend.services.downloaders.youtube_shorts_ydl_source import (
    YouTubeShortsYdlController,
)
from saver_backend.services.downloaders.youtube_video_ydl_source import (
    YouTubeVideoYdlController,
)
from saver_backend.services.glued_links import first_link


class Detector(ABC):
    """Detector for source of the message."""

    SOURCE: ClassVar[SourceEnum]
    CONTROLLER: ClassVar[Type[BaseSourceController]]
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {}

    @abstractmethod
    def match(self, url: str) -> Optional[Resolution]:
        """
        Check if the url is a valid url for the detector.

        :param url: URL to check.
        :return: Resolution if the url is a valid url for the detector, None otherwise.
        """
        raise NotImplementedError

    @staticmethod
    def _idna_encode(host: str) -> str:
        try:
            return host.encode("idna").decode("ascii")
        except UnicodeEncodeError, TypeError, ValueError:
            return host

    def _host_in(self, url: str, *candidates: str) -> bool:
        """
        Check if URL host matches any of the candidate hosts.

        :param url: URL to check.
        :param candidates: Host candidates to match against.
        :return: True if host matches any candidate, False otherwise.
        """
        if not url or not candidates:
            return False

        try:
            # support links without scheme
            if "://" not in url:
                url = "https://" + url

            parsed = urlparse(url)
            if not parsed.netloc:
                return False

            host = self._idna_encode(parsed.netloc.lower().split(":")[0])
            return any(host == c or host.endswith("." + c) for c in candidates)
        except Exception:
            return False

    def _match_regex(self, url: str) -> Optional[Resolution]:
        cleaned_url = self._clean_url(url)
        for key, regex in self.REGEX.items():
            match = regex.match(urlparse(cleaned_url).path)
            if match:
                metadata = match.groupdict()
                metadata["type"] = key
                return Resolution(
                    source=self.SOURCE,
                    url=cleaned_url,
                    metadata=metadata,
                )
        return None

    @staticmethod
    def _clean_url(url: str) -> str:
        """
        Clean URL by removing query parameters and fragments.

        :param url: The URL to clean.
        :return: The cleaned URL.
        """
        if "://" not in url:
            url = "https://" + url

        p = urlparse(url)

        return urlunparse((p.scheme or "https", p.netloc, p.path, "", "", ""))


_ACCESS_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def _with_access_key(
    resolution: Optional[Resolution],
    query: str,
    name: str,
) -> Optional[Resolution]:
    """
    Put the access key of an «access by link» video back into the link.

    The query is dropped when a link is cleaned, and without the key such a
    video looks closed («Access restricted» on VK, 403 on Rutube).

    :param resolution: What the detector found, None when nothing.
    :param query: Query of the link the user sent.
    :param name: Name of the parameter that carries the key.
    :return: The resolution, with the key in its link when there was one.
    """
    if resolution is None:
        return None
    key = (parse_qs(query).get(name) or [""])[0]
    if _ACCESS_KEY_RE.match(key):
        resolution.url = f"{resolution.url}?{name}={key}"
    return resolution


_REGISTRY: list[Detector] = []

T = TypeVar("T", bound=Type[Detector])


def register_detector() -> Callable[[T], T]:
    """Decorator for registering detector in global registry."""

    def _wrapper(cls: T) -> T:
        inst = cls()  # detectors are static, without state
        _REGISTRY.append(inst)
        return cls

    return _wrapper


# The invitation to TikTok Lite, a page of the app and not a post. It was taken
# for a short link and answered «private or deleted» (prod 23.11-31.12: 42 times
# from 26 people).
TIKTOK_LITE_RE = re.compile(
    r"^https?://(?:www\.)?tiktok\.com/tiktoklite/?(?:[?#]|$)",
    re.IGNORECASE,
)


@register_detector()
class TikTokDetector(Detector):
    """Detector for TikTok."""

    SOURCE = SourceEnum.TIKTOK
    CONTROLLER = TikTokAPIController
    HOSTS = (
        "tiktok.com",
        "m.tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
        "www.tiktok.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "video": re.compile(r".*/video/(?P<code>\d+)"),
        "photo": re.compile(r".*/photo/(?P<code>\d+)"),
        "mobile": re.compile(r"^/v/(?P<code>\d+)\.html$"),
        # since 11.2026 the share codes carry a hyphen: /ZS9PAqC7VJdt9-Ljo6m/
        "short": re.compile(r"^/(?:t/)?(?P<code>[A-Za-z0-9_-]+)/?$"),
    }

    # A letter typed after a short link: vt.tiktok.com/<code>/l (3 on 15-22.12)
    _SHORT_TAIL_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^/(?:t/)?(?P<code>[A-Za-z0-9_-]+)/[^/]{1,3}$",
    )
    _SHORT_HOSTS = ("vm.tiktok.com", "vt.tiktok.com")

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS) or TIKTOK_LITE_RE.match(url):
            return None
        resolution = self._match_regex(url)
        if resolution is None and self._host_in(url, *self._SHORT_HOSTS):
            parsed = urlparse(self._clean_url(url))
            tail = self._SHORT_TAIL_RE.match(parsed.path)
            if tail:
                return self._match_regex(f"https://{parsed.netloc}/{tail['code']}/")
        return resolution


@register_detector()
class InstagramInDownDetector(Detector):
    """Detector for Instagram."""

    SOURCE = SourceEnum.INSTAGRAM_INDOWN
    CONTROLLER = InstagramInDownController
    HOSTS = (
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        InstagramContentTypeEnum.REELS: re.compile(
            r"^/(?:[^/]+/)?reels?/(?P<code>[A-Za-z0-9_-]+)/?$",
        ),
        InstagramContentTypeEnum.POST: re.compile(
            r"^/(?:[^/]+/)?p/(?P<code>[A-Za-z0-9_-]+)/?$",
        ),
        # before «stories»: «highlights» is not a user name
        InstagramContentTypeEnum.HIGHLIGHTS: re.compile(
            r"^/stories/highlights/(?P<code>\d+)/?$",
        ),
        InstagramContentTypeEnum.STORIES: re.compile(
            r"^/stories/(?P<user>[A-Za-z0-9._]+)/(?P<code>\d+)/?$",
        ),
    }
    # old IGTV links: the same video opens as /reel/<code>/
    _TV_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^/(?:[^/]+/)?tv/([A-Za-z0-9_-]+)/?$",
    )
    # The share button of a highlight: /s/<base64 of «highlight:<id>»>
    # with ?story_media_id=<media id>_<user id> for the story being watched
    _SHARED_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/s/([A-Za-z0-9_=-]+)/?$")
    _HIGHLIGHT_RE: ClassVar[re.Pattern[str]] = re.compile(r"^highlight:(\d+)$")

    # instagram.com/video/<code>/ of the share button opens the reel
    _VIDEO_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/video/([A-Za-z0-9_-]+)/?$")
    # A query glued to the path without «?»: /reel/<code>/bqrl=<...>
    _PATH_QUERY_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^(?P<path>/(?:[^/]+/)?(?:reels?|p|tv|video)/[A-Za-z0-9_-]+)/[^/]*=[^/]*$",
    )

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS):
            return None
        parsed = urlparse(self._clean_url(url))
        glued = self._PATH_QUERY_RE.match(parsed.path)
        if glued:
            parsed = parsed._replace(path=glued["path"] + "/")
            url = parsed.geturl()
        tv = self._TV_RE.match(parsed.path) or self._VIDEO_RE.match(parsed.path)
        if tv:
            url = f"https://www.instagram.com/reel/{tv.group(1)}/"
        shared = self._SHARED_RE.match(parsed.path)
        if shared:
            return self._match_shared_highlight(url, shared.group(1))
        resolution = self._match_regex(url)
        if resolution and resolution.metadata.get("type") == (
            InstagramContentTypeEnum.HIGHLIGHTS
        ):
            resolution.metadata["story"] = self._story_in_query(url)
        return resolution

    @staticmethod
    def _story_in_query(url: str) -> str:
        query = urlparse(url if "://" in url else "https://" + url).query
        story = (parse_qs(query).get("story_media_id") or [""])[0].split("_")[0]
        return story if story.isdigit() else ""

    def _match_shared_highlight(self, url: str, code: str) -> Optional[Resolution]:
        try:
            decoded = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4)).decode()
        except binascii.Error, UnicodeDecodeError, ValueError:
            return None
        highlight = self._HIGHLIGHT_RE.match(decoded)
        if not highlight:
            return None
        story = self._story_in_query(url)
        link = f"https://www.instagram.com/s/{code}"
        if story:
            link += f"?story_media_id={story}"
        return Resolution(
            source=self.SOURCE,
            url=link,
            metadata={
                "type": InstagramContentTypeEnum.HIGHLIGHTS,
                "code": highlight.group(1),
                "story": story,
            },
        )


# @register_detector()
class InstagramYdlDetector(Detector):
    """Detector for Instagram."""

    SOURCE = SourceEnum.INSTAGRAM_YDL
    CONTROLLER = InstagramYdlController
    HOSTS = (
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        InstagramContentTypeEnum.REELS: re.compile(
            r"^/(?:[^/]+/)?reels?/(?P<code>[A-Za-z0-9_-]+)/?$",
        ),
    }

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class InstagramInstaloaderDetector(Detector):
    """Detector for Instagram."""

    SOURCE = SourceEnum.INSTAGRAM_INSTALOADER
    CONTROLLER = InstagramInstaloaderController
    HOSTS = (
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        InstagramContentTypeEnum.POST: re.compile(
            r"^/(?:[^/]+/)?p/(?P<code>[A-Za-z0-9_-]+)/?$",
        ),
        InstagramContentTypeEnum.STORIES: re.compile(
            r"^/stories/(?P<user>[A-Za-z0-9._]+)/(?P<code>\d+)/?$",
        ),
    }

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


# Phones turn «--» typed in a link into an em dash: youtube.com/shorts/-JtKG—S0Kg
# is the short -JtKG--S0Kg (prod 05.12). A YouTube id has no other dashes in it.
EM_DASH = "\u2014"


def _youtube_dashes(url: str) -> str:
    return url.replace(EM_DASH, "--")


@register_detector()
class YouTubeShortsDetector(Detector):
    """Detector for YouTube Shorts."""

    SOURCE = SourceEnum.YOUTUBE_SHORTS_YDL
    CONTROLLER = YouTubeShortsYdlController
    HOSTS = (
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "shorts": re.compile(r"^/shorts/(?P<code>[A-Za-z0-9_-]+)/?$"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """
        Check if the url is a valid YouTube Shorts url.

        :param url: URL to check.
        :return: Resolution if the url is valid, None otherwise.
        """
        if not self._host_in(url, *self.HOSTS):
            return None

        # Handle full /shorts/ links
        return self._match_regex(_youtube_dashes(url))


@register_detector()
class VKClipsDetector(Detector):
    """Detector for VK Clips."""

    SOURCE = SourceEnum.VK_CLIPS_YDL
    CONTROLLER = VKClipsYdlController
    HOSTS = (
        "vk.com",
        "m.vk.com",
        "www.vk.com",
        "vk.ru",
        "m.vk.ru",
        "vkvideo.ru",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "clips": re.compile(r"^/clip(?P<code>-?\d+_\d+)/?$"),
    }

    _CODE_RE: ClassVar[re.Pattern[str]] = re.compile(r"clip-?\d+_\d+")
    # /clips/club217731003/feed/clip-217731003_456239960,
    # vkvideo.ru/search/clip-219504596_456240085, vkvideo.ru/@ofnews/clip-1_2
    _FEED_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^/(?:clips|search|@[\w.-]+)/(?:.*/)?(clip-?\d+_\d+)/?$",
    )
    # A clip opened over a page: vk.ru/club?z=clip/owner-1/-1_2?tracker=...
    _OPENED_CLIP_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^clip/owner-?\d+/(-?\d+_\d+)",
    )

    def match(self, url: str) -> Optional[Resolution]:
        """
        Check if the url is a valid VK Clip url.

        :param url: URL to check.
        :return: Resolution if the url is valid, None otherwise.
        """
        if not self._host_in(url, *self.HOSTS):
            return None

        parsed = urlparse(url)

        feed = self._FEED_RE.match(parsed.path)
        if feed:
            url = f"{parsed.scheme}://{parsed.netloc}/{feed.group(1)}"
        elif parsed.query:
            match = self._CODE_RE.search(parsed.query)
            opened = self._OPENED_CLIP_RE.match(
                (parse_qs(parsed.query).get("z") or [""])[0],
            )
            if match:
                url = f"{parsed.scheme}://{parsed.netloc}/{match.group(0)}"
            elif opened:
                url = f"{parsed.scheme}://{parsed.netloc}/clip{opened.group(1)}"

        return _with_access_key(self._match_regex(url), parsed.query, "list")


@register_detector()
class PinterestDetector(Detector):
    """Detector for Pinterest videos."""

    SOURCE = SourceEnum.PINTEREST_YDL
    CONTROLLER = PinterestYdlController
    HOSTS = (
        "pinterest.com",
        "pin.it",
    )
    # The same site under country domains: pinterest.ru, pinterest.co.uk, ...
    _COUNTRY_HOST_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:^|\.)pinterest\.(?:[a-z]{2,3}|co\.[a-z]{2}|com\.[a-z]{2})$",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "pin": re.compile(r"/pin/(?P<code>\d+)"),
        "short": re.compile(r"^/(?P<code>[a-zA-Z0-9]+)$"),
    }
    # /pin/123/ and /pin/some-title--123/
    _PIN_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/pin/(?:[^/]*--)?(\d+)(?:/|$)")

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Pinterest pin url."""
        parsed = urlparse(url if "://" in url else "https://" + url)
        host = (parsed.hostname or "").lower()
        if not self._host_in(url, *self.HOSTS) and not self._COUNTRY_HOST_RE.search(
            host,
        ):
            return None
        pin = self._PIN_RE.match(parsed.path)
        if pin:
            # One shape for every country domain and for links with a title
            url = f"https://www.pinterest.com/pin/{pin.group(1)}/"
        elif not self._host_in(url, "pin.it"):
            return None
        return self._match_regex(url)


@register_detector()
class XDetector(Detector):
    """Detector for X / Twitter."""

    SOURCE = SourceEnum.X_YDL
    CONTROLLER = XYdlController
    HOSTS = (
        "x.com",
        "twitter.com",
    )
    # preview mirrors people share in chats; the tweet itself lives on x.com
    MIRROR_HOSTS = (
        "fixupx.com",
        "fxtwitter.com",
        "vxtwitter.com",
        "fixvx.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "status": re.compile(r"^/(?:[^/]+)/status/(?P<code>\d+)"),
    }

    def match(self, url: str) -> Resolution | None:
        """Check if the url is a valid X status url."""
        if self._host_in(url, *self.MIRROR_HOSTS):
            url = f"https://x.com{urlparse(self._clean_url(url)).path}"
        elif not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class YouTubePostDetector(Detector):
    """Detector for YouTube community posts: youtube.com/post/<id>."""

    SOURCE = SourceEnum.YOUTUBE_POST
    CONTROLLER = YouTubePostController
    HOSTS = (
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "post": re.compile(r"^/post/(?P<code>Ug[A-Za-z0-9_-]{20,})/?$"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a link to a community post."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class YouTubeVideoDetector(Detector):
    """Detector for standard YouTube videos."""

    SOURCE = SourceEnum.YOUTUBE_VIDEO_YDL
    CONTROLLER = YouTubeVideoYdlController
    HOSTS = (
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "youtube-nocookie.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "short": re.compile(r"^/(?P<code>[a-zA-Z0-9_-]{11})$"),
        "live": re.compile(r"^/live/(?P<code>[a-zA-Z0-9_-]{11})$"),
    }

    _CODE_RE: ClassVar[re.Pattern[str]] = re.compile(r"v=([A-Za-z0-9_-]{11})")
    _EMBED_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^/embed/([a-zA-Z0-9_-]{11})/?$",
    )
    # A mix («radio») built from one video: its id is the list id without «RD».
    # The share button of a mix gives /playlist?list=RD<video id>&playnext=1.
    _MIX_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:^|&)list=RD(?:MM)?([A-Za-z0-9_-]{11})(?:&|$)",
    )

    def match(self, url: str) -> Optional[Resolution]:
        """
        Check for a valid YouTube video URL using various regex patterns.

        :param url: URL to check.
        :return: Resolution if the url is valid, None otherwise.
        """
        if not self._host_in(url, *self.HOSTS):
            return None

        # Copied from a Google result: youtube.com/watch%3Fv%3D<id>&sa=U
        url = re.sub(r"/watch%3F", "/watch?", url, count=1, flags=re.IGNORECASE)
        url = re.sub(r"\?v%3D", "?v=", url, count=1, flags=re.IGNORECASE)
        url = _youtube_dashes(url)
        parsed = urlparse(url if "://" in url else "https://" + url)
        match = self._CODE_RE.search(parsed.query)
        if parsed.query and match:
            url = f"https://youtu.be/{match.group(1)}"
        embed = self._EMBED_RE.match(parsed.path)
        if embed:
            url = f"https://youtu.be/{embed.group(1)}"
        mix = self._MIX_RE.search(parsed.query)
        if mix and not match and parsed.path.rstrip("/") == "/playlist":
            url = f"https://youtu.be/{mix.group(1)}"

        return self._match_regex(url)


@register_detector()
class YouTubePlaylistDetector(Detector):
    """
    Detector for YouTube playlists, mixes and albums of YouTube Music.

    A link with a video in it (watch?v=..&list=..) stays a link to that video:
    the video detector goes first. A mix built from one video is that video too.
    """

    SOURCE = SourceEnum.YOUTUBE_PLAYLIST
    CONTROLLER = YouTubePlaylistController
    HOSTS = (
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {}

    _LIST_RE: ClassVar[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{10,64}$")
    _PATHS: ClassVar[tuple[str, ...]] = ("/playlist", "/watch")

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS):
            return None
        url = _youtube_dashes(url)
        parsed = urlparse(url if "://" in url else "https://" + url)
        if parsed.path.rstrip("/") not in self._PATHS:
            return None
        query = parse_qs(parsed.query)
        if query.get("v"):
            return None
        list_id = (query.get("list") or [""])[0]
        if not self._LIST_RE.match(list_id):
            return None
        return Resolution(
            source=self.SOURCE,
            url=playlist_url(list_id),
            metadata={"type": "playlist", "code": list_id},
        )


@register_detector()
class VKVideoDetector(Detector):
    """Detector for VK Video."""

    SOURCE = SourceEnum.VK_VIDEO_YDL
    CONTROLLER = VKVideoYdlController
    HOSTS = (
        "vkvideo.ru",
        "vk.com",
        "m.vk.com",
        "www.vk.com",
        "m.vk.ru",
        "vk.ru",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "video_path": re.compile(r"/video(?P<code>-?\d+_\d+)"),
    }

    _PLAYLIST_REGEX: ClassVar[re.Pattern[str]] = re.compile(
        r"/playlist/[^/?#]+/(video-?\d+_\d+)",
    )
    _CODE_RE: ClassVar[re.Pattern[str]] = re.compile(r"video-?\d+_\d+")
    # A finished broadcast keeps its «live» link and is an ordinary video
    _LIVE_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/live(-?\d+_\d+)/?$")
    _EMBED_OWNER_RE: ClassVar[re.Pattern[str]] = re.compile(r"^-?\d+$")

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS):
            return None

        parsed = urlparse(url)
        match = self._PLAYLIST_REGEX.search(parsed.path)
        if match:
            url = f"{parsed.scheme}://{parsed.netloc}/{match.group(1)}"

        match = self._CODE_RE.search(parsed.query)
        if match:
            url = f"{parsed.scheme}://{parsed.netloc}/{match.group(0)}"
        live = self._LIVE_RE.match(parsed.path)
        if live:
            url = f"{parsed.scheme}://{parsed.netloc}/video{live.group(1)}"
        if parsed.path == "/video_ext.php":
            # Link to the player from a site that embeds the video
            query = parse_qs(parsed.query)
            owner = (query.get("oid") or [""])[0]
            video = (query.get("id") or [""])[0]
            if self._EMBED_OWNER_RE.match(owner) and video.isdigit():
                url = f"{parsed.scheme}://{parsed.netloc}/video{owner}_{video}"
        return _with_access_key(self._match_regex(url), parsed.query, "list")


@register_detector()
class VKAPIDetector(Detector):
    """
    Unified detector for VK Wall posts, Photos and music tracks.

    Matches:
    - vk.com/wall-123_456 -> type='wall'
    - vk.com/photo-123_456 -> type='photo'
    - vk.ru/audio9450_456239069_812e61ea15e67f870b -> type='audio'
      (the last part is the access key of the track, it may be absent)
    """

    SOURCE = SourceEnum.VK_API_YDL
    CONTROLLER = VKAPIController
    HOSTS = (
        "vk.com",
        "m.vk.com",
        "www.vk.com",
        "vk.ru",
        "m.vk.ru",
        "w.vk.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "wall": re.compile(r"^/wall(?P<code>-?\d+_\d+)"),
        "photo": re.compile(r"^/photo(?P<code>-?\d+_\d+)"),
        "audio": re.compile(r"^/audio(?P<code>-?\d+_\d+(?:_[0-9a-f]+)?)/?$"),
    }

    # A photo or a post opened over a page: vk.com/feed?z=photo-1_2%2Falbum-1_0,
    # vk.ru/club?w=wall-1_2
    _OPENED_RE: ClassVar[re.Pattern[str]] = re.compile(r"(photo|wall)(-?\d+_\d+)")

    def match(self, url: str) -> Optional[Resolution]:
        if not self._host_in(url, *self.HOSTS):
            return None
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        for name in ("z", "w"):
            opened = self._OPENED_RE.match((query.get(name) or [""])[0])
            if opened:
                url = f"{parsed.scheme}://{parsed.netloc}/{opened.group(1)}{opened.group(2)}"
                break
        return self._match_regex(url)


@register_detector()
class RutubeDetector(Detector):
    """Detector for Rutube videos."""

    SOURCE = SourceEnum.RUTUBE_YDL
    CONTROLLER = RutubeYdlController
    HOSTS = (
        "rutube.ru",
        "www.rutube.ru",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        # First: otherwise «private» itself is taken for the video id
        "private": re.compile(r"^/video/private/(?P<code>[a-zA-Z0-9]+)/?"),
        "video": re.compile(r"^/video/(?P<code>[a-zA-Z0-9]+)/?"),
        "embed": re.compile(r"^/play/embed/(?P<code>[a-zA-Z0-9]+)/?"),
    }
    _SHORTS_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/shorts/([a-zA-Z0-9]+)/?$")

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Rutube video url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        query = urlparse(url if "://" in url else "https://" + url).query
        shorts = self._SHORTS_RE.match(urlparse(self._clean_url(url)).path)
        if shorts:
            url = f"https://rutube.ru/video/{shorts.group(1)}/"
        return _with_access_key(self._match_regex(url), query, "p")


@register_detector()
class AdultDetector(Detector):
    """
    Detector for various adult websites supported by yt-dlp.

    Bulat, 23.11.2026: all of them are downloaded whatever the category; only
    the site in BLOCKED_HOSTS is turned off. It is refused here, before the
    generic M3U8 detector, so its streams are not downloaded either.
    """

    BLOCKED_HOSTS = ("xnxxxxxarab.gay",)

    SOURCE = SourceEnum.ADULT_YDL
    CONTROLLER = AdultYdlController
    HOSTS = (
        "pornhub.com",
        "pornhub.org",
        "pornotube.com",
        "nuvid.com",
        "beeg.com",
        "empflix.com",
        "eporner.com",
        "eroprofile.com",
        "lovehomeporn.com",
        "manyvids.com",
        "motherless.com",
        "moviefap.com",
        "nubiles-porn.com",
        "nubiles.net",
        "redgifs.com",
        "redtube.com",
        "rule34video.com",
        "sunporno.com",
        "thisvid.com",
        "tnaflix.com",
        "txxx.com",
        "tubepornclassic.com",
        "xhamster.com",
        "xhamster.desi",
        "xhamster.one",
        "xnxx.com",
        "xvideos.com",
        "xxxymovies.com",
        "youjizz.com",
        "youporn.com",
        "zenporn.com",
    )
    # numbered mirrors: ru.xhamster46.desi, xhamster3.com
    _MIRROR_HOST_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^(?:[a-z0-9-]+\.)*xhamster\d+\.(?:com|desi)$",
    )

    def _is_mirror(self, url: str) -> bool:
        if "://" not in url:
            url = "https://" + url
        try:
            host = (urlparse(url).hostname or "").lower()
        except ValueError:
            return False
        return bool(self._MIRROR_HOST_RE.match(host))

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is from a supported adult website."""
        if self._host_in(url, *self.BLOCKED_HOSTS):
            return Resolution(source=SourceEnum.UNSUPPORTED, url=url)
        if not self._host_in(url, *self.HOSTS) and not self._is_mirror(url):
            return None
        return Resolution(source=self.SOURCE, url=url)


_INTERNAL_HOST_SUFFIXES = (".internal", ".local", ".localdomain")
_INTERNAL_HOST_NAMES = frozenset(
    {"localhost", "host.docker.internal", "metadata.google.internal"},
)


def _is_safe_public_host(host: str) -> bool:
    """Reject hosts that point at internal infra or metadata services.

    Used by the M3U8 detector to keep arbitrary user-supplied URLs from
    becoming an SSRF primitive against internal services on the docker
    bridge (Postgres, Redis, Chrome CDP, telegram-bot-api, bgutil) or
    against cloud-provider metadata endpoints. Other detectors carry
    their own host allow-list and don't need this check.

    :param host: parsed `urlparse(...).hostname` value (lowercased by
        urlparse for ASCII; we lowercase defensively).
    :return: True if the host is a syntactically valid public hostname /
        IP that is not loopback / private / link-local / reserved /
        multicast and not a known internal alias.
    """

    if not host:
        return False
    host = host.lower().strip(".")
    if host in _INTERNAL_HOST_NAMES:
        return False
    if any(host.endswith(suffix) for suffix in _INTERNAL_HOST_SUFFIXES):
        return False
    if host.startswith("saver_backend-"):  # docker-compose service hostnames
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # plain hostname, can't classify here
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


@register_detector()
class M3U8Detector(Detector):
    """Detector for raw HLS / M3U8 stream URLs."""

    SOURCE = SourceEnum.M3U8_YDL
    CONTROLLER = M3U8YdlController

    def match(self, url: str) -> Optional[Resolution]:
        """
        Check if the URL is a public HLS / M3U8 stream.

        Unlike every other detector, M3U8 has no host allow-list — any
        site can serve `.m3u8` playlists. To prevent the resolver from
        becoming an SSRF primitive (the matched URL is fed straight into
        yt-dlp + aria2c, which run inside the docker bridge alongside
        Postgres/Redis/Chrome-CDP/internal services), we reject loopback,
        private, link-local, multicast and reserved IPs as well as the
        well-known docker-internal hostnames.

        :param url: URL to check.
        """
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None
        # `.m3u8` must be the path extension, not a query/fragment substring,
        # otherwise `https://evil.com/?fake=.m3u8` would slip through.
        if not parsed.path.lower().endswith(".m3u8"):
            return None
        if not _is_safe_public_host(parsed.hostname or ""):
            return None
        return Resolution(source=self.SOURCE, url=self._clean_url(url))


@register_detector()
class DzenDetector(Detector):
    """Detector for Dzen videos."""

    SOURCE = SourceEnum.DZEN_YDL
    CONTROLLER = DzenYdlController
    HOSTS = (
        "dzen.ru",
        "www.dzen.ru",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "video": re.compile(r"^/video/watch/(?P<code>[a-zA-Z0-9_-]+)"),
    }
    _SHORTS_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/shorts/([a-zA-Z0-9_-]+)/?$")

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Dzen video url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        # yt-dlp cannot read /shorts/ pages; the same id opens as /video/watch/
        shorts = self._SHORTS_RE.match(urlparse(self._clean_url(url)).path)
        if shorts:
            url = f"https://dzen.ru/video/watch/{shorts.group(1)}"
        return self._match_regex(url)


@register_detector()
class OkDetector(Detector):
    """Detector for ok.ru videos."""

    SOURCE = SourceEnum.OK_YDL
    CONTROLLER = OkYdlController
    HOSTS = (
        "ok.ru",
        "www.ok.ru",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "video": re.compile(r"^/video/(?P<code>\d+)"),
        # The player other sites embed; a video VK embeds opens only this way
        "embed": re.compile(r"^/videoembed/(?P<code>\d+)"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid ok.ru video url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class GenericYdlDetector(Detector):
    """
    Detector for sites that need nothing but yt-dlp.

    Twitch, medal.tv and Snapchat Spotlight.

    Only links to one video are taken: a channel or a game page is not a
    download.
    """

    SOURCE = SourceEnum.GENERIC_YDL
    CONTROLLER = GenericYdlController
    TWITCH_HOSTS = ("twitch.tv",)
    MEDAL_HOSTS = ("medal.tv",)
    SNAPCHAT_HOSTS = ("snapchat.com",)
    # Prod 26.11-03.12: 40 Snapchat links «not supported». A Spotlight video is
    # /spotlight/<id> or /@user/spotlight/<id>; the share button's short link
    # leads to story.snapchat.com/o/<id> (see link_unwrap)
    _SPOTLIGHT_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^/(?:@[^/]+/)?(?:spotlight|o)/(?P<code>[A-Za-z0-9_-]{20,})/?$",
    )
    # Prod 07-21.12: 25 links «not supported». Since December the share
    # button's short link leads to one snap of a public story,
    # /@user/<snap id>; /add/<user>/<snap id> is the same snap. Prod 23.12-02.01:
    # it leads to story.snapchat.com/u/<user>/<snap id> now, 8 more links.
    _STORY_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^/(?:@(?P<user>[A-Za-z0-9._-]+)|(?:add|u)/(?P<add_user>[A-Za-z0-9._-]+))"
        r"/(?P<code>[A-Za-z0-9_-]{20,})/?$",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "twitch_clip": re.compile(r"^/[^/]+/clip/(?P<code>[A-Za-z0-9_-]+)/?$"),
        "twitch_video": re.compile(r"^/videos/(?P<code>\d+)/?$"),
        "medal_clip": re.compile(
            r"^/(?:[a-z]{2}/)?(?:games/[^/]+/)?clips/(?P<code>[A-Za-z0-9_-]+)/?",
        ),
    }
    _SHORT_CLIP_RE: ClassVar[re.Pattern[str]] = re.compile(r"^/([A-Za-z0-9_-]+)/?$")

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a single video of a supported site."""
        parsed = urlparse(self._clean_url(url))
        if self._host_in(url, *self.TWITCH_HOSTS):
            return self._match_twitch(url)
        if self._host_in(url, *self.MEDAL_HOSTS):
            return self._match_medal(url)
        if self._host_in(url, *self.SNAPCHAT_HOSTS):
            return self._match_snapchat(parsed.path)
        return None

    def _match_twitch(self, url: str) -> Optional[Resolution]:
        parsed = urlparse(self._clean_url(url))
        if (parsed.hostname or "").lower() == "clips.twitch.tv":
            short = self._SHORT_CLIP_RE.match(parsed.path)
            if not short:
                return None
            return Resolution(
                source=self.SOURCE,
                url=f"https://clips.twitch.tv/{short.group(1)}",
                metadata={"type": "twitch_clip", "code": short.group(1)},
            )
        resolution = self._match_regex(url)
        if resolution and str(resolution.metadata["type"]).startswith("twitch"):
            return resolution
        return None

    def _match_medal(self, url: str) -> Optional[Resolution]:
        resolution = self._match_regex(url)
        if resolution and resolution.metadata["type"] == "medal_clip":
            return resolution
        return None

    def _match_snapchat(self, path: str) -> Optional[Resolution]:
        spotlight = self._SPOTLIGHT_RE.match(path)
        if not spotlight:
            return self._match_snapchat_story(path)
        code = spotlight.group("code")
        # yt-dlp's Snapchat extractor takes /spotlight/<id> and fails («Unable
        # to extract next.js data», 03.12); with a user name in the address
        # the page goes to the generic extractor, which reads its video tag.
        # Snapchat opens the video whatever the name.
        return Resolution(
            source=self.SOURCE,
            url=f"https://www.snapchat.com/@snapchat/spotlight/{code}",
            metadata={"type": "snapchat_spotlight", "code": code},
        )

    def _match_snapchat_story(self, path: str) -> Optional[Resolution]:
        story = self._STORY_RE.match(path)
        if not story:
            return None
        user = story.group("user") or story.group("add_user")
        code = story.group("code")
        return Resolution(
            source=self.SOURCE,
            url=f"https://www.snapchat.com/@{user}/{code}",
            metadata={"type": "snapchat_story", "code": code, "user": user},
        )


@register_detector()
class SoundCloudDetector(Detector):
    """
    A SoundCloud track: soundcloud.com/<artist>/<track>.

    The share button's short link on.soundcloud.com/<code> is followed first
    (link_unwrap). A profile, a playlist (/sets/) or a page of the site is not
    one track.
    """

    SOURCE = SourceEnum.SOUNDCLOUD_YDL
    CONTROLLER = SoundCloudYdlController
    HOSTS = ("soundcloud.com", "www.soundcloud.com", "m.soundcloud.com")
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "track": re.compile(r"^/(?P<artist>[\w-]+)/(?P<code>[\w-]+)/?$"),
    }
    _NOT_ARTISTS: ClassVar[frozenset[str]] = frozenset(
        {
            "discover",
            "search",
            "stream",
            "charts",
            "you",
            "settings",
            "upload",
            "pages",
        },
    )
    _NOT_TRACKS: ClassVar[frozenset[str]] = frozenset(
        {
            "sets",
            "tracks",
            "likes",
            "reposts",
            "albums",
            "popular-tracks",
            "followers",
            "following",
            "comments",
            "spotlight",
            "toptracks",
        },
    )

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is one SoundCloud track."""
        if not self._host_in(url, *self.HOSTS):
            return None
        resolution = self._match_regex(url)
        if resolution is None:
            return None
        artist = str(resolution.metadata.get("artist", "")).lower()
        code = str(resolution.metadata.get("code", "")).lower()
        if artist in self._NOT_ARTISTS or code in self._NOT_TRACKS:
            return None
        return resolution


@register_detector()
class FacebookDetector(Detector):
    """Detector for Facebook videos."""

    SOURCE = SourceEnum.FACEBOOK_YDL
    CONTROLLER = FacebookYdlController
    HOSTS = (
        "facebook.com",
        "www.facebook.com",
        "m.facebook.com",
        "fb.watch",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        # /<page>/videos/<id>/ and /<page>/videos/<title>/<id>/
        "videos": re.compile(r"^/(?:[^/]+)/videos/(?:[^/]+/)?(?P<code>\d+)/?$"),
        "reel": re.compile(r"^/reel/(?P<code>\d+)/?$"),
        # share/v is a video, share/r a reel
        "share": re.compile(r"^/share/[vr]/(?P<code>[^/]+)/?$"),
    }
    _WATCH_RE: ClassVar[re.Pattern[str]] = re.compile(r"v=(\d+)")

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Facebook video/reel url."""
        if not self._host_in(url, *self.HOSTS):
            return None

        parsed = urlparse(url)
        match = self._WATCH_RE.search(parsed.query)
        if parsed.path == "/watch/" and match:
            url = f"https://www.facebook.com/author/videos/{match.group(1)}"
        return self._match_regex(url)


@register_detector()
class KinovodDetector(Detector):
    """Detector for Kinovod videos."""

    SOURCE = SourceEnum.KINOVOD_YDL
    CONTROLLER = KinovodYdlController
    HOSTS = (
        "kivod2.xyz",
        "knvdk.xyz",
        "kinovod.pro",
        "www.kinovod.pro",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "film": re.compile(r"^/film/(?P<code>[^/]+)(?:/.*)?$"),
        "tv_show": re.compile(r"^/tv_show/(?P<code>[^/]+)(?:/.*)?$"),
        "serial": re.compile(r"^/serial/(?P<code>[^/]+)(?:/.*)?$"),
        "trailer": re.compile(r"^/trailer/(?P<code>[^/]+)(?:/.*)?$"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Kinovod video/serial url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class YmDanticDetector(Detector):
    """Detector for Yandex Music ymdantic."""

    SOURCE = SourceEnum.YMDANTIC
    CONTROLLER = YmdanticController
    HOSTS = (
        "music.yandex.ru",
        "music.yandex.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        YandexMusicContentTypeEnum.TRACK: re.compile(
            r".*/track/(?P<code>\d+)(?:[?#]|$)",
        ),
        YandexMusicContentTypeEnum.ALBUM: re.compile(
            r".*/album/(?P<code>\d+)(?:[?#]|$)",
        ),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Yandex album/track url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class RedditDetector(Detector):
    """Detector for Reddit urls."""

    SOURCE = SourceEnum.REDDIT_YDL
    CONTROLLER = RedditYdlController
    HOSTS = (
        "reddit.com",
        "www.reddit.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "comments": re.compile(r".*/comments/(?P<code>[^/]+)"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid Reddit comment url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class DouyinDetector(Detector):
    """Detector for Douyin urls."""

    SOURCE = SourceEnum.DOUYIN
    CONTROLLER = DouyinController
    HOSTS = (
        "douyin.com",
        "www.douyin.com",
        "v.douyin.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "video": re.compile(r"^/video/(?P<code>[^/]+)"),
        "modal_id": re.compile(r".*[?&]modal_id=(?P<code>[^&]+)"),
        "video1": re.compile(r"^/(?P<code>[^/]+)"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid douyin url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        modal_id = self.REGEX["modal_id"].match(url)
        resolution = self._match_regex(url)
        if modal_id and resolution is not None:
            resolution.metadata = modal_id.groupdict()
            resolution.metadata["type"] = "modal_id"
        return resolution


@register_detector()
class KwaiDetector(Detector):
    """Detector for Douyin urls."""

    SOURCE = SourceEnum.KWAI
    CONTROLLER = KwaiController
    HOSTS = (
        "kwai.com",
        "www.kwai.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "video": re.compile(r"/@[^/]+/video/(?P<code>[^/]+)"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid douyin url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


@register_detector()
class KuaishouDetector(Detector):
    """Detector for Douyin urls."""

    SOURCE = SourceEnum.KUAISHOU
    CONTROLLER = KuaishouController
    HOSTS = (
        "kuaishou.com",
        "www.kuaishou.com",
    )
    REGEX: ClassVar[dict[str, re.Pattern[str]]] = {
        "short-video": re.compile(r"^/short-video/(?P<code>[^/]+)"),
    }

    def match(self, url: str) -> Optional[Resolution]:
        """Check if the url is a valid douyin url."""
        if not self._host_in(url, *self.HOSTS):
            return None
        return self._match_regex(url)


class SourceResolver:
    """Resolver for source of the message."""

    _URL_RE = re.compile(r"(https?://\S+)", re.IGNORECASE)

    def __init__(self, detectors: Optional[Iterable[Detector]] = None) -> None:
        detectors_list = list(detectors) if detectors else list(_REGISTRY)
        self._detectors: dict[SourceEnum, Detector] = {
            detector.SOURCE: detector for detector in detectors_list
        }

    def resolve(self, text: str) -> Resolution:
        """
        Resolve the source of the message.

        :param text: Message text to check.
        :return: Resolution if the url is a valid url for the detector, None otherwise.
        """
        urls = self._URL_RE.findall(text)
        # The invitation counts only when there is no other link in the text
        links = [url for url in urls if not TIKTOK_LITE_RE.match(url)] or urls
        url = first_link(links[0]) if links else text
        for detector in self._detectors.values():
            res = detector.match(url)
            if res is not None:
                return res
        return Resolution(source=SourceEnum.UNSUPPORTED, url=url)

    def get_controller(
        self,
        source: str | SourceEnum | Resolution,
    ) -> Type[BaseSourceController] | None:
        """
        Get controller for source.

        :param source: Source.
        :return: Controller.
        """
        if isinstance(source, str):
            source = self.resolve(source)
        if isinstance(source, Resolution):
            source = source.source
        controller = self._detectors[source].CONTROLLER
        if controller is None or controller is BaseSourceController:
            return None
        return controller

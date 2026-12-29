import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, ClassVar

from yt_dlp import DownloadError

from saver_backend.services.downloaders.ydl_source import is_connection_failure
from saver_backend.services.downloaders.youtube_video_ydl_source import (
    YouTubeVideoYdlController,
    is_bot_check,
    is_gone,
)

# Videos on one page of the playlist menu
PAGE_SIZE = 10
# Pages the menu goes to: page N makes yt-dlp read the playlist up to it,
# 100 videos per request to YouTube
MAX_PAGES = 50

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
# How YouTube answers for a playlist nobody can open
_CLOSED_MARKERS = (
    "does not exist",
    "is private",
    "Unsupported URL",
    "HTTP Error 404",
    "This playlist type is unviewable",
)


def playlist_url(list_id: str) -> str:
    """
    Link yt-dlp reads a playlist by.

    A mix (id RD...) built for an artist or a song is «unviewable» as a
    playlist page; with playnext=1 yt-dlp reads it through the player, as
    the share button's link does (checked 26.12, RDEM_...: 10 of 10).

    :param list_id: Id of the playlist.
    :return: The link.
    """
    url = f"https://www.youtube.com/playlist?list={list_id}"
    return url + "&playnext=1" if list_id.startswith("RD") else url


@dataclass
class PlaylistEntry:
    """One video of a playlist page."""

    video_id: str
    title: str
    duration: int | None = None


@dataclass
class PlaylistPage:
    """Part of a playlist shown in one menu."""

    list_id: str
    title: str
    page: int
    count: int | None
    entries: list[PlaylistEntry] = field(default_factory=list)
    has_next: bool = False

    @property
    def pages(self) -> int | None:
        """Number of pages in the menu, None when YouTube gives no count (a mix)."""
        if not self.count:
            return None
        return min(MAX_PAGES, -(-self.count // PAGE_SIZE))


def _entries(info: dict[str, Any]) -> list[PlaylistEntry]:
    entries = []
    for item in info.get("entries") or []:
        video_id = (item or {}).get("id") or ""
        if not _VIDEO_ID_RE.match(video_id):
            continue
        duration = item.get("duration")
        entries.append(
            PlaylistEntry(
                video_id=video_id,
                title=(item.get("title") or video_id).strip(),
                duration=int(duration) if duration else None,
            ),
        )
    return entries


def playlist_page(info: dict[str, Any], list_id: str, page: int) -> PlaylistPage:
    """
    Build a menu page from what yt-dlp gave for one page and one video more.

    :param info: Flat playlist info for PAGE_SIZE + 1 videos from the page start.
    :param list_id: Id of the playlist.
    :param page: Page number from 0.
    :return: The page.
    """
    entries = _entries(info)
    count = info.get("playlist_count")
    return PlaylistPage(
        list_id=list_id,
        title=(info.get("title") or "YouTube").strip(),
        page=page,
        count=int(count) if count else None,
        entries=entries[:PAGE_SIZE],
        has_next=len(entries) > PAGE_SIZE and page + 1 < MAX_PAGES,
    )


class YouTubePlaylistController(YouTubeVideoYdlController):
    """
    Reads a YouTube playlist for the menu, a page of videos at a time.

    The routes are the ones of a video: proxies, the server, the Russian
    proxies. A video picked in the menu goes on as a link to that video.
    """

    RETRIES_ON_ERROR: ClassVar[int] = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Ask yt-dlp for the list of videos only, without their formats."""
        super().__init__(*args, **kwargs)
        self._yt_dlp.params.update(
            {"extract_flat": "in_playlist", "noplaylist": False},
        )

    async def get_page(self, page: int) -> PlaylistPage | None:
        """
        Get one page of the playlist.

        :param page: Page number from 0.
        :return: The page, None when the user has already been told why not.
        """
        start = page * PAGE_SIZE + 1
        # One video more than the page shows: tells if there is a next page
        self._yt_dlp.params["playlist_items"] = f"{start}-{start + PAGE_SIZE}"
        info = await self._extract()
        if info is None:
            return None
        list_id = str(self._resolution.metadata.get("code") or info.get("id") or "")
        return playlist_page(info, list_id, page)

    async def _extract(self) -> dict[str, Any] | None:
        await self._prepare_routes()
        url = self._resolution.url
        while True:
            try:
                return await asyncio.to_thread(
                    self._yt_dlp.extract_info,
                    url=url,
                    download=False,
                )
            except DownloadError as error:
                if await self._closed_playlist(error):
                    return None
                await self._note_bot_check(error)
                if not self._next_try(error):
                    raise

    async def _closed_playlist(self, error: DownloadError) -> bool:
        closed = any(marker in str(error) for marker in _CLOSED_MARKERS)
        if not closed and not is_gone(error):
            return False
        logging.info(
            "YouTube playlist is closed or gone: %s (%s)",
            self._resolution.url,
            error,
        )
        await self.delete_processing_message()
        await self._telegram_bot_controller.send_content_not_found_error(
            telegram_id=self._telegram_id,
        )
        return True

    def _next_try(self, error: DownloadError) -> bool:
        route_failed = (
            "403: Forbidden" in str(error)
            or "Unable to connect to proxy" in str(error)
            or is_bot_check(error)
            or is_connection_failure(error)
        )
        if route_failed and self._next_route(bot_check=is_bot_check(error)):
            logging.warning("[youtube] playlist route failed, next one: %s", error)
            return True
        return self._retry_from_server(error) or self._retry_through_ru(error)

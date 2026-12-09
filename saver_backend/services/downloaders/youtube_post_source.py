"""
Pictures of a YouTube community post: youtube.com/post/<id>.

yt-dlp has no extractor for posts, and the bot answered «not supported» to
them (16 links in three days on prod 06-09.12). The posts people sent were
one or several pictures, often from the Shorts feed (?surface=shorts). The
page of a post carries them in ytInitialData.
"""

import json
import logging
import random
import re
import uuid
from typing import Any, ClassVar, Iterator

import httpx

from saver_backend.entities.enums import SourceEnum
from saver_backend.services.consts import BASE_DOWNLOAD_PATH
from saver_backend.services.downloaders.base_source import BaseSourceController
from saver_backend.services.downloaders.schema import PhotoDTO

PAGE_TIMEOUT = 20
PICTURE_TIMEOUT = 30
# The server's address, then this many proxies
PAGE_PROXY_TRIES = 2
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# Proxies in the EU were sent to consent.youtube.com without it (prod 09.12)
CONSENT_COOKIES = {"SOCS": "CAI"}
INITIAL_DATA_RE = re.compile(r"var ytInitialData = (\{.*?\});</script>", re.DOTALL)
# The original picture as JPEG, at most 2048 px on the longer side
PICTURE_SIZE = "=s2048-rj"


def _find(node: Any, key: str) -> Iterator[Any]:
    """Every value stored under the key, at any depth."""
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield value
            yield from _find(value, key)
    elif isinstance(node, list):
        for value in node:
            yield from _find(value, key)


def read_post(page: str, post_id: str) -> tuple[list[str], str] | None:
    """
    Pictures and text of the post from its page.

    :param page: HTML of youtube.com/post/<id>.
    :param post_id: Id of the post.
    :return: Links of the pictures and the text, None when the page has no post.
    """
    found = INITIAL_DATA_RE.search(page)
    if not found:
        return None
    try:
        data = json.loads(found.group(1))
    except ValueError:
        return None
    posts = [p for p in _find(data, "backstagePostRenderer") if isinstance(p, dict)]
    post = next((p for p in posts if p.get("postId") == post_id), None)
    if post is None:
        return None
    pictures: list[str] = []
    for image in _find(post.get("backstageAttachment") or {}, "backstageImageRenderer"):
        thumbnails = (image.get("image") or {}).get("thumbnails") or []
        if thumbnails and thumbnails[-1].get("url"):
            # The link ends with its size: =s928-c-fcrop64=...
            base = str(thumbnails[-1]["url"]).split("=", maxsplit=1)[0]
            if base not in pictures:
                pictures.append(base)
    runs = (post.get("contentText") or {}).get("runs") or []
    text = "".join(str(run.get("text") or "") for run in runs).strip()
    return [base + PICTURE_SIZE for base in pictures], text


class YouTubePostController(BaseSourceController):
    """Sends the pictures of a YouTube community post."""

    SOURCE: ClassVar[SourceEnum] = SourceEnum.YOUTUBE_POST

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._download_directory = BASE_DOWNLOAD_PATH / self.SOURCE.value
        self._download_directory.mkdir(parents=True, exist_ok=True)

    async def close(self) -> None:
        """Nothing is kept open."""

    async def download_video(self) -> None:
        """Read the post and send its pictures."""
        if self._inline_query_id:
            await self._telegram_bot_controller.answer_inline_query_error(
                inline_query_id=self._inline_query_id,
            )
            return
        post_id = str(self._resolution.metadata.get("code"))
        page = await self._read_page(f"https://www.youtube.com/post/{post_id}")
        post = read_post(page, post_id) if page else None
        if not post or not post[0]:
            logging.error(
                "YouTube post has no pictures we can read: %s; user_id=%s",
                self._resolution.url,
                self._telegram_id,
            )
            await self._send_error_message()
            return
        links, text = post
        photos = await self._download_pictures(links, post_id, text)
        if not photos:
            await self._send_error_message()
            return
        try:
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
        finally:
            self.cleanup_files(photos)

    def _routes(self) -> list[str | None]:
        proxies = [p for p in [self._proxy, *self._proxies] if p]
        return [None, *random.sample(proxies, min(PAGE_PROXY_TRIES, len(proxies)))]

    def _client(self, proxy: str | None, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            proxy=proxy,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
            cookies=CONSENT_COOKIES,
        )

    async def _read_page(self, url: str) -> str | None:
        for proxy in self._routes():
            try:
                async with self._client(proxy, PAGE_TIMEOUT) as client:
                    response = await client.get(url)
            except httpx.HTTPError as e:
                logging.warning("YouTube post page was not read: %r", e)
                continue
            if response.status_code == 200 and "ytInitialData" in response.text:
                return response.text
            logging.warning(
                "YouTube post page without data: %s %s",
                response.status_code,
                response.url.host,
            )
        return None

    async def _download_pictures(
        self,
        links: list[str],
        post_id: str,
        text: str,
    ) -> list[PhotoDTO]:
        photos: list[PhotoDTO] = []
        async with self._client(None, PICTURE_TIMEOUT) as client:
            for index, link in enumerate(links):
                try:
                    response = await client.get(link)
                    response.raise_for_status()
                except httpx.HTTPError as e:
                    logging.warning(
                        "YouTube post picture %s was not downloaded: %r", index, e
                    )
                    continue
                path = self._download_directory / (
                    f"{post_id}_{index}_{uuid.uuid4().hex[:6]}.jpg"
                )
                path.write_bytes(response.content)
                photos.append(
                    PhotoDTO(
                        url=self._resolution.url,
                        source_id=post_id,
                        description=text or None,
                        path=path,
                    ),
                )
        return photos

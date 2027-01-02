"""
Find the video behind a link that only points to it.

Yandex Video shows videos hosted elsewhere (YouTube, VK, Rutube, OK) under its
own address, and share.google is a redirect made by the share button of the
Google app. People send such links as they are; the bot answered «not
supported» (55 times on prod on 21-23.11) although it downloads the video
itself.

On 26.11-03.12 the bot answered «not supported» to 358 Instagram links of the
share button (instagram.com/share/<code>, 60 people), to short Rutube links of
r2be.ru and to Google search results (google.com/url?q=<link>). Instagram and
r2be.ru answer such a link with a redirect to the reel or the video; Google
keeps the address in the link itself.

On 03.12 19:31 one person sent 39 share links in three minutes, and Instagram
sent a third of them from the server's address to its login page; the same
links led to the reel from every address on the next morning.
"""

import json
import logging
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from saver_backend.services.glued_links import first_link
from saver_backend.settings import settings

# The host may carry a prefix of the app the search was opened from:
# tel.yandex.ru, twitter.yandex.com.tr, fb.yandex.com.tr (12 links on 12-26.12)
YANDEX_VIDEO_RE = re.compile(
    r"^https?://(?:[a-z0-9-]+\.)?(?:yandex\.(?:ru|kz|uz|by|com|com\.tr)|ya\.ru)"
    r"/video/(?:touch/)?preview/\d+",
    re.IGNORECASE,
)
SHARE_GOOGLE_RE = re.compile(r"^https?://share\.google/[A-Za-z0-9_-]+", re.IGNORECASE)
# The share button of the Instagram app: /share/<code>, /share/reel/<code>
INSTAGRAM_SHARE_RE = re.compile(
    r"^https?://(?:www\.|m\.)?instagram\.com/share/(?:(?:reels?|p)/)?[A-Za-z0-9_-]+/?(?:[?#]\S*)?$",
    re.IGNORECASE,
)
# Where Instagram sends a request it does not want to answer from this address
INSTAGRAM_LOGIN_RE = re.compile(
    r"^https?://(?:www\.)?instagram\.com/accounts/login", re.IGNORECASE
)
# Proxies asked after the server's address was sent to the login page
INSTAGRAM_SHARE_PROXY_TRIES = 2
# Short links of Rutube: r2be.ru/<code>/
R2BE_RE = re.compile(r"^https?://(?:www\.)?r2be\.ru/[A-Za-z0-9_-]+", re.IGNORECASE)
# The share button of Snapchat: snapchat.com/t/<code>, through
# www.snapchat.com:443/t/<code> to story.snapchat.com/o/<id>
SNAPCHAT_SHORT_RE = re.compile(
    r"^https?://(?:www\.)?snapchat\.com(?::443)?/t/[A-Za-z0-9_-]+",
    re.IGNORECASE,
)
# The share button of the Reddit app: reddit.com/r/<name>/s/<code>, a redirect to
# the post. Prod 03.12-02.01: 17 such links (13 people) were «not supported».
REDDIT_SHARE_RE = re.compile(
    r"^https?://(?:www\.|old\.|m\.)?reddit\.com/(?:r|u|user)/[^/?#\s]+/s/[A-Za-z0-9]+",
    re.IGNORECASE,
)
# The share button of SoundCloud: on.soundcloud.com/<code>
ON_SOUNDCLOUD_RE = re.compile(
    r"^https?://on\.soundcloud\.com/[A-Za-z0-9]+", re.IGNORECASE
)
# Short links that answer with a plain redirect to the video
SHORT_LINKS = (R2BE_RE, SNAPCHAT_SHORT_RE, ON_SOUNDCLOUD_RE, REDDIT_SHARE_RE)
# A Google search result: google.com/url?q=<link> or ?url=<link>
GOOGLE_URL_RE = re.compile(
    r"^https?://(?:www\.)?google\.[a-z.]+/url\?\S+",
    re.IGNORECASE,
)
# Links opened inside Instagram, Facebook and VK carry the address in a
# parameter: l.instagram.com/?u=<link>, vk.ru/away.php?to=<link>
AWAY_RE = re.compile(
    r"^https?://(?:(?:l|lm)\.(?:instagram|facebook)\.com/(?:l\.php)?\?"
    r"|(?:www\.|m\.)?vk\.(?:ru|com)/away\.php\?)\S+",
    re.IGNORECASE,
)
VIDEO_URL_RE = re.compile(r'"videoUrl":"((?:[^"\\]|\\.)+)"')
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

UNWRAP_TIMEOUT = 8
# Two tries have to fit into the time a user waits for the first answer
YANDEX_TIMEOUT = 6
# share.google answers with a redirect to google.com, which redirects on
MAX_GOOGLE_HOPS = 3
GOOGLE_HOSTS = ("share.google", "google.com", "www.google.com")
# Instagram answers a browser with the page and a plain client with a redirect
PLAIN_CLIENT_HEADERS = {"User-Agent": "curl/8.5.0"}


def wrapped_link(text: str) -> str | None:
    """
    The first link of a message when it only points to a video elsewhere.

    :param text: Text of the message.
    :return: The link to unwrap or None.
    """
    found = URL_RE.search(text or "")
    if not found:
        return None
    url = first_link(found.group(0))
    if any(
        pattern.match(url)
        for pattern in (
            YANDEX_VIDEO_RE,
            SHARE_GOOGLE_RE,
            INSTAGRAM_SHARE_RE,
            GOOGLE_URL_RE,
            AWAY_RE,
            *SHORT_LINKS,
        )
    ):
        return url
    return None


def _remote_dns(proxy: str) -> str:
    """
    The proxy with names resolved on its side.

    curl answered «cannot complete SOCKS5 connection» (error 97) for every
    proxy of prod given as socks5://, and the page was never read through a
    proxy (03.12); with socks5h:// the same proxies give it in a second.
    """
    if proxy.lower().startswith("socks5://"):
        return "socks5h://" + proxy[len("socks5://") :]
    return proxy


async def _yandex_page(url: str) -> Any:
    # Yandex shows a captcha to a plain HTTP client and the page to a browser.
    # The server's own address is tried first; on 24-25.11 it timed out for 10
    # of 29 links, so a proxy is tried after it.
    proxies = [*settings.proxies_ru, *settings.proxies]
    routes: list[str | None] = [None]
    if proxies:
        routes.append(_remote_dns(secrets.choice(proxies)))
    for attempt, proxy in enumerate(routes, start=1):
        try:
            async with AsyncSession(
                impersonate="chrome",
                timeout=YANDEX_TIMEOUT,
                proxy=proxy,
            ) as session:
                return await session.get(url)
        except RequestException as e:
            logging.warning(
                "Yandex Video page was not read (attempt %s of %s): %s",
                attempt,
                len(routes),
                type(e).__name__,
            )
    return None


async def _yandex_video_target(url: str) -> str | None:
    response = await _yandex_page(url)
    if response is None:
        return None
    found = VIDEO_URL_RE.search(response.text)
    if not found:
        logging.warning(
            "Yandex Video page has no video link (status %s, captcha: %s)",
            response.status_code,
            "showcaptcha" in str(response.url),
        )
        return None
    try:
        target = json.loads(f'"{found.group(1)}"')
    except ValueError:
        return None
    return target if isinstance(target, str) else None


async def _share_google_target(url: str) -> str | None:
    # Redirects are followed only inside Google: the first address outside it
    # is the answer and is not requested from here
    current = url
    try:
        async with httpx.AsyncClient(
            timeout=UNWRAP_TIMEOUT,
            follow_redirects=False,
        ) as client:
            for _hop in range(MAX_GOOGLE_HOPS):
                response = await client.get(current)
                location = response.headers.get("location")
                if not response.is_redirect or not location:
                    return None
                host = (urlparse(location).hostname or "").lower()
                if host not in GOOGLE_HOSTS:
                    return location
                current = location
    except httpx.HTTPError as e:
        logging.warning("share.google link was not followed: %s", type(e).__name__)
    return None


async def _redirect_target(
    url: str,
    wrapper: re.Pattern[str],
    proxy: str | None = None,
) -> str | None:
    """
    Where a short link leads: the first address that is not a short link.

    Only the short link itself is requested; the address it leads to is not.
    """
    current = url
    try:
        async with httpx.AsyncClient(
            timeout=UNWRAP_TIMEOUT,
            follow_redirects=False,
            headers=PLAIN_CLIENT_HEADERS,
            proxy=proxy,
        ) as client:
            for _hop in range(MAX_GOOGLE_HOPS):
                response = await client.get(current)
                location = response.headers.get("location")
                if not response.is_redirect or not location:
                    logging.warning(
                        "Short link gave no redirect (status %s): %s",
                        response.status_code,
                        url,
                    )
                    return None
                location = str(response.url.join(location))
                if not wrapper.match(location):
                    return location
                current = location
    except httpx.HTTPError as e:
        logging.warning("Short link was not followed: %s: %s", type(e).__name__, url)
    return None


async def _instagram_share_target(url: str) -> str | None:
    """Where an Instagram share link leads, through a proxy after a login page."""
    proxies = list(settings.proxies)
    picked = secrets.SystemRandom().sample(
        proxies, min(INSTAGRAM_SHARE_PROXY_TRIES, len(proxies))
    )
    routes: list[str | None] = [None, *(_remote_dns(p) for p in picked)]
    for proxy in routes:
        target = await _redirect_target(url, INSTAGRAM_SHARE_RE, proxy=proxy)
        if not target or not INSTAGRAM_LOGIN_RE.match(target):
            return target
        logging.warning(
            "Instagram sent the share link to its login page (%s): %s",
            "through a proxy" if proxy else "from the server",
            url,
        )
    return None


def _parameter_target(url: str, names: tuple[str, ...]) -> str | None:
    query = parse_qs(urlparse(url).query)
    for name in names:
        value = (query.get(name) or [""])[0]
        if value.lower().startswith(("http://", "https://")):
            return value
    # Newer Google results carry the address encoded (url=CAES...) and Google
    # answers a plain request for them with 400: nothing to do
    return None


async def unwrap(url: str) -> str | None:
    """
    Address of the video a wrapping link points to.

    :param url: A link picked by wrapped_link.
    :return: The address of the video, None when it could not be found.
    """
    if YANDEX_VIDEO_RE.match(url):
        target = await _yandex_video_target(url)
    elif SHARE_GOOGLE_RE.match(url):
        target = await _share_google_target(url)
    elif INSTAGRAM_SHARE_RE.match(url):
        target = await _instagram_share_target(url)
    elif GOOGLE_URL_RE.match(url):
        target = _parameter_target(url, ("q", "url"))
    elif AWAY_RE.match(url):
        target = _parameter_target(url, ("u", "to"))
    else:
        short = next((link for link in SHORT_LINKS if link.match(url)), None)
        target = await _redirect_target(url, short) if short else None
    if not target or not target.lower().startswith(("http://", "https://")):
        return None
    return target

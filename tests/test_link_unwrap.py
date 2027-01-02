from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from aiogram.types import Chat, Message, Update

from saver_backend.entities.enums import SourceEnum
from saver_backend.services import link_unwrap
from saver_backend.services.downloaders.resolver import SourceResolver
from saver_backend.services.link_unwrap import unwrap, wrapped_link
from saver_backend.telegram_bot.middlewares import link_unwrap as middleware_module
from saver_backend.telegram_bot.middlewares.link_unwrap import LinkUnwrapMiddleware

YANDEX = "https://yandex.ru/video/preview/12351958289685876736"
YANDEX_TOUCH = "https://yandex.kz/video/touch/preview/17231410149701787393?text=a"
SHARE = "https://share.google/NthyacRiR5oHsUKqAN"
IG_SHARE = "https://www.instagram.com/share/BAbb-kdjP4"
R2BE = "https://r2be.ru/YTiJPj8/?r=a"
GOOGLE_RESULT = (
    "https://www.google.com/url?opi=89978449"
    "&q=https://www.youtube.com/watch%3Fv%3DLT9kzvUfvsk&sa=U"
)

REDDIT_SHARE = "https://www.reddit.com/r/Ethiopia/s/tHKVUGAkBh"


@pytest.mark.parametrize(
    ("text", "link"),
    [
        (YANDEX, YANDEX),
        (f"look {YANDEX_TOUCH}", YANDEX_TOUCH),
        ("https://ya.ru/video/preview/123", "https://ya.ru/video/preview/123"),
        (
            "https://tel.yandex.ru/video/touch/preview/17781135006911330621",
            "https://tel.yandex.ru/video/touch/preview/17781135006911330621",
        ),
        (
            "https://fb.yandex.com.tr/video/touch/preview/6930340526822860225?noreask=1",
            "https://fb.yandex.com.tr/video/touch/preview/6930340526822860225?noreask=1",
        ),
        ("https://yandex.ru.example.com/video/preview/123", None),
        ("https://notyandex.ru/video/preview/123", None),
        (SHARE, SHARE),
        (IG_SHARE, IG_SHARE),
        (
            "https://instagram.com/share/reel/BAbb-kdjP4/",
            "https://instagram.com/share/reel/BAbb-kdjP4/",
        ),
        (f"смотри {R2BE}", R2BE),
        (GOOGLE_RESULT, GOOGLE_RESULT),
        ("https://snapchat.com/t/vBSSAK04", "https://snapchat.com/t/vBSSAK04"),
        (
            "https://on.soundcloud.com/YICJVaoTTUeAwZYnH4",
            "https://on.soundcloud.com/YICJVaoTTUeAwZYnH4",
        ),
        (REDDIT_SHARE, REDDIT_SHARE),
        ("https://www.reddit.com/r/Ethiopia/comments/1yud6qb/title/", None),
        # fb.watch sends servers and proxies to the login page (prod 03.12)
        ("https://fb.watch/LgO8YCyBJF/?mibextid=Nif5oz", None),
        ("https://www.instagram.com/reel/DgaLHCcNdvB/", None),
        ("https://www.instagram.com/s/aGlnaGxpZ2h0OjE4MDY1", None),
        ("https://yandex.ru/search/?text=video", None),
        ("https://youtu.be/mztYUsX_3PQ", None),
        ("no link here", None),
    ],
)
def test_only_wrapping_links_are_picked(text: str, link: str | None) -> None:
    """Ordinary links are left alone and cost no extra request."""
    assert wrapped_link(text) == link


def _yandex_session(text: str) -> MagicMock:
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    response = MagicMock(text=text, status_code=200, url=YANDEX)
    session.get = AsyncMock(return_value=response)
    return session


@pytest.mark.anyio
async def test_yandex_video_gives_the_address_of_the_video() -> None:
    """The page names the video it shows, with escaped slashes."""
    page = '..."videoUrl":"http:\\/\\/www.youtube.com\\/watch?v=mztYUsX_3PQ",...'
    with patch.object(link_unwrap, "AsyncSession", return_value=_yandex_session(page)):
        assert await unwrap(YANDEX) == "http://www.youtube.com/watch?v=mztYUsX_3PQ"


@pytest.mark.anyio
async def test_captcha_page_gives_nothing() -> None:
    """Without the video link the message goes on as it came."""
    with patch.object(
        link_unwrap,
        "AsyncSession",
        return_value=_yandex_session("<html>captcha</html>"),
    ):
        assert await unwrap(YANDEX) is None


@pytest.mark.anyio
async def test_share_google_stops_at_the_first_address_outside_google() -> None:
    """The target itself is never requested from the server."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.host == "share.google":
            return httpx.Response(
                302,
                headers={"location": "https://www.google.com/share.google?q=abc"},
            )
        return httpx.Response(302, headers={"location": "https://ok.ru/video/123"})

    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    with patch.object(link_unwrap.httpx, "AsyncClient", client):
        assert await unwrap(SHARE) == "https://ok.ru/video/123"

    assert asked == [SHARE, "https://www.google.com/share.google?q=abc"]


def _mock_client(handler: Any) -> Any:
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    return client


@pytest.mark.anyio
async def test_instagram_share_link_leads_to_the_reel() -> None:
    """26.11-03.12: 358 such links got «not supported» on prod."""
    asked: list[httpx.Request] = []
    reel = "https://www.instagram.com/reel/DgaLHCcNdvB/?evlk=M2tlZm93MW1tbnA5"

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(302, headers={"location": reel})

    with patch.object(link_unwrap.httpx, "AsyncClient", _mock_client(handler)):
        assert await unwrap(IG_SHARE) == reel

    # Only the short link is asked, as a plain client: a browser gets the page
    assert [str(r.url) for r in asked] == [IG_SHARE]
    assert asked[0].headers["user-agent"].startswith("curl/")


@pytest.mark.anyio
async def test_instagram_share_link_without_redirect_is_kept() -> None:
    """The page instead of a redirect: the message goes on as it came."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html></html>")

    with patch.object(link_unwrap.httpx, "AsyncClient", _mock_client(handler)):
        assert await unwrap(IG_SHARE) is None


LOGIN = "https://www.instagram.com/accounts/login/?next=https%3A%2F%2Fwww.instagram.com%2Fshare%2FBAbb"
REEL = "https://www.instagram.com/reel/DgaLHCcNdvB/?evlk=M2tlZm93MW1tbnA5"


def _client_by_route(answers: dict[str | None, str], routes: list[str | None]) -> Any:
    """A client that redirects to the address given for its proxy."""
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        proxy = kwargs.pop("proxy", None)
        routes.append(proxy)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": answers[proxy]})

        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    return client


@pytest.mark.anyio
async def test_instagram_login_page_is_asked_again_through_a_proxy() -> None:
    """Prod 03.12 19:31: a third of 39 share links went to the login page."""
    routes: list[str | None] = []
    answers = {None: LOGIN, "socks5h://p:1": REEL}

    with (
        patch.object(
            link_unwrap.httpx, "AsyncClient", _client_by_route(answers, routes)
        ),
        patch.object(link_unwrap.settings, "proxies", ["socks5://p:1"]),
    ):
        assert await unwrap(IG_SHARE) == REEL

    assert routes == [None, "socks5h://p:1"]


@pytest.mark.anyio
async def test_instagram_login_page_everywhere_gives_nothing() -> None:
    """The login page is not passed on as the link of the video."""
    routes: list[str | None] = []
    proxies = ["socks5://p:1", "socks5://p:2", "socks5://p:3"]
    answers: dict[str | None, str] = {None: LOGIN}
    answers.update({link_unwrap._remote_dns(p): LOGIN for p in proxies})  # noqa: SLF001

    with (
        patch.object(
            link_unwrap.httpx, "AsyncClient", _client_by_route(answers, routes)
        ),
        patch.object(link_unwrap.settings, "proxies", proxies),
    ):
        assert await unwrap(IG_SHARE) is None

    assert len(routes) == 1 + link_unwrap.INSTAGRAM_SHARE_PROXY_TRIES
    assert routes[0] is None


@pytest.mark.anyio
async def test_instagram_share_without_proxies_asks_once() -> None:
    """Without proxies only the server's address is asked."""
    routes: list[str | None] = []

    with (
        patch.object(
            link_unwrap.httpx, "AsyncClient", _client_by_route({None: LOGIN}, routes)
        ),
        patch.object(link_unwrap.settings, "proxies", []),
    ):
        assert await unwrap(IG_SHARE) is None

    assert routes == [None]


@pytest.mark.anyio
async def test_snapchat_short_link_goes_through_its_own_hops() -> None:
    """snapchat.com/t -> www.snapchat.com:443/t -> story.snapchat.com/o/<id>."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.host == "snapchat.com":
            return httpx.Response(
                301, headers={"location": "https://www.snapchat.com:443/t/vBSSAK04"}
            )
        return httpx.Response(
            303, headers={"location": "https://story.snapchat.com/o/W7_ED?invite_id=1"}
        )

    with patch.object(link_unwrap.httpx, "AsyncClient", _mock_client(handler)):
        assert (
            await unwrap("https://snapchat.com/t/vBSSAK04")
            == "https://story.snapchat.com/o/W7_ED?invite_id=1"
        )

    assert len(asked) == 2


@pytest.mark.anyio
async def test_reddit_share_link_leads_to_the_post() -> None:
    """The bot takes /comments/ links only; the share button gives /s/<code>."""
    post = "https://www.reddit.com/r/Ethiopia/comments/1yud6qb/title/?share_id=yz"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": post})

    with patch.object(link_unwrap.httpx, "AsyncClient", _mock_client(handler)):
        assert await unwrap(REDDIT_SHARE) == post

    resolution = SourceResolver().resolve(post)
    assert resolution.source == SourceEnum.REDDIT_YDL


@pytest.mark.anyio
async def test_r2be_link_leads_to_rutube() -> None:
    """A relative redirect is read against the short link."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            303,
            headers={
                "location": "https://rutube.ru/video/20991362aee9968f6465129dee62c76d/?r=a"
            },
        )

    with patch.object(link_unwrap.httpx, "AsyncClient", _mock_client(handler)):
        assert (
            await unwrap(R2BE)
            == "https://rutube.ru/video/20991362aee9968f6465129dee62c76d/?r=a"
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("url", "target"),
    [
        (GOOGLE_RESULT, "https://www.youtube.com/watch?v=LT9kzvUfvsk"),
        (
            "https://www.google.com/url?sa=t&url=https://www.youtube.com/watch%3Fv%3DhqsP60mzltg&ved=2",
            "https://www.youtube.com/watch?v=hqsP60mzltg",
        ),
        ("https://www.google.com/url?sa=t&url=CAESZgHEIkXXV6nnHxwjwwOWM8CU", None),
    ],
)
async def test_google_result_gives_the_address_it_carries(
    url: str, target: str | None
) -> None:
    """No request at all: the address is in the link."""
    with patch.object(
        link_unwrap.httpx, "AsyncClient", MagicMock(side_effect=AssertionError)
    ):
        assert await unwrap(url) == target


@pytest.mark.anyio
async def test_other_links_are_not_requested() -> None:
    """unwrap() refuses anything but the two known shapes."""
    assert await unwrap("https://example.com/video/preview/1") is None


def _update(text: str) -> Update:
    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=1763900000,
            chat=Chat(id=5, type="private"),
            text=text,
        ),
    )


@pytest.mark.anyio
async def test_message_text_is_replaced_with_the_video_link() -> None:
    """Handlers and the request log see the real video."""
    handler = AsyncMock()
    target = "http://www.youtube.com/watch?v=mztYUsX_3PQ"

    with patch.object(middleware_module, "unwrap", AsyncMock(return_value=target)):
        await LinkUnwrapMiddleware()(handler, _update(YANDEX), {})

    passed = handler.await_args.args[0]
    assert passed.message.text == target


@pytest.mark.anyio
@pytest.mark.parametrize("target", [None, "https://example.com/page"])
async def test_message_is_kept_when_there_is_nothing_to_download(
    target: str | None,
) -> None:
    """No video behind the link or an unknown site: the message is not touched."""
    handler = AsyncMock()

    with patch.object(middleware_module, "unwrap", AsyncMock(return_value=target)):
        await LinkUnwrapMiddleware()(handler, _update(YANDEX), {})

    assert handler.await_args.args[0].message.text == YANDEX


@pytest.mark.anyio
async def test_failure_does_not_block_the_message() -> None:
    """Any error while unwrapping leaves the message as it came."""
    handler = AsyncMock()

    with patch.object(
        middleware_module,
        "unwrap",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await LinkUnwrapMiddleware()(handler, _update(YANDEX), {})

    assert handler.await_args.args[0].message.text == YANDEX


@pytest.mark.anyio
async def test_ordinary_message_costs_nothing() -> None:
    """A normal link is passed on without any request."""
    handler = AsyncMock()
    update = _update("https://youtu.be/mztYUsX_3PQ")

    with patch.object(middleware_module, "unwrap", AsyncMock()) as unwrap_mock:
        await LinkUnwrapMiddleware()(handler, update, {})

    unwrap_mock.assert_not_awaited()
    assert handler.await_args.args[0] is update


@pytest.mark.anyio
async def test_yandex_page_is_asked_through_a_proxy_after_a_timeout() -> None:
    """24-25.11: 10 of 29 links timed out from the server's own address."""
    from curl_cffi.requests.exceptions import Timeout

    page = '"videoUrl":"https:\\/\\/rutube.ru\\/video\\/abc\\/"'
    used: list[str | None] = []

    def session(**kwargs: Any) -> MagicMock:
        used.append(kwargs.get("proxy"))
        made = _yandex_session(page)
        if kwargs.get("proxy") is None:
            made.get = AsyncMock(side_effect=Timeout("slow"))
        return made

    with (
        patch.object(link_unwrap, "AsyncSession", session),
        patch.object(link_unwrap.settings, "proxies_ru", ["socks5://ru"]),
        patch.object(link_unwrap.settings, "proxies", []),
    ):
        assert await unwrap(YANDEX) == "https://rutube.ru/video/abc/"

    # 03.12: through socks5:// curl never reached Yandex, socks5h:// works
    assert used == [None, "socks5h://ru"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("link", "target"),
    [
        (
            "https://l.instagram.com/?u=https%3A%2F%2Fyoutu.be%2F4Qb44mrI0H8%3Fsi%3Dvw&e=AU",
            "https://youtu.be/4Qb44mrI0H8?si=vw",
        ),
        (
            "https://l.facebook.com/l.php?u=https%3A%2F%2Fyoutu.be%2F4Qb44mrI0H8&h=AT",
            "https://youtu.be/4Qb44mrI0H8",
        ),
        (
            "https://vk.ru/away.php?to=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dn-v3Aiybqo0&utf=1",
            "https://www.youtube.com/watch?v=n-v3Aiybqo0",
        ),
    ],
)
async def test_link_opened_inside_an_app_is_read_from_its_address(
    link: str,
    target: str,
) -> None:
    """Prod 22-28.12: such links got «not supported»; nothing is requested."""
    assert wrapped_link(link) == link
    assert await unwrap(link) == target


@pytest.mark.anyio
async def test_away_link_without_an_address_is_kept() -> None:
    """The message goes on as it came."""
    assert await unwrap("https://vk.ru/away.php?to=javascript%3Aalert") is None
    assert wrapped_link("https://vk.ru/away") is None

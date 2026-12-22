"""
Take the first link out of two links glued together.

Some apps paste a link twice without a space between, or two links of one
site end to end: vt.tiktok.com/<code>/https://vt.tiktok.com/<code>/. The bot
saw one long link of an unknown kind and answered «not supported» (7 times
from 6 people on prod on 15-22.12).
"""

import re
from urllib.parse import urlparse

_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
# A link in the value of a parameter (?url=https://...) is not glued
_PARAMETER_MARKS = "=?&%"


def _site(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    return host.removeprefix("www.").removeprefix("m.")


def first_link(url: str) -> str:
    """
    The first of two links of one site glued together, or the link itself.

    :param url: Link from the message.
    :return: The first link when another link of the same site follows it
        straight away, otherwise the link unchanged.
    """
    starts = [found.start() for found in _SCHEME_RE.finditer(url)]
    if len(starts) < 2 or starts[0] != 0:
        return url
    site = _site(url)
    if not site:
        return url
    for start in starts[1:]:
        if url[start - 1] in _PARAMETER_MARKS:
            continue
        if _site(url[start:]) == site:
            return url[:start]
    return url

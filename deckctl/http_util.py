"""Shared bits for outgoing HTTP requests."""

from __future__ import annotations

from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

# Cloudflare refuses urllib's default "Python-urllib/3.x" agent with a 403
# ("error code: 1010"), so every request must identify itself.
USER_AGENT = "deckctl/0.0"


def make_request(url: str) -> Request:
    """A GET request for `url` carrying deckctl's User-Agent."""
    return Request(url, headers={"User-Agent": USER_AGENT})


def loggable_url(url: str) -> str:
    """`url` without the parts that can hold credentials (userinfo, query, fragment)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable url>"
    host = parts.netloc.rpartition("@")[2]
    return parts._replace(netloc=host, query="", fragment="").geturl()


def describe_error(exc: BaseException) -> str:
    """Short description of a failed fetch that never includes the URL.

    Some exceptions quote the URL in their message (http.client.InvalidURL,
    redirect errors), so only known-safe details are added to the type name.
    """
    name = type(exc).__name__
    if isinstance(exc, HTTPError):
        return f"{name} {exc.code}"
    if isinstance(exc, URLError) and isinstance(exc.reason, OSError):
        return f"{name}: {exc.reason}"
    return name

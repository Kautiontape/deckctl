"""Cover-art and Subsonic fetches against a local server that, like Cloudflare,
refuses urllib's default User-Agent. Also checks that failures never log the
Subsonic credential carried in the URL."""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

import pytest
from PIL import Image

from deckctl.http_util import USER_AGENT, describe_error, loggable_url
from deckctl.services.mpris import MprisService, _ArtCache
from deckctl.services.subsonic import SubsonicService

CRED = "u=someuser&s=somesalt&t=sometoken"
SECRETS = ("someuser", "somesalt", "sometoken")


def _png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, "PNG")
    return buf.getvalue()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("User-Agent")))
        if self.server.refuse_all or self.headers.get("User-Agent", "").startswith("Python-urllib"):
            self.send_error(403)
            return
        if "getCoverArt" in self.path:
            body = _png()
        else:
            song = {"id": "1", "starred": "2026-01-01T00:00:00Z"}
            body = json.dumps({"subsonic-response": {"status": "ok", "song": song}}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    srv.seen = []
    srv.refuse_all = False
    srv.base = f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def mpris():
    # Skip __init__: it needs a session bus, and art() only uses the cache.
    svc = MprisService.__new__(MprisService)
    svc._art = _ArtCache()
    return svc


def _assert_no_secrets(caplog):
    # caplog.text is formatted output, so it includes any traceback.
    assert caplog.records
    for secret in SECRETS:
        assert secret not in caplog.text


def test_art_is_fetched_with_our_user_agent(server, mpris):
    img = mpris.art(f"{server.base}/rest/getCoverArt.view?id=1&{CRED}")
    assert img is not None and img.size == (4, 4)
    assert [ua for _, ua in server.seen] == [USER_AGENT]


def test_art_failure_logs_path_and_status_only(server, mpris, caplog):
    server.refuse_all = True
    assert mpris.art(f"{server.base}/rest/getCoverArt.view?id=1&{CRED}") is None
    assert "/rest/getCoverArt.view" in caplog.text
    assert "403" in caplog.text
    _assert_no_secrets(caplog)


def test_art_invalid_url_does_not_leak(mpris, caplog):
    # http.client.InvalidURL quotes the path and query in its message.
    assert mpris.art(f"http://127.0.0.1:9/rest/getCoverArt.view?id=a b&{CRED}") is None
    assert "InvalidURL" in caplog.text
    _assert_no_secrets(caplog)


def test_is_starred_uses_our_user_agent(server):
    assert SubsonicService(server.base, CRED).is_starred("1") is True
    assert [ua for _, ua in server.seen] == [USER_AGENT]


def test_subsonic_failure_does_not_leak(server, caplog):
    caplog.set_level(logging.INFO)
    server.refuse_all = True
    assert SubsonicService(server.base, CRED).is_starred("1") is False
    assert "getSong failed" in caplog.text and "403" in caplog.text
    _assert_no_secrets(caplog)


def test_subsonic_invalid_url_is_handled_and_does_not_leak(caplog):
    svc = SubsonicService("http://127.0.0.1:9", CRED + " x")
    assert svc.is_starred("1") is False
    assert "InvalidURL" in caplog.text
    _assert_no_secrets(caplog)


def test_loggable_url_drops_credentials():
    assert loggable_url(f"https://me:pw@host:8443/rest/x?{CRED}#f") == "https://host:8443/rest/x"
    assert loggable_url("file:///tmp/a.png") == "file:///tmp/a.png"
    assert loggable_url("http://[bad?t=sometoken") == "<unparseable url>"


def test_describe_error_omits_unknown_messages():
    assert describe_error(RuntimeError("https://host/?t=sometoken")) == "RuntimeError"

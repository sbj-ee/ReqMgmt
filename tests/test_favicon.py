"""Tests for the favicon files and links (v1.4.0)."""

import struct

from helpers import drop, make_app


class TestFavicon:
    def setup_method(self):
        self.app = make_app()
        self.client = self.app.test_client()

    def teardown_method(self):
        drop(self.app)

    def test_favicon_ico_route(self):
        resp = self.client.get("/favicon.ico")
        assert resp.status_code == 200
        assert resp.mimetype in ("image/vnd.microsoft.icon", "image/x-icon")
        reserved, kind, count = struct.unpack("<HHH", resp.data[:6])
        assert reserved == 0 and kind == 1 and count >= 1
        widths = [resp.data[6 + 16 * i] or 256 for i in range(count)]
        assert 32 in widths

    def test_static_favicon_svg(self):
        resp = self.client.get("/static/favicon.svg")
        assert resp.status_code == 200
        assert resp.mimetype == "image/svg+xml"
        assert b"<svg" in resp.data

    def test_apple_touch_icon(self):
        resp = self.client.get("/static/apple-touch-icon.png")
        assert resp.status_code == 200
        assert resp.mimetype == "image/png"
        assert resp.data[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", resp.data[16:24])
        assert (width, height) == (180, 180)

    def test_pages_link_favicons(self):
        for path in ("/login", "/api/docs"):
            html = self.client.get(path).get_data(as_text=True)
            assert 'href="/static/favicon.svg"' in html, path
            assert 'href="/favicon.ico"' in html, path
            assert 'href="/static/apple-touch-icon.png"' in html, path

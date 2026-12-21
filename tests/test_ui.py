"""The /ui page: public static files with a strict CSP, and nothing else opened up."""

from __future__ import annotations

import re

import pytest

from app.api.ui import UI_DIR

UI_ASSETS = {
    "/ui": "text/html",
    "/ui/app.js": "text/javascript",
    "/ui/ui.css": "text/css",
}


@pytest.mark.parametrize("path,media", UI_ASSETS.items())
def test_ui_files_need_no_key(anon_client, path, media):
    r = anon_client.get(path)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(media)
    assert r.content == (UI_DIR / {"/ui": "index.html"}.get(path, path.rsplit("/", 1)[1])).read_bytes()


@pytest.mark.parametrize("path", UI_ASSETS)
def test_ui_security_headers(anon_client, path):
    h = anon_client.get(path).headers
    csp = h["content-security-policy"]
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
    assert directives["default-src"] == "'self'"
    assert directives["script-src"] == "'self'"
    assert directives["style-src"] == "'self'"
    assert directives["connect-src"] == "'self'"
    assert directives["frame-ancestors"] == "'none'"
    assert directives["object-src"] == "'none'"
    assert "unsafe" not in csp
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("path", ["/ui/", "/ui/index.html", "/uix", "/ui/app.js.map"])
def test_only_exact_ui_paths_are_public(anon_client, path):
    # Same rule as /docs: anything else needs the key (and then 404s).
    assert anon_client.get(path).status_code == 401


def test_ui_does_not_change_the_api(anon_client):
    # Not in the OpenAPI schema, and API routes still need the key.
    paths = anon_client.get("/openapi.json").json()["paths"]
    assert not any(p.startswith("/ui") for p in paths)
    assert anon_client.get("/appointments").status_code == 401
    assert anon_client.post("/ui").status_code == 405


def test_page_loads_nothing_from_other_sites():
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    css = (UI_DIR / "ui.css").read_text(encoding="utf-8")
    # No inline script/style (the CSP would block them anyway) and no external URLs.
    assert re.findall(r"<script[^>]*>", html) == ['<script src="/ui/app.js" defer>']
    assert "<style" not in html and "style=" not in html
    assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler"
    for text in (html, js, css):
        assert "http://" not in text and "https://" not in text and "//cdn" not in text


def test_key_is_never_persisted():
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    for banned in ("localStorage", "sessionStorage", "document.cookie", "indexedDB", "innerHTML",
                   "location.hash", "location.search", "history.pushState"):
        assert banned not in js, banned
    # The key goes only into the X-API-Key header.
    assert '"X-API-Key": apiKey' in js

"""The minimal web UI: three static files under /ui, no build step.

The page is public like /docs (it holds no data); every call it makes to
/agent/chat and /conversations/{id}/trace still sends the X-API-Key the user
types in, which the page keeps in memory only. Not part of the OpenAPI schema.

Served with a strict CSP (everything from this origin, no inline script or
style), so the page cannot load or send anything to other sites.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import Response

UI_DIR = Path(__file__).resolve().parent.parent / "ui"

# path -> (file, media type). Exact paths only; nothing else under /ui exists.
UI_FILES = {
    "/ui": ("index.html", "text/html; charset=utf-8"),
    "/ui/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/ui/ui.css": ("ui.css", "text/css; charset=utf-8"),
}
UI_PATHS = tuple(UI_FILES)

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cache-Control": "no-cache",
}

ui_router = APIRouter(include_in_schema=False)


def _make_handler(filename: str, media_type: str):
    content = (UI_DIR / filename).read_bytes()  # read once at startup

    def handler() -> Response:
        return Response(content, media_type=media_type, headers=SECURITY_HEADERS)

    return handler


for _path, (_file, _type) in UI_FILES.items():
    ui_router.add_api_route(_path, _make_handler(_file, _type), methods=["GET"])

"""The check that a request to the local service comes from this Mac's own page, not from a website open in the browser."""

from __future__ import annotations

from starlette.requests import HTTPConnection
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# The names this Mac answers to for itself; a website that points its own name at this Mac still sends its own.
LOCAL_NAMES = {"127.0.0.1", "localhost"}
# What a browser says of a request that a page of the service itself, or the user, made (Sec-Fetch-Site).
OWN_REQUESTS = {"same-origin", "none"}
REFUSAL = "DayWright's service answers only its own page on this Mac."


class LocalRequests:
    """Refuse a request sent under another name than this Mac's own, or by the page of another website."""

    def __init__(self, app: ASGIApp) -> None:
        """Guard the service `app`."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass on the service's own requests and its lifespan, and refuse every other request."""
        if scope["type"] == "http" and not self._is_own(HTTPConnection(scope)):
            await PlainTextResponse(REFUSAL, status_code=403)(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    @staticmethod
    def _is_own(connection: HTTPConnection) -> bool:
        """Whether a request names this Mac and, where a page sent it, that page is the service's own. The page itself
        may be opened from anywhere, as the desktop app's start screen does; only the API is refused then."""
        host = connection.headers.get("host", "")
        origin = connection.headers.get("origin")
        return (host.rsplit(":", 1)[0] in LOCAL_NAMES
                and (origin is None or origin == f"http://{host}")
                and (not connection.url.path.startswith("/api/")
                     or connection.headers.get("sec-fetch-site", "none") in OWN_REQUESTS))

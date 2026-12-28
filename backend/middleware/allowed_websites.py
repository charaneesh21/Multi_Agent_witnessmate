"""backend/middleware/allowed_websites.py
Refuses API requests sent by other websites.

A browser adds an "Origin" header that says which website a request comes from.
CORS headers alone only stop that website from READING the answer: the request
itself would still run. So we refuse it here, before anything runs.

This guards people who use a browser. Programs such as curl can send any header
they like, so every private route still needs a login token.
"""

from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse


class AllowedWebsitesMiddleware:
    def __init__(self, app, allowed_origins: list[str]) -> None:
        self._app = app
        self._allowed = set(allowed_origins)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api") and self._refuse(scope):
            response = JSONResponse(
                {"detail": "This website is not allowed to use the API."}, status_code=403
            )
            await response(scope, receive, send)
        else:
            await self._app(scope, receive, send)

    def _refuse(self, scope) -> bool:
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin is None or origin in self._allowed:
            return False
        # Our own pages: the website's name is the same as the server's name
        return urlsplit(origin).netloc != headers.get("host")

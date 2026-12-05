"""HTTP для необязательных внешних интеграций с безопасной диагностикой."""

import json
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .base import LIMITER, ssl_context


class SourceUnavailable(RuntimeError):
    def __init__(self, status, code=None):
        super().__init__(status)
        self.status = status
        self.code = code or status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Токен может передаваться и заголовком, и строкой запроса.
        raise SourceUnavailable("blocked_access", "unexpected_redirect")


def request_json(url, *, payload=None, headers=None, timeout=15):
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode()
        if payload is not None
        else None,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            **(headers or {}),
        },
    )
    LIMITER.wait(request.host)
    try:
        opener = build_opener(HTTPSHandler(context=ssl_context()), NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(4_000_001)
    except HTTPError as exc:
        status = {
            401: "blocked_credentials",
            402: "blocked_plan",
            403: "blocked_access",
        }.get(exc.code, "degraded")
        exc.close()
        raise SourceUnavailable(status, f"http_{exc.code}") from None
    except (OSError, URLError):
        raise SourceUnavailable("degraded", "network_error") from None
    if len(raw) > 4_000_000:
        raise SourceUnavailable("degraded", "oversized_response")
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise SourceUnavailable("degraded", "invalid_json") from None

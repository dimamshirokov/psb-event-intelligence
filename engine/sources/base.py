from __future__ import annotations

import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.error import HTTPError, URLError

from ..models import Document
from ..store import Store

# Часть госсайтов и СМИ отвечает 403 на «ботовый» User-Agent, поэтому используем обычный браузерный.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


class Source:
    """Коннектор: fetch() отдаёт новые документы; курсор хранится в store.source_state."""

    name = "base"

    def fetch(self, store: Store) -> list[Document]:
        raise NotImplementedError


class RateLimiter:
    """Не чаще одного запроса в `interval` секунд на хост (вежливость к госсайтам)."""

    def __init__(self, interval: float = 1.0) -> None:
        self.interval = interval
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._last.get(host, 0) + self.interval)
            self._last[host] = scheduled
        if scheduled > now:
            time.sleep(scheduled - now)


LIMITER = RateLimiter(1.0)
_ROOTS_PEM = Path(__file__).resolve().parents[2] / "data" / "cache" / "macos-system-roots.pem"
_CTX: dict[str | None, ssl.SSLContext] = {}


def _system_cafile() -> str | None:
    """Python с python.org на macOS приходит без хранилища корневых сертификатов
    (нужен «Install Certificates.command»/certifi). Чтобы остаться на stdlib, берём
    корневые сертификаты из системного хранилища macOS — то же доверие, что у curl и Safari."""
    if os.environ.get("SSL_CERT_FILE"):
        return os.environ["SSL_CERT_FILE"]
    paths = ssl.get_default_verify_paths()
    has_store = any(p and os.path.exists(p) for p in (paths.cafile, paths.openssl_cafile)) or (
        paths.openssl_capath and os.path.isdir(paths.openssl_capath) and os.listdir(paths.openssl_capath))
    if has_store or sys.platform != "darwin":
        return None
    if not _ROOTS_PEM.exists():
        pem = subprocess.run(
            ["security", "find-certificate", "-a", "-p", "/System/Library/Keychains/SystemRootCertificates.keychain"],
            capture_output=True, check=True,
        ).stdout
        _ROOTS_PEM.parent.mkdir(parents=True, exist_ok=True)
        _ROOTS_PEM.write_bytes(pem)
    return str(_ROOTS_PEM)


def ssl_context(cafile: str | None = None) -> ssl.SSLContext:
    """Проверяющий TLS-контекст: системные корни + (необязательно) дополнительный CA-файл."""
    if cafile not in _CTX:
        ctx = ssl.create_default_context(cafile=_system_cafile())
        if cafile:
            ctx.load_verify_locations(cafile=cafile)
        _CTX[cafile] = ctx
    return _CTX[cafile]


def http_request(
    url: str,
    data: dict | None = None,
    headers: dict | None = None,
    timeout: int = 30,
    retries: int = 2,
    cafile: str | None = None,
    limiter: RateLimiter | None = LIMITER,
) -> bytes:
    """GET (или POST формы, если передан data). Повторяет при сетевых ошибках и 5xx/429."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Language": "ru-RU,ru;q=0.9"}
    if data is not None:
        hdrs["X-Requested-With"] = "XMLHttpRequest"
    hdrs.update(headers or {})
    ctx = ssl_context(cafile)
    host = urllib.parse.urlparse(url).netloc
    for attempt in range(retries + 1):
        if limiter:
            limiter.wait(host)
        req = urllib.request.Request(url, data=body, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return r.read()
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == retries:
                raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt == retries:
                raise
        time.sleep(2 ** (attempt + 1))
    raise RuntimeError("unreachable")


def http_get(url: str, timeout: int = 30) -> bytes:
    return http_request(url, timeout=timeout)

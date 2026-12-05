"""Public feeds configured from the workbench, with a restricted network transport."""
from __future__ import annotations

import ipaddress
import re
import socket
import time
from datetime import datetime
from html.parser import HTMLParser
from http.client import HTTPConnection
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

from ..models import Document
from .base import LIMITER, Source, ssl_context
from .news_window import in_news_window, news_window
from .rss import parse_rss
from .tavily import publication

AGENT = "PSB-Event-Intelligence"
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", re.I)
MAX_BYTES = 2_000_000


def host(value):
    name = value.strip().rstrip(".").lower().encode("idna").decode()
    if not HOST.fullmatch(name) or name.endswith((".local", ".internal", ".localhost", ".test")):
        raise ValueError("Укажите публичный домен, например example.ru")
    return name


def parsed_url(value):
    if not isinstance(value, str) or not value or len(value) > 1000 or any(ord(c) < 33 for c in value) or "\\" in value:
        raise ValueError("Укажите корректный публичный URL")
    url = urlsplit(value)
    try:
        if url.scheme not in {"http", "https"} or url.username is not None or not url.hostname:
            raise ValueError
        if url.port not in {None, 443 if url.scheme == "https" else 80}:
            raise ValueError
        return url, host(url.hostname)
    except ValueError as exc:
        raise ValueError("Разрешены публичные HTTP(S) URL на стандартных портах") from exc


def public_addresses(name, port):
    addresses = {route[4][0] for route in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)}
    if not addresses or any(
        not ipaddress.ip_address(a).is_global or ipaddress.ip_address(a).is_multicast
        or getattr(ipaddress.ip_address(a), "ipv4_mapped", None) is not None
        or getattr(ipaddress.ip_address(a), "sixtofour", None) is not None
        or getattr(ipaddress.ip_address(a), "teredo", None) is not None
        or ipaddress.ip_address(a) in ipaddress.ip_network("64:ff9b::/96")
        for a in addresses
    ):
        raise ValueError("Домен указывает на запрещённый сетевой адрес")
    return sorted(addresses, key=lambda a: (":" in a, a))


class PinnedConnection(HTTPConnection):
    def __init__(self, domain, port, ip, tls, timeout):
        super().__init__(domain, port, timeout=timeout)
        self.ip, self.tls = ip, tls

    def connect(self):
        raw = socket.create_connection((self.ip, self.port), self.timeout)
        try:
            self.sock = ssl_context().wrap_socket(raw, server_hostname=self.host) if self.tls else raw
        except BaseException:
            raw.close()
            raise


class PublicReader:
    def __init__(self, domains, timeout=22):
        self.domains = frozenset(domains)
        self.deadline = time.monotonic() + timeout
        self.policies = {}

    def request(self, domain, port, ips, tls, path):
        # Retry only on already validated IPs. The TLS name remains the configured domain.
        last_error = None
        for ip in (ips + ips[:1])[:2]:
            LIMITER.wait(domain)
            budget = self.deadline - time.monotonic()
            if budget <= 0:
                raise ValueError("Истекло время проверки источника")
            conn = PinnedConnection(domain, port, ip, tls, min(5, budget))
            try:
                conn.request("GET", path, headers={"User-Agent": AGENT, "Accept-Encoding": "identity"})
                return conn, conn.getresponse()
            except OSError as exc:
                last_error = exc
                conn.close()
        raise last_error

    def read(self, address, *, robots=True):
        for _ in range(4):
            url, domain = parsed_url(address)
            if domain not in self.domains:
                raise ValueError("Переход ведёт за пределы разрешённого домена")
            tls = url.scheme == "https"
            port = 443 if tls else 80
            ips = public_addresses(domain, port)
            if robots:
                origin = f"{url.scheme}://{domain}"
                if origin not in self.policies:
                    status, _, _, raw = self.read(origin + "/robots.txt", robots=False)
                    policy = RobotFileParser()
                    if status == 200:
                        policy.parse(raw.decode(errors="replace").splitlines())
                    elif status in {404, 410}:
                        policy.parse([])
                    else:
                        raise ValueError(f"Доступ запрещён или robots.txt недоступен (HTTP {status})")
                    self.policies[origin] = policy
                if not self.policies[origin].can_fetch(AGENT, address):
                    raise ValueError("Путь закрыт правилами robots.txt")
            path = (url.path or "/") + ("?" + url.query if url.query else "")
            conn, res = self.request(domain, port, ips, tls, path)
            try:
                if res.status in {301, 302, 303, 307, 308} and res.getheader("Location"):
                    target = urljoin(address, res.getheader("Location"))
                    if tls and urlsplit(target).scheme != "https":
                        raise ValueError("Переход с HTTPS на HTTP запрещён")
                    address = target
                    continue
                mime = (res.getheader("Content-Type") or "").split(";")[0].lower()
                if res.status != 200:
                    return res.status, address, mime, b""
                if mime not in {"text/html", "application/xhtml+xml", "text/plain", "application/xml",
                                "text/xml", "application/rss+xml", "application/atom+xml", ""}:
                    raise ValueError("Источник вернул неподдерживаемый тип содержимого")
                chunks = bytearray()
                while len(chunks) <= MAX_BYTES:
                    budget = self.deadline - time.monotonic()
                    if budget <= 0:
                        raise ValueError("Истекло время чтения источника")
                    chunk = res.read1(65536)
                    if not chunk:
                        return res.status, address, mime, bytes(chunks)
                    chunks.extend(chunk)
                raise ValueError("Ответ источника превышает 2 МБ")
            finally:
                conn.close()
        raise ValueError("Слишком много перенаправлений")


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.feeds = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not attrs.get("href"):
            return
        if tag == "a":
            self.links.append(attrs["href"])
        if tag == "link" and attrs.get("type") in {"application/rss+xml", "application/atom+xml"}:
            self.feeds.append(attrs["href"])


def feed_docs(raw, name):
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", raw.replace(b"\x00", b""), re.I):
        raise ValueError("XML с DTD и объявлениями сущностей запрещён")
    root = ElementTree.fromstring(raw)
    kind = root.tag.rsplit("}", 1)[-1].lower()
    if kind in {"rss", "rdf"}:
        return parse_rss(raw, name)
    if kind != "feed":
        raise ValueError("Ответ не является лентой RSS или Atom")
    ns = "{http://www.w3.org/2005/Atom}"
    docs = []
    for item in root.findall(ns + "entry"):
        date = item.findtext(ns + "published") or item.findtext(ns + "updated")
        link = next((el.get("href") for el in item.findall(ns + "link")
                     if el.get("rel", "alternate") == "alternate"), None)
        if not link:
            continue
        try:
            date = datetime.fromisoformat(date or "").isoformat()
        except ValueError:
            date = None
        body = item.findtext(ns + "content") or item.findtext(ns + "summary") or ""
        docs.append(Document(name, "news", item.findtext(ns + "title", ""), re.sub(r"<[^>]*>", " ", body),
                             link, date or "", {"publication_date_unknown": not date}))
    return docs


class PublicSource(Source):
    def __init__(self, spec):
        self.spec = spec
        self.name = spec["name"]
        self.interval = spec["interval_seconds"]

    def inspect(self, limit):
        cfg = self.spec
        reader = PublicReader(cfg["domains"])
        status, origin, mime, raw = reader.read(cfg["url"])
        if status != 200:
            raise ValueError(f"Источник ответил HTTP {status}")
        start, end = news_window(cfg["window_days"])
        if cfg["kind"] == "rss" or (cfg["kind"] == "auto" and ("xml" in mime or raw.lstrip().startswith((b"<?xml", b"<rss", b"<feed")))):
            docs = feed_docs(raw, self.name)
            checked = []
            for doc in docs:
                try:
                    url, domain = parsed_url(urljoin(origin, doc.url))
                except ValueError:
                    continue
                if domain in reader.domains and doc.title:
                    doc.url = url.geturl()
                    checked.append(doc)
            return "rss", status, checked[:limit] if limit else [
                d for d in checked if not d.meta.get("publication_date_unknown") and in_news_window(d.published_at, start, end)
            ][:cfg["per_poll"]]
        parser = Links()
        parser.feed(raw.decode("utf-8", errors="replace"))
        if cfg["kind"] == "auto" and parser.feeds:
            feed_url = urljoin(origin, parser.feeds[0])
            _, domain = parsed_url(feed_url)
            if domain in reader.domains:
                return PublicSource({**cfg, "kind": "rss", "url": feed_url}).inspect(limit)
        docs, seen = [], set()
        for link in parser.links:
            target = urljoin(origin, link)
            try:
                url, domain = parsed_url(target)
            except ValueError:
                continue
            if domain not in reader.domains or not url.path.startswith(cfg["path_prefix"]):
                continue
            target = url._replace(fragment="").geturl()
            if target == origin or target in seen:
                continue
            seen.add(target)
            if len(seen) > min(10, (limit or cfg["per_poll"]) * 2):
                break
            try:
                code, target, _, html = reader.read(target)
                article = publication(target, html.decode("utf-8", errors="replace")) if code == 200 else None
            except (OSError, ValueError):
                continue
            if article:
                title, body, date, engine = article
                if limit or in_news_window(date, start, end):
                    docs.append(Document(self.name, "news", title, body, target, date,
                                         {"content_scope": "article", "fulltext_engine": engine}))
                if len(docs) >= (limit or cfg["per_poll"]):
                    break
        return "niche_html", status, docs

    def fetch(self, store):
        return self.inspect(None)[2]

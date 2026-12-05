"""Bounded HTML source for public, individually dated publisher pages."""

import re
import time
from pathlib import Path
from datetime import date
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from ..models import Document
from ..oss import fulltext, newsworker_listing
from .base import Source, USER_AGENT
from .integration import SourceUnavailable
from .news_window import news_window
from .press import PressPage, date_iso
from .tavily import PageDate, canonical_url, read_publisher


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (href := dict(attrs).get("href")):
            self.urls.append(href)


class ArticleDate(PageDate):
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attrs = dict(attrs)
        if tag == "time" and "article__date" in attrs.get("class", "").split():
            self.value = self.value or attrs.get("datetime")


class NicheSource(Source):
    def __init__(self, spec, window_days=30, fetch=read_publisher, clock=time.time):
        self.name = spec["name"]
        self.spec = spec
        self.window_days = window_days
        self.fetch_page = fetch
        self.clock = clock
        host = urlsplit(spec["url"]).hostname.removeprefix("www.")
        self.hosts = {host, "www." + host}
        # Без article_path (режим newsworker) карточкой считается любая страница того же сайта, кроме списка.
        self.path = re.compile(spec.get("article_path") or r"/.+")
        self.listing_mode = spec.get("listing", "auto")      # auto | newsworker | links
        self.fulltext_mode = spec.get("fulltext", "auto")    # auto | trafilatura | selectors
        self.keep_query = tuple(spec.get("keep_query", ()))
        cafile = spec.get("cafile")
        self.fetch_options = {"keep_query": self.keep_query,
                              **({"cafile": str(Path(__file__).resolve().parents[2] / cafile)} if cafile else {})}

    def _robots(self, previous, now):
        cached = previous.get("robots", {})
        if cached.get("until", 0) > now:
            return cached
        try:
            _, text = self.fetch_page(urljoin(self.spec["url"], "/robots.txt"), self.hosts,
                                      content_types=("text/plain",), **self.fetch_options)
        except HTTPError as exc:
            if exc.code != 404:
                raise SourceUnavailable("blocked_access" if exc.code in (401, 403) else "degraded",
                                        f"robots_http_{exc.code}") from None
            text = ""
        return {"until": now + 86_400, "text": text}

    def _selectors(self, url, page):
        """Прежний специализированный разбор по CSS-классам из config/sources.yaml (fallback)."""
        if not self.spec.get("body"):
            return None
        reader = PressPage(None, {"title": "h1", "text": self.spec["body"],
                                  "date": self.spec.get("date", "article__date")})
        reader.feed(page)
        rows = list(reader.normalized())
        titles = [r["title"] for r in rows if r.get("title")]
        text = "\n".join(" ".join(line.split()) for r in reader.cards
                         for line in "".join(r.get("text", [])).splitlines() if line.strip())[:12_000]
        metadata = ArticleDate()
        metadata.feed(page)
        published = (metadata.value or "")[:10]
        if not published:
            dates = {date_iso(r["date"]) for r in rows if r.get("date")}
            dates.discard(None)
            published = next(iter(dates)) if len(dates) == 1 else ""
        if len(titles) != 1 or len(text) < 120:
            return None
        return {"title": titles[0], "text": text, "published_at": published or None, "engine": "selectors"}

    def _article(self, url, page, hint=None):
        hint = hint or {}
        result = None
        if self.fulltext_mode in ("auto", "trafilatura") and fulltext.available():
            result = fulltext.extract(page, url)
        if result is None and self.fulltext_mode != "trafilatura":
            result = self._selectors(url, page)
        if result is None:
            raise ValueError("missing article title or text")
        title = result["title"] or ""
        listed = hint.get("title") or ""
        # Общий <title> сайта («Новости») или название сайта — заменить заголовком карточки из списка.
        if listed and (len(title) < 15 or title == result.get("sitename")) and re.search(r"[А-Яа-яA-Za-z]{4,}", listed) \
                and not re.fullmatch(r"[\d\s,.:]*[А-Яа-я]+[\d\s,.:]*[А-Яа-я]*", listed):
            title = listed
        # Дата публикации — со страницы статьи, иначе из датированного списка; дата загрузки не используется.
        published = result.get("published_at") or hint.get("published_at") or ""
        basis = "article_page" if result.get("published_at") else ("listing" if published else None)
        if not title or not published:
            raise ValueError("missing article title or publication date")
        date.fromisoformat(published)
        meta = {"content_scope": "article", "origin_url": url, "source_region": self.spec["region"],
                "source_niche": self.spec["niche"], "expected_events": self.spec["expected_events"],
                "fulltext_engine": result["engine"], "date_basis": basis, "fulltext_status": "complete",
                "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.clock()))}
        if result["engine"] == "trafilatura":
            meta["fulltext_version"] = result["version"]
        for key in ("listing_engine", "external_id"):
            if hint.get(key):
                meta[key] = hint[key]
        if hint.get("published_at") and result.get("published_at") and hint["published_at"] != result["published_at"]:
            meta["listing_date"] = hint["published_at"]  # расхождение сохраняется для проверки дрейфа
        return Document(self.name, "company_press", title, result["text"], url, published, meta)

    def _listing(self, previous, policy):
        """Кандидаты карточек {url: подсказка} и заголовки кеша. newsworker — основной разбор списка,
        поиск ссылок по article_path — fallback (библиотека не установлена, выключена или ничего не нашла)."""
        headers = previous.get("listing_headers", {})
        conditional = {key: headers[source] for key, source in (("If-None-Match", "ETag"),
                                                               ("If-Modified-Since", "Last-Modified")) if source in headers}
        updated = {}
        try:
            origin, listing = self.fetch_page(self.spec["url"], self.hosts, conditional=conditional,
                                              response_cache=updated, allow=lambda url: policy.can_fetch(USER_AGENT, url),
                                              **self.fetch_options)
        except HTTPError as exc:
            if exc.code != 304 or not previous.get("listing_urls"):
                raise
            exc.close()
            return previous.get("listing_hints") or dict.fromkeys(previous["listing_urls"], None), headers, \
                previous.get("newsworker")
        listing_path = urlsplit(origin).path

        def accept(value):
            try:
                url = canonical_url(urljoin(origin, value), self.hosts, self.keep_query)
            except ValueError:
                return None
            path = urlsplit(url).path
            if (path == listing_path and not urlsplit(url).query) or not self.path.fullmatch(path) or not policy.can_fetch(USER_AGENT, url):
                return None
            return url

        discovery = previous.get("newsworker")
        urls = {}
        if self.listing_mode in ("auto", "newsworker") and newsworker_listing.available():
            try:
                items, info = newsworker_listing.listing(origin, listing, (discovery or {}).get("patterns"))
            except Exception as exc:  # noqa: BLE001 - сбой библиотеки не останавливает источник
                items, info = [], {"engine": "newsworker", "error": type(exc).__name__}
            for item in items:
                if url := accept(item["url"]):
                    urls[url] = {"title": item["title"], "published_at": item["published_at"],
                                 "external_id": item["external_id"], "listing_engine": "newsworker"}
            discovery = {**info, "accepted": len(urls),
                         "drift_count": (discovery or {}).get("drift_count", 0) + int(bool(info.get("drift")))}
        if not urls and self.listing_mode != "newsworker":
            reader = Links()
            reader.feed(listing)
            for value in reader.urls:
                if url := accept(value):
                    urls[url] = {"listing_engine": "links"}
        return urls, updated, discovery

    def fetch(self, store):
        previous = store.get_state(self.name)
        now = self.clock()
        robots = self._robots(previous, now)
        policy = RobotFileParser()
        policy.parse(robots["text"].splitlines())
        if not policy.can_fetch(USER_AGENT, self.spec["url"]):
            raise SourceUnavailable("blocked_access", "robots_disallow")
        hints, headers, discovery = self._listing(previous, policy)
        start, end = news_window(self.window_days)
        skipped_by_listing_date = 0
        # Датированный список (newsworker): старые карточки вне окна не загружаются, новые — первыми.
        urls = sorted(hints, key=lambda u: (hints[u] or {}).get("published_at") or "", reverse=True)
        dated = [u for u in urls if (hints[u] or {}).get("published_at")]
        if dated:
            fresh = [u for u in urls if not (hints[u] or {}).get("published_at")
                     or start <= date.fromisoformat(hints[u]["published_at"]) <= end]
            skipped_by_listing_date = len(urls) - len(fresh)
            urls = fresh
        if not hints:
            raise SourceUnavailable("degraded", "no_listing_links")
        seen = previous.get("seen", {})
        docs, attempts, failures = [], 0, 0
        for url in urls:
            if not policy.can_fetch(USER_AGENT, url):
                continue
            if seen.get(url, 0) > now:
                continue
            if attempts >= self.spec["per_poll"]:
                break
            attempts += 1
            try:
                final_url, html = self.fetch_page(url, self.hosts, allow=lambda target: policy.can_fetch(USER_AGENT, target)
                                                  and self.path.fullmatch(urlsplit(target).path), **self.fetch_options)
                if not self.path.fullmatch(urlsplit(final_url).path) or not policy.can_fetch(USER_AGENT, final_url):
                    raise ValueError("article path changed")
                doc = self._article(final_url, html, hints.get(url))
                if start <= date.fromisoformat(doc.published_at) <= end:
                    docs.append(doc)
                seen[url] = now + 86_400
            except (OSError, ValueError):
                failures += 1
                seen[url] = now + 3_600
        store.set_state(self.name, {"robots": robots, "listing_headers": headers, "listing_urls": list(hints),
                                   "listing_hints": hints, "newsworker": discovery,
                                   "seen": {url: seen[url] for url in hints if seen.get(url, 0) > now},
                                   "links": len(hints), "skipped_by_listing_date": skipped_by_listing_date,
                                   "checked": attempts, "failures": failures,
                                   **({"status": "degraded", "error": "article_unavailable"} if attempts and attempts == failures else {})})
        return docs

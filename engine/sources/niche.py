"""Bounded HTML source for public, individually dated publisher pages."""

import re
import time
from datetime import date
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from ..models import Document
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
        self.path = re.compile(spec["article_path"])

    def _robots(self, previous, now):
        cached = previous.get("robots", {})
        if cached.get("until", 0) > now:
            return cached
        try:
            _, text = self.fetch_page(urljoin(self.spec["url"], "/robots.txt"), self.hosts,
                                      content_types=("text/plain",))
        except HTTPError as exc:
            if exc.code != 404:
                raise SourceUnavailable("blocked_access" if exc.code in (401, 403) else "degraded",
                                        f"robots_http_{exc.code}") from None
            text = ""
        return {"until": now + 86_400, "text": text}

    def _article(self, url, page):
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
        if len(titles) != 1 or len(text) < 120 or not published:
            raise ValueError("missing article title, text, or publication date")
        date.fromisoformat(published)
        return Document(self.name, "company_press", titles[0], text, url, published,
                        {"content_scope": "article", "origin_url": url, "source_region": self.spec["region"],
                         "source_niche": self.spec["niche"], "expected_events": self.spec["expected_events"]})

    def _listing(self, previous, policy):
        headers = previous.get("listing_headers", {})
        conditional = {key: headers[source] for key, source in (("If-None-Match", "ETag"),
                                                               ("If-Modified-Since", "Last-Modified")) if source in headers}
        updated = {}
        try:
            origin, listing = self.fetch_page(self.spec["url"], self.hosts, conditional=conditional,
                                              response_cache=updated, allow=lambda url: policy.can_fetch(USER_AGENT, url))
        except HTTPError as exc:
            if exc.code != 304 or not previous.get("listing_urls"):
                raise
            exc.close()
            return previous["listing_urls"], headers
        reader = Links()
        reader.feed(listing)
        urls = {}
        for value in reader.urls:
            try:
                url = canonical_url(urljoin(origin, value), self.hosts)
            except ValueError:
                continue
            if self.path.fullmatch(urlsplit(url).path) and policy.can_fetch(USER_AGENT, url):
                urls[url] = None
        return list(urls), updated

    def fetch(self, store):
        previous = store.get_state(self.name)
        now = self.clock()
        robots = self._robots(previous, now)
        policy = RobotFileParser()
        policy.parse(robots["text"].splitlines())
        if not policy.can_fetch(USER_AGENT, self.spec["url"]):
            raise SourceUnavailable("blocked_access", "robots_disallow")
        urls, headers = self._listing(previous, policy)
        if not urls:
            raise SourceUnavailable("degraded", "no_listing_links")
        seen = previous.get("seen", {})
        start, end = news_window(self.window_days)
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
                                                  and self.path.fullmatch(urlsplit(target).path))
                if not self.path.fullmatch(urlsplit(final_url).path) or not policy.can_fetch(USER_AGENT, final_url):
                    raise ValueError("article path changed")
                doc = self._article(final_url, html)
                if start <= date.fromisoformat(doc.published_at) <= end:
                    docs.append(doc)
                seen[url] = now + 86_400
            except (OSError, ValueError):
                failures += 1
                seen[url] = now + 3_600
        store.set_state(self.name, {"robots": robots, "listing_headers": headers, "listing_urls": urls,
                                   "seen": {url: seen[url] for url in urls if seen.get(url, 0) > now},
                                   "links": len(urls), "checked": attempts, "failures": failures,
                                   **({"status": "degraded", "error": "article_unavailable"} if attempts and attempts == failures else {})})
        return docs

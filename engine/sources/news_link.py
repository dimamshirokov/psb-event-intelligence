"""Load a single article from a publisher supported by the manual check."""

import re
from datetime import datetime
from urllib.parse import urlsplit

from engine.models import Document
from engine.sources.press import PressPage, date_iso
from engine.sources.tavily import PageDate, publication, read_publisher

RBC_HOSTS = frozenset({"rbc.ru", "www.rbc.ru", "perm.rbc.ru"})
MSP_HOSTS = frozenset({"corpmsp.ru", "www.corpmsp.ru"})
RBC_PATH = re.compile(r"/(?:[a-z0-9_-]+/)?(?:rbcfreenews/|freenews/|\d{2}/\d{2}/\d{4}/)[a-f0-9]{24}/?")
MSP_PATH = re.compile(r"/about/press/news/[a-z0-9_-]+/[a-z0-9_-]+/?")
PUBLISHERS = (
    (RBC_HOSTS, RBC_PATH, "rbc", "news", "article"),
    (MSP_HOSTS, MSP_PATH, "corpmsp", "company_press", "text-news"),
)


class NewsLinkError(ValueError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _article_fields(url, html, body_selector):
    selectors = {"title": "h1", "text": body_selector}
    if body_selector == "text-news":
        selectors["date"] = "page-head__text"
    parser = PressPage(None, selectors)
    parser.feed(html)
    title = next((row["title"] for row in parser.normalized() if row.get("title")), "")
    paragraphs = (
        " ".join(line.split())
        for card in parser.cards
        for line in "".join(card.get("text", [])).splitlines()
    )
    text = "\n".join(line for line in paragraphs if line and line != title)[:12_000]
    date_parser = PageDate()
    date_parser.feed(html)
    published = date_parser.value
    if not published and "date" in selectors:
        published = next((day for row in parser.normalized() if (day := date_iso(row.get("date", "")))), None)
    if title and len(text) >= 120 and published:
        datetime.fromisoformat(published)
        return title, text, published, "selectors"
    return publication(url, html)


def read_news_link(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 1200:
        raise NewsLinkError("Вставьте ссылку на статью РБК или Корпорации МСП", 400)
    value = value.strip()
    try:
        parsed = urlsplit(value)
        site = next(
            (p for p in PUBLISHERS if parsed.hostname in p[0] and p[1].fullmatch(parsed.path)),
            None,
        )
        if (site is None or parsed.scheme != "https" or parsed.port not in (443, None)
                or parsed.username is not None or parsed.password is not None):
            raise ValueError
    except ValueError as exc:
        raise NewsLinkError("Нужна HTTPS-ссылка на статью РБК или Корпорации МСП", 400) from exc
    hosts, article_path, source, source_type, selector = site
    try:
        url, html = read_publisher(value, hosts, allow=lambda target: bool(article_path.fullmatch(urlsplit(target).path)))
    except (OSError, ValueError, LookupError) as exc:
        raise NewsLinkError("Статья сейчас недоступна на сайте источника", 502) from exc
    try:
        fields = _article_fields(url, html, selector)
    except ValueError:
        fields = None
    if not fields:
        raise NewsLinkError("На странице не удалось найти текст статьи и дату публикации", 422)
    title, text, published_at, parser = fields
    return Document(
        source=source, source_type=source_type, title=title[:300], text=text, url=url,
        published_at=published_at, meta={"content_scope": "article", "fulltext_engine": parser, "origin_url": url},
    )


def article_summary(doc):
    return {"title": doc.title, "source": doc.source, "url": doc.url, "published_at": doc.published_at}

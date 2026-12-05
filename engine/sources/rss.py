"""RSS-лента СМИ (РБК, РИА Новости, Интерфакс...). Только stdlib: urllib + ElementTree."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from ..models import Document, now_iso
from ..oss import fulltext
from ..store import Store
from .base import Source, http_get
from .news_window import in_news_window, news_window
from .press import PressPage
from .tavily import read_publisher

_TAG_RE = re.compile(r"<[^>]+>")
ARTICLE_FEEDS = {
    "agroinvestor": ("agroinvestor.ru", "article__body"),
    "cnews": ("cnews.ru", "news_container"),
}


def _same_title(expected: str, found: str) -> bool:
    return bool(found) and " ".join(expected.casefold().split()) in " ".join(found.casefold().split())


def read_article(doc):
    """(origin, text, engine) полного текста короткой RSS-записи или None.

    Страница загружается один раз; основной разбор — Trafilatura, при неуспехе — прежний разбор по
    CSS-классу издателя. Текст принимается, только если заголовок страницы совпадает с записью ленты."""
    domain, selector = ARTICLE_FEEDS[doc.source]
    hosts = {domain, "www." + domain}
    if not urlsplit(doc.url).path.strip("/"):
        return None
    origin, html = read_publisher(doc.url, hosts)
    minimum = max(160, 2 * len(doc.text))
    extracted = fulltext.extract(html, origin)
    if extracted and _same_title(doc.title, extracted["title"]) and len(extracted["text"]) >= minimum:
        return origin, extracted["text"], "trafilatura"
    parser = PressPage(None, {"title": "h1", "text": selector})
    parser.feed(html)
    cells = list(parser.normalized())
    title = " ".join(row["title"] for row in cells if row.get("title"))
    if not _same_title(doc.title, title):
        return None
    # Сохраняем границы абзацев, чтобы подпись к фото не склеивалась с началом события.
    blocks = (line for row in parser.cards for line in "".join(row.get("text", [])).splitlines())
    text = "\n".join(" ".join(line.split()) for line in blocks if line.strip())[:12_000]
    return (origin, text, "selectors") if len(text) >= minimum else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_rss(raw: bytes, source: str) -> list[Document]:
    # у части лент (retail.ru, new-retail.ru) RSS в пространстве имён по умолчанию — сравниваем локальные имена
    root = ET.fromstring(raw)
    docs = []
    for item in (el for el in root.iter() if _local(el.tag) == "item"):
        def get(tag: str) -> str:
            el = next((c for c in item if _local(c.tag) == tag), None)
            return (el.text or "").strip() if el is not None else ""

        # полный текст: <rbc_news:full-text>, <yandex:full-text>; иначе — <description>
        full = next((el.text for el in item if el.tag.endswith("full-text") and el.text), "")
        text = html.unescape(_TAG_RE.sub(" ", full or get("description")))
        meta = {}
        origin = next((el for el in item if _local(el.tag) == "source"), None)
        if origin is not None and origin.get("url"):
            meta["origin_url"] = origin.get("url")
        try:
            published = parsedate_to_datetime(get("pubDate")).isoformat()
        except (TypeError, ValueError):
            published = now_iso()
            meta["publication_date_unknown"] = True
        docs.append(Document(source=source, source_type="news", title=html.unescape(get("title")),
                             text=" ".join(text.split()), url=get("link"), published_at=published, meta=meta))
    return docs


class RssSource(Source):
    def __init__(self, name: str, url: str, limit: int | None = None, window_days: int = 30) -> None:
        self.name = name
        self.url = url
        self.limit = limit
        self.window_days = window_days

    def fetch(self, store: Store) -> list[Document]:
        # повторные элементы ленты отсекает store.add_document по хэшу документа
        start, end = news_window(self.window_days)
        docs = parse_rss(http_get(self.url), self.name)
        return [doc for doc in docs if not doc.meta.get("publication_date_unknown")
                and in_news_window(doc.published_at, start, end)][:self.limit]

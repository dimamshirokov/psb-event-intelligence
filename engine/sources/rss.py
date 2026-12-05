"""RSS-лента СМИ (РБК, РИА Новости, Интерфакс...). Только stdlib: urllib + ElementTree."""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from ..models import Document, now_iso
from ..store import Store
from .base import Source, http_get

_TAG_RE = re.compile(r"<[^>]+>")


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
    def __init__(self, name: str, url: str, limit: int | None = None) -> None:
        self.name = name
        self.url = url
        self.limit = limit

    def fetch(self, store: Store) -> list[Document]:
        # повторные элементы ленты отсекает store.add_document по хэшу документа
        return parse_rss(http_get(self.url), self.name)[:self.limit]

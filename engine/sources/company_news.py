"""Адресный поиск в открытом редакционном архиве РБК."""

import html
import json
import re
import time
from urllib.parse import urlencode, urlsplit

from ..models import Document
from ..textutil import norm_company
from .base import http_get
from .news_window import in_news_window, news_window


class CompanyNewsSource:
    name = "rbc_company"

    def __init__(self, inn=None, revisit_days=7, http=http_get, window_days=30):
        self.inn = inn
        self.revisit_days = revisit_days
        self.http = http
        self.window_days = window_days

    def fetch(self, store):
        inn = self.inn
        if not inn:
            rows = store.rows(
                "SELECT t.inn FROM triggers t LEFT JOIN source_state s ON s.source='rbc-company:'||t.inn "
                "WHERE t.status='active' AND t.score IS NOT NULL AND "
                "COALESCE(json_extract(s.state,'$.checked_at'),0) < ? "
                "GROUP BY t.inn ORDER BY MAX(t.kind='product') DESC, MAX(t.score) DESC,t.inn LIMIT 1",
                (time.time() - self.revisit_days * 86400,),
            )
            if not rows:
                return []
            inn = rows[0]["inn"]
        company = store.company(inn)
        if not company:
            return []
        name = norm_company(company["name"] or "")
        query = name if len(name) >= 4 else inn
        endpoint = "https://www.rbc.ru/search/ajax/?" + urlencode(
            {"query": query, "project": "rbcnews"}
        )
        items = json.loads(self.http(endpoint, timeout=15))["items"]
        if not isinstance(items, list):
            raise ValueError("Неизвестный формат ответа редакционного поиска РБК")
        documents = []
        start, end = news_window(self.window_days)
        for item in items[:20]:
            url = item.get("fronturl") or ""
            parsed = urlsplit(url)
            if (
                item.get("project_nick") != "rbcnews"
                or parsed.scheme != "https"
                or parsed.hostname != "www.rbc.ru"
            ):
                continue
            title, excerpt = [
                html.unescape(re.sub(r"<[^>]*>", " ", item.get(key) or "")).strip()
                for key in ("title", "body")
            ]
            text = f" {norm_company(title + ' ' + excerpt)} "
            if f" {inn} " not in text and (len(name) < 4 or f" {name} " not in text):
                continue
            published = item.get("publish_date") or ""
            if not in_news_window(published, start, end):
                continue
            # Поисковый запрос не служит доказательством принадлежности события компании.
            documents.append(
                Document(
                    "rbc", "news", title, excerpt, url, published, {"origin_url": url}
                )
            )
        store.set_state(
            "rbc-company:" + inn,
            {"checked_at": time.time(), "documents": len(documents)},
        )
        return documents

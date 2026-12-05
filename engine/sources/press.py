"""Public news pages of Russian development institutions."""

import logging
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ..models import Document
from .base import Source, http_request
from .news_window import in_news_window, news_window

log = logging.getLogger(__name__)

FRP = "https://frprf.ru/press-tsentr/novosti/"
MSP = "https://corpmsp.ru/about/press/news/novosti-korporatsii/"
PRESS_FEEDS = {
    "corpmsp": (
        MSP,
        "post-block",
        "post-block__title",
        "post-block__date",
        "post-block__description",
        "text-news",
        "company_press",
    ),
    "frp": (FRP, "item-news", "title", "date", "p", None, "company_press"),
    "my_business": (
        "https://xn--90aifddrld7a.xn--p1ai/news/regions/",
        "news-main-article__col",
        "news__item__name",
        "date",
        None,
        "news__detail__text",
        "company_press",
    ),
    "export67": ("https://export67.com/novosti/", "news__item", "news__title", "news__date",
                 "b-editor", "b-editor", "company_press"),
    "mineconomy": (
        "https://economy.gov.ru/material/news/",
        "e-news__item",
        "e-news__title",
        "e-news__date",
        None,
        "e-material__content",
        "government",
    ),
}
PRESS_ARCHIVES = {
    "corpmsp": "?PAGEN_2={page}",
    "frp": "?PAGEN_1={page}",
    "my_business": "?PAGEN_1={page}",
    "mineconomy": "/widget/all/news/?page={page}&tags=",
    "export67": "page/{page}/",
}

_MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


class PressPage(HTMLParser):
    def __init__(self, card_class, selectors):
        super().__init__()
        self.card_class = card_class
        self.selectors = selectors
        self.cards = []
        self.depth = 0
        self.fields = {}
        self.skip_depth = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        if self.depth == 0:
            if self.card_class and self.card_class not in classes:
                return
            self.cards.append({})
        if tag in _VOID:
            if tag == "br":
                self.handle_data("\n")
            return
        self.depth += 1
        if (tag in {"script", "style"} or classes.intersection({"t-box-info"})) and self.skip_depth is None:
            self.skip_depth = self.depth
        if self.skip_depth:
            return
        for role, selector in self.selectors.items():
            if selector in classes or selector == tag or selector == attrs.get("itemprop"):
                self.fields[role] = self.depth
                self.cards[-1].setdefault(role, [])
        if tag == "a" and "title" in self.fields and attrs.get("href"):
            self.cards[-1]["url"] = attrs["href"]

    def handle_endtag(self, tag):
        if self.depth == 0 or tag in _VOID:
            return
        if tag in {"p", "div", "li"}:
            self.handle_data("\n")
        if self.skip_depth == self.depth:
            self.skip_depth = None
        self.fields = {
            key: depth for key, depth in self.fields.items() if depth != self.depth
        }
        self.depth -= 1

    def handle_data(self, data):
        if self.skip_depth:
            return
        for role in self.fields:
            self.cards[-1][role].append(data)

    def normalized(self):
        for card in self.cards:
            yield {
                k: (" ".join("".join(v).split()) if isinstance(v, list) else v)
                for k, v in card.items()
            }


def date_iso(text):
    if match := re.search(r"\b\d{2}\.\d{2}\.\d{4}\b", text):
        return datetime.strptime(match.group(), "%d.%m.%Y").date().isoformat()
    match = re.search(r"\b(\d{1,2})\s+([а-я]+)\s+(\d{4})\b", text, re.IGNORECASE)
    if not match or match[2].lower() not in _MONTHS:
        return None
    return (
        datetime(int(match[3]), _MONTHS.index(match[2].lower()) + 1, int(match[1]))
        .date()
        .isoformat()
    )


class DevelopmentNewsSource(Source):
    def __init__(self, name, limit=8, http=http_request, archive_pages=1, window_days=30):
        self.name = name
        self.limit = limit
        self.http = http
        self.archive_pages = archive_pages
        self.window_days = window_days

    def fetch(self, store):
        base, card_class, title, day, summary, body, source_type = PRESS_FEEDS[
            self.name
        ]
        selectors = {"title": title, "date": day}
        if summary:
            selectors["text"] = summary
        start, end = news_window(self.window_days)
        base_url = urlsplit(base)
        candidates = {}
        for page in range(1, self.archive_pages + 1):
            listing = PressPage(card_class, selectors)
            address = base if page == 1 else urljoin(base, PRESS_ARCHIVES[self.name].format(page=page))
            try:
                listing.feed(self.http(address, timeout=10, retries=1).decode("utf-8"))
            except (OSError, UnicodeError) as exc:
                if page == 1:
                    raise
                log.warning("%s: страница архива %d недоступна (%s)", self.name, page, type(exc).__name__)
                break
            dates = []
            for card in listing.normalized():
                url = urljoin(base, card.get("url", ""))
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or parsed.netloc != base_url.netloc
                        or not parsed.path.startswith(base_url.path) or url == base):
                    continue
                try:
                    published = date_iso(card.get("date", ""))
                except ValueError:
                    continue
                if not published or not card.get("title"):
                    continue
                dates.append(published)
                if in_news_window(published, start, end):
                    candidates.setdefault(url, (card, published))
            if not dates and page == 1:
                raise ValueError(f"{self.name}: в ленте нет карточек с датой и ссылкой")
            if not dates or max(dates) < start.isoformat():
                break
        known = store.get_state(self.name).get("urls", {})
        checked = {url: published for url, published in known.items() if in_news_window(published, start, end)}
        docs = []
        attempted = 0
        for url, (card, published) in candidates.items():
            if url in checked:
                continue
            if attempted >= self.limit:
                break
            attempted += 1
            text = card.get("text", "")
            full = bool(body)
            if full:
                article = PressPage(None, {"text": body})
                try:
                    article.feed(self.http(url, timeout=10, retries=0).decode("utf-8"))
                except (OSError, UnicodeError) as exc:
                    log.warning(
                        "%s: текст статьи недоступен (%s): %s",
                        self.name,
                        type(exc).__name__,
                        url,
                    )
                    continue  # повторим чтение статьи в следующем опросе
                paragraphs = [
                    chunk["text"] for chunk in article.normalized() if chunk.get("text")
                ]
                if not paragraphs:
                    log.warning(
                        "%s: основной текст статьи не найден: %s", self.name, url
                    )
                    continue
                text = " ".join(paragraphs)[:12_000]
            docs.append(
                Document(
                    self.name,
                    source_type,
                    card["title"],
                    text,
                    url,
                    published,
                    {
                        "content_scope": "article" if full else "listing",
                        "record_id": url,
                    },
                )
            )
            checked[url] = published
        if attempted and not checked:
            raise ValueError(f"{self.name}: доступны карточки, но нет текста статей")
        store.set_state(
            self.name,
            {"urls": checked, "unavailable_articles": attempted - len(docs)},
        )
        return docs

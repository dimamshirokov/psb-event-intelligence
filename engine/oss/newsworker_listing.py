"""Список публикаций с HTML-страницы без RSS через библиотеку newsworker (MIT, ivbeg/newsworker).

Используются публичные функции установленной версии: `FeedExtractor.get_feed(url, data=…, cached_p=…)`
(кластеризация блоков страницы и распознавание дат qddate), `FeedsFinder.collect_feeds(document, url)`
(поиск RSS/Atom по разметке уже загруженной страницы) и `extract_undated_listing` (консервативный список
без дат). Страница загружается один раз существующим безопасным клиентом движка (`read_publisher`:
список разрешённых хостов, robots.txt, лимит размера); newsworker получает готовый HTML и в сеть не ходит.

Шаблоны дат (`cache.pats`), найденные при первом разборе, сохраняются в состоянии источника и передаются
в следующий разбор. Если с сохранённым шаблоном не найдено ни одной записи, страница разбирается заново
без шаблона и отмечается дрейф структуры."""
from __future__ import annotations

import time
from urllib.parse import urljoin, urlsplit

import warnings

try:  # необязательная зависимость
    with warnings.catch_warnings():  # requests/urllib3 предупреждает об отсутствии SOCKS — прокси не используются
        warnings.simplefilter("ignore")
        import urllib3.contrib.socks  # noqa: F401
except ImportError:
    pass

try:
    from newsworker.extractor import FeedExtractor
    from newsworker.finder import FeedsFinder
    from newsworker.undated import extract_undated_listing
    from newsworker import __version__ as VERSION
    IMPORT_ERROR = None
except ImportError as exc:  # pragma: no cover - проверяется тестом без библиотеки
    FeedExtractor = FeedsFinder = extract_undated_listing = None
    VERSION = None
    IMPORT_ERROR = str(exc)


def available() -> bool:
    return FeedExtractor is not None


def _day(value) -> str | None:
    return value.date().isoformat() if value is not None else None


def _item(raw: dict, base: str, strategy: str) -> dict | None:
    link = raw.get("link")
    if not link:
        return None
    link = urljoin(base, link)
    if urlsplit(link).scheme not in {"http", "https"}:
        return None
    title = " ".join((raw.get("title") or "").split())
    return {"url": link, "title": title, "published_at": _day(raw.get("pubdate")),
            "date_precision": raw.get("date_precision") if raw.get("pubdate") else None,
            "preview": " ".join((raw.get("description") or "").split())[:500],
            "external_id": raw.get("unique_id"), "content_hash": raw.get("content_hash"), "strategy": strategy}


def listing(url: str, html: str, patterns: list | None = None, undated: bool = True) -> tuple[list[dict], dict]:
    """Записи списка и сведения о разборе: стратегия, шаблоны дат, найденные ленты, дрейф, время."""
    if not available():
        raise RuntimeError(f"newsworker не установлен: {IMPORT_ERROR}")
    started = time.perf_counter()
    data = html.encode("utf-8") if isinstance(html, str) else html
    extractor = FeedExtractor(debug=False)
    drift = False
    feed, _ = extractor.get_feed(url, data=data, cached_p=patterns or None)
    if patterns and not feed.get("items"):
        drift = True  # сохранённый шаблон дат больше не подходит — разбор заново
        feed, _ = extractor.get_feed(url, data=data)
    items = [row for raw in feed.get("items", []) if (row := _item(raw, url, "dated"))]
    strategy = "dated"
    if not items and undated:
        feed_undated, _ = extract_undated_listing(data, url)
        items = [row for raw in feed_undated.get("items", []) if (row := _item(raw, url, "undated"))]
        strategy = "undated" if items else "none"
    seen, unique = set(), []
    for row in items:  # одна ссылка — одна запись (newsworker может дать блок и его повтор)
        if row["url"] not in seen:
            seen.add(row["url"])
            unique.append(row)
    try:
        document = extractor.parse_page(data)
        feeds = [f["url"] for f in FeedsFinder().collect_feeds(document, url)] if document is not None else []
    except Exception:  # noqa: BLE001 - поиск лент не обязателен для списка
        feeds = []
    info = {"engine": "newsworker", "version": VERSION, "strategy": strategy,
            "patterns": list((feed.get("cache") or {}).get("pats") or []), "drift": drift,
            "feeds": feeds[:10], "items": len(unique), "seconds": round(time.perf_counter() - started, 4)}
    return unique, info

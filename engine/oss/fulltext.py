"""Полный текст и метаданные статьи через Trafilatura (Apache-2.0, adbar/trafilatura).

`trafilatura.bare_extraction(html, url=…, with_metadata=True)` вызывается на уже загруженном HTML:
страница не скачивается второй раз. Дата берётся только из разметки самой страницы
(`extensive_search=False`, `original_date=True`) — не из даты загрузки и не из эвристического поиска
по тексту. Нет основного текста — результат None, вызывающий код переходит к специализированному
парсеру или помечает документ `needs_fulltext`."""
from __future__ import annotations

import time
from datetime import date

try:  # необязательная зависимость
    import trafilatura
    VERSION = trafilatura.__version__
    IMPORT_ERROR = None
except ImportError as exc:  # pragma: no cover
    trafilatura = None
    VERSION = None
    IMPORT_ERROR = str(exc)

MIN_TEXT = 120


def available() -> bool:
    return trafilatura is not None


def extract(html: str, url: str, min_text: int = MIN_TEXT) -> dict | None:
    """{title, text, published_at|None, description, sitename, engine, version, seconds} или None."""
    if not available():
        return None
    started = time.perf_counter()
    try:
        doc = trafilatura.bare_extraction(
            html, url=url, with_metadata=True, include_comments=False, include_tables=False,
            favor_precision=True, deduplicate=True,
            date_extraction_params={"extensive_search": False, "original_date": True},
        )
    except Exception:  # noqa: BLE001 - сбой библиотеки на странице не должен останавливать сбор
        return None
    if doc is None:
        return None
    data = doc.as_dict() if hasattr(doc, "as_dict") else dict(doc)
    title = " ".join((data.get("title") or "").split())
    lines = [line for line in (" ".join(raw.split()) for raw in (data.get("text") or "").splitlines()) if line]
    if lines and title and lines[0].casefold() == title.casefold():
        lines = lines[1:]  # заголовок хранится отдельно и не повторяется в тексте
    text = "\n".join(lines)[:12_000]
    if len(text) < min_text:
        return None
    published = data.get("date")
    try:
        published = date.fromisoformat(str(published)[:10]).isoformat() if published else None
    except ValueError:
        published = None
    return {"title": title, "text": text, "published_at": published,
            "description": data.get("description"), "sitename": data.get("sitename"),
            "engine": "trafilatura", "version": VERSION, "seconds": round(time.perf_counter() - started, 4)}

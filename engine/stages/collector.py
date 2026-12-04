"""1. Сборщик: опрашивает коннекторы (RSS СМИ, ЕИС, hh.ru, ФНС) и пишет «сырые новости».

raw_news.status = 'new'. Повтор того же документа отсекается по хэшу (id).
"""
from __future__ import annotations

import logging
import time

from . import Context

log = logging.getLogger("engine.collector")


def run(ctx: Context, limit: int | None = None, sources=None) -> int:
    added = 0
    for src in sources if sources is not None else ctx.sources:
        t0 = time.time()
        try:
            docs = src.fetch(ctx.store)
        except Exception as exc:  # недоступный источник не останавливает остальные
            log.warning("источник %s недоступен: %s", src.name, exc)
            ctx.count(f"source_errors_{src.name}")
            continue
        new = sum(ctx.store.add_raw(d) for d in docs)
        ctx.count("raw_fetched", len(docs))
        ctx.count("raw_duplicates", len(docs) - new)
        added += new
        log.info("сборщик · %s: получено %d, новых %d (%.0f с)", src.name, len(docs), new, time.time() - t0)
    return added

"""6. Ранжировщик: triggers(score is null) → score и rank.

На схеме организаторов LLM-ранжирование и таблица recommendations зачёркнуты, поэтому
ранжировщик детерминированный, без LLM: score 0–100 из четырёх составляющих.

    уверенность события (доверие к источникам)  до 40
    сумма события (лог-шкала, 1 млрд ₽ = максимум) до 25
    свежесть (полураспад 30 дней)                до 20
    размер компании МСП (средняя > малая > микро) до 15

rank — порядковый номер активного триггера по убыванию score (1 — самый приоритетный).
После ранжирования новые сигналы уходят в поток (консоль, JSONL, вебхук, Telegram, дашборд).
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from . import Context
from .output import emit

CATEGORY = {"среднее": 1.0, "малое": 0.7, "микро": 0.4}


def score(conf: float | None, amount: float | None, event_date: str | None, category: str | None,
          now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    s = 40 * min(1.0, conf or 0.0)
    if amount and amount > 0:
        s += 25 * min(1.0, math.log10(max(amount, 1)) / 9)
    try:
        d = datetime.fromisoformat((event_date or "")[:10]).replace(tzinfo=timezone.utc)
        age = max(0, (now - d).days)
        s += 20 * 0.5 ** (age / 30)
    except ValueError:
        pass
    s += 15 * CATEGORY.get(category or "", 0.3)
    return round(s, 1)


def run(ctx: Context, limit: int = 5000) -> int:
    rows = ctx.store.rows(
        "SELECT t.id, t.event_id, e.confidence, e.amount, t.event_date, c.msp_category FROM triggers t"
        " JOIN company_events e ON e.id = t.event_id LEFT JOIN companies c ON c.inn = t.inn"
        " WHERE t.score IS NULL LIMIT ?", (limit,))
    for r in rows:
        ctx.store.update("triggers", r["id"], score=score(r["confidence"], r["amount"], r["event_date"], r["msp_category"]))
    if rows:  # переранжировать все активные триггеры одним запросом
        ctx.store._x("UPDATE triggers SET rank = (SELECT COUNT(*) + 1 FROM triggers t2 WHERE t2.status='active'"
                     " AND (t2.score > triggers.score OR (t2.score = triggers.score AND t2.rowid < triggers.rowid)))"
                     " WHERE status='active'")
        ctx.store._x("UPDATE triggers SET rank = NULL WHERE status<>'active'")
    ctx.count("ranked", len(rows))
    for event_id in dict.fromkeys(r["event_id"] for r in rows):  # новые сигналы → поток и уведомления
        emit(ctx, event_id, "signal")
    return len(rows)

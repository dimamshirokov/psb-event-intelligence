"""3. Маппер: company_events(pending) → mapped | not_found.

Компания события сопоставляется с ИНН и реестром МСП:
* ИНН из источника или текста (с проверкой контрольной суммы) → реестр МСП / ЕГРЮЛ;
* название → единственное действующее совпадение в ЕГРЮЛ (онлайн), тёзки разводятся по региону;
* без сети — по названию в загруженном реестре.
mapped — компания найдена в реестре МСП; not_found — ИНН не определён или компания не МСП
(найденный ИНН и причина сохраняются). Отраслевое событие раскладывается по ОКВЭД на компании
реестра: родительская запись mapped без ИНН, дочерние — mapped с ИНН.
"""
from __future__ import annotations

import json
import logging

from ..extract import source_text
from ..models import Event, short_hash
from . import Context

log = logging.getLogger("engine.mapper")


def to_event(row: dict) -> Event:
    targets = row.get("okved_targets")
    return Event(
        type=row["event_type"], doc_id=row["raw_id"] or "", source=row["source"], source_type=row["source_type"],
        title=row["title"] or "", description="", date=row["event_date"] or "", url=row["url"] or "",
        inn=row["inn"], company_name=row["company_name"], amount=row["amount"], ref=row["ref"],
        okved_targets=json.loads(targets) if isinstance(targets, str) else (targets or []),
        negated=bool(row["negated"]), hedged=bool(row["hedged"]), quote=row["quote"] or "", id=row["id"],
    )


def run(ctx: Context, limit: int = 500) -> int:
    resolver = ctx.resolver()
    rows = ctx.store.rows(
        "SELECT ce.*, r.text raw_text FROM company_events ce LEFT JOIN raw_news r ON r.id = ce.raw_id"
        " WHERE ce.status='pending' ORDER BY ce.created_at, ce.rowid LIMIT ?", (limit,))
    for row in rows:
        try:
            ev = to_event(row)
            text = source_text(row["title"] or "", row["raw_text"] or "")
            found = resolver.resolve(ev, text, ctx.catalog.polarity(ev.type))
            if len(found) == 1 and found[0].status in ("unresolved", "not_msp"):
                e = found[0]
                ctx.store.update("company_events", row["id"], status="not_found",
                                 inn=e.inn if e.status == "not_msp" else row["inn"],
                                 reason_code=e.reason_code or "company_unknown", map_reason="; ".join(e.reasons))
                ctx.count("mapped_not_msp" if e.status == "not_msp" else "mapped_not_found")
            elif len(found) == 1:
                e = found[0]
                ctx.store.update("company_events", row["id"], status="mapped", inn=e.inn, reason_code="mapped",
                                 company_name=row["company_name"] or (e.company or {}).get("name"),
                                 map_reason="; ".join(e.reasons))
                ctx.count("mapped")
            else:  # отраслевое событие → компании реестра по ОКВЭД
                child_base = {k: v for k, v in row.items() if k not in ("raw_text", "id", "created_at", "updated_at")}
                for e in found:
                    ctx.store.insert("company_events", {
                        **child_base, "id": "ce_" + short_hash(row["id"], e.inn), "parent_id": row["id"],
                        "inn": e.inn, "company_name": (e.company or {}).get("name"), "status": "mapped",
                        "reason_code": "mapped",
                        "map_reason": "; ".join(e.reasons)})
                ctx.store.update("company_events", row["id"], status="mapped", inn=None, reason_code="industry_group",
                                 map_reason=f"Отраслевое событие разложено на {len(found)} компаний реестра МСП")
                ctx.count("mapped", len(found))
            if ctx.on_event:
                ctx.on_event(row["id"])
        except Exception:
            ctx.count("mapper_errors")
            log.exception("маппер: ошибка на %s", row["id"])
            ctx.store.update("company_events", row["id"], status="not_found", reason_code="mapper_error",
                             map_reason="ошибка маппера")
    return len(rows)

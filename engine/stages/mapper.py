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

from copy import copy
import json
import logging
import time

from ..extract import source_text
from ..parallel import prepare
from ..models import Event, short_hash
from ..llm import LLM_PARSERS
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
        role=row["role"], attributes=json.loads(row.get("attributes") or "{}"),
    )


def run(ctx: Context, limit: int = 500) -> int:
    resolver = ctx.resolver()
    rows = ctx.store.rows(
        """WITH pending AS (
             SELECT rowid seq, created_at FROM company_events INDEXED BY ix_ce_pending_order
             WHERE status='pending' ORDER BY created_at, rowid LIMIT :batch
           ), retry AS (
             SELECT rowid seq, created_at FROM company_events
             WHERE mapping_status='error' AND retry_at<=:now AND status<>'pending'
             ORDER BY created_at, rowid LIMIT :batch
           ), queue AS (
             SELECT * FROM pending UNION ALL SELECT * FROM retry ORDER BY created_at,seq LIMIT :batch
           )
           SELECT ce.*, r.text raw_text, r.meta raw_meta FROM queue q JOIN company_events ce ON ce.rowid=q.seq
           LEFT JOIN raw_news r ON r.id=ce.raw_id ORDER BY q.created_at,q.seq""",
        {"now": time.time(), "batch": limit},
    )
    if not rows:
        return 0
    resolver.names  # подготовить общий неизменяемый индекс имён перед запуском задач

    def lookup(row):
        try:
            ev = to_event(row)
            if row["parser"] == "structured" and not ev.inn:
                ev.inn = json.loads(row["raw_meta"] or "{}").get("inn")
            text = source_text(row["title"] or "", row["raw_text"] or "")
            if row["parser"] in LLM_PARSERS and row["event_type"] != "INDUSTRY_SUPPORT":
                text = row["quote"] or text
            return copy(resolver).resolve(ev, text, ctx.catalog.polarity(ev.type))
        except Exception as exc:
            return exc

    def online_lookup(row):
        try:
            return lookup(row)
        finally:
            ctx.store.close_reader()

    resolved = (prepare(rows, online_lookup, ctx.settings["pipeline"]["workers"])
                if ctx.online else map(lookup, rows))
    for row, found in zip(rows, resolved):
        try:
            if isinstance(found, Exception):
                raise found
            if len(found) == 1 and found[0].status in ("unresolved", "not_msp"):
                e = found[0]
                attempts = (row["map_attempts"] or 0) + 1
                delay = min(ctx.settings["scheduler"]["retry_max_seconds"], 30 * 2 ** min(attempts, 8))
                ctx.store.update("company_events", row["id"], status="not_found", map_attempts=attempts,
                                 retry_at=time.time()+delay if e.reason_code == "lookup_failed" else None,
                                 mapping_status={"company_ambiguous":"ambiguous", "lookup_failed":"error"}.get(e.reason_code, "not_found"),
                                 inn=e.inn if e.status == "not_msp" else None,
                                 reason_code=e.reason_code or "company_unknown", map_reason="; ".join(e.reasons))
                ctx.count("mapped_not_msp" if e.status == "not_msp" else "mapped_not_found")
            elif len(found) == 1:
                e = found[0]
                ctx.store.update("company_events", row["id"], status="mapped", mapping_status="mapped", inn=e.inn, reason_code="mapped",
                                 company_name=row["company_name"] or (e.company or {}).get("name"),
                                 map_reason="; ".join(e.reasons))
                ctx.count("mapped")
            else:  # отраслевое событие → компании реестра по ОКВЭД
                child_base = {k: v for k, v in row.items() if k not in ("raw_text", "raw_meta", "id", "created_at", "updated_at")}
                for e in found:
                    ctx.store.insert("company_events", {
                        **child_base, "id": "ce_" + short_hash(row["id"], e.inn), "parent_id": row["id"],
                        "inn": e.inn, "company_name": (e.company or {}).get("name"), "status": "mapped", "mapping_status": "mapped",
                        "reason_code": "mapped",
                        "map_reason": "; ".join(e.reasons)})
                ctx.store.update("company_events", row["id"], status="mapped", mapping_status="mapped", inn=None, reason_code="industry_group",
                                 map_reason=f"Отраслевое событие разложено на {len(found)} компаний реестра МСП")
                ctx.count("mapped", len(found))
            if ctx.on_event:
                ctx.on_event(row["id"])
        except Exception:
            ctx.count("mapper_errors")
            log.exception("маппер: ошибка на %s", row["id"])
            ctx.store.update("company_events", row["id"], status="not_found", mapping_status="error", reason_code="mapper_error",
                             map_reason="ошибка маппера")
    return len(rows)

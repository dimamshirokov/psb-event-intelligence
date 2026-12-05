"""Выходная запись «ИНН + событие + триггеры» из таблиц company_events, triggers, companies.

Используется для уведомлений (консоль, JSONL, вебхук, Telegram, SSE) и для API /api/records.
"""
from __future__ import annotations

import json
import logging

from ..models import now_iso, short_hash
from ..notify import TelegramNotifier, WebhookNotifier
from . import Context

log = logging.getLogger("engine.output")


def build_record(store, catalog, ev: dict, triggers: list[dict], record_type: str = "signal") -> dict:
    c = store.company(ev["inn"]) or {}
    sources = json.loads(ev["sources"]) if isinstance(ev.get("sources"), str) else (ev.get("sources") or [])
    if not sources:
        sources = [{"source": ev["source"], "url": ev["url"]}]
    reasons = [r for r in (ev.get("map_reason"), ev.get("validation_reason"), ev.get("rules_note")) if r]
    return {
        "record_id": "rec_" + short_hash(ev["id"], record_type),
        "record_type": record_type,  # signal | retraction
        "emitted_at": min((t["created_at"] for t in triggers if t.get("created_at")), default=None) or now_iso(),
        "inn": ev["inn"],
        "company": {k: c.get(k) for k in ("name", "okved", "region", "msp_category", "employees", "status")},
        "event": {
            "id": ev["id"], "type": ev["event_type"], "label": catalog.label(ev["event_type"]),
            "polarity": catalog.polarity(ev["event_type"]), "title": ev["title"], "description": ev["quote"],
            "quote": ev["quote"], "company_role": ev["role"], "location": ev["location"],
            "parser": ev["parser"], "date": ev["event_date"], "amount": ev["amount"],
            "assertion":ev.get("assertion"), "validation_status":ev.get("validation_status"),
            "confidence": ev["confidence"], "sources": [{"source": s["source"], "url": s.get("url", "")} for s in sources],
            "reasons": [x for r in reasons for x in r.split("; ") if x],
        },
        "triggers": [{"kind": t["kind"], "name": t["trigger"], "rule_id": t["rule_id"], "why": t["explanation"],
                      "score": t["score"], "rank": t["rank"], "status": t["status"]} for t in triggers],
    }


def emit(ctx: Context, event_id: str, record_type: str = "signal") -> dict | None:
    ev = ctx.store.rows("SELECT * FROM company_events WHERE id=?", (event_id,))
    if not ev:
        return None
    triggers = ctx.store.rows("SELECT * FROM triggers WHERE event_id=? ORDER BY rowid", (event_id,))
    rec = build_record(ctx.store, ctx.catalog, ev[0], triggers, record_type)
    from ..intelligence import recommendations
    rec["recommendations"] = [r for r in recommendations(ctx.store, rec["inn"])
                              if any(f["id"] == event_id for f in r["evidence"])]
    ctx.count(f"records_{record_type}")
    archived = ctx.store.rows("SELECT json_extract(meta,'$.backfill') backfill FROM raw_news WHERE id=?", (ev[0]["raw_id"],))
    for notify in ctx.notifiers:
        if archived and archived[0]["backfill"] and isinstance(notify, (WebhookNotifier, TelegramNotifier)):
            continue
        try:
            notify(rec)
        except Exception:  # один сломанный канал не останавливает остальные
            log.exception("notifier failed")
    return rec

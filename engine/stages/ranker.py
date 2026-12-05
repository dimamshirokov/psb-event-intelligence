"""Прозрачный приоритет, агрегация и объяснения после подтверждения события."""

import math
import json
from datetime import datetime

from ..config import settings
from ..models import MOSCOW
from .output import emit


def components(conf, amount, event_date, category, now, base, half_life, materiality=1):
    try:
        age = max(0, (now.date() - datetime.fromisoformat(event_date[:10]).date()).days)
        freshness = 0.5 ** (age / half_life)
    except (ValueError, TypeError):
        freshness = 0
    size = {"среднее": 1, "малое": 0.7, "микро": 0.4}.get(category, 0.3)
    magnitude = min(1, math.log10(max(1, amount or 0)) / 9)
    relevance = (0.6 + 0.25 * magnitude + 0.15 * size) * materiality
    confidence = min(1, max(0, conf or 0))
    return {
        "base_weight": base,
        "relevance_score": relevance,
        "freshness_score": freshness,
        "confidence_score": confidence,
        "score": round(base * confidence * relevance * freshness, 2),
    }


def score(conf, amount, event_date, category, now=None):
    return components(
        conf,
        amount,
        event_date,
        category,
        now or datetime.now(MOSCOW),
        100,
        settings()["ranking"]["half_life_days"],
    )["score"]


def run(ctx, limit=5000):
    cfg = ctx.settings["ranking"]
    now = datetime.now(MOSCOW)
    today = now.date().isoformat()
    rows = ctx.store.rows(
        "SELECT t.*,e.confidence,e.amount,e.sources,e.source,c.msp_category FROM triggers t JOIN company_events e"
        " ON e.id=t.event_id LEFT JOIN companies c ON c.inn=t.inn WHERE t.status='active' AND"
        " (t.score IS NULL OR t.scored_on IS NULL OR t.scored_on<>?) ORDER BY t.rowid LIMIT ?",
        (today, limit),
    )
    if not rows and not ctx.store.get_state("rank_dirty"):
        return 0
    new_events = {}
    with ctx.store.transaction():
        for r in rows:
            base = cfg["weights_by_rule"].get(
                r["rule_id"], cfg["base_weight"][r["kind"]]
            )
            materiality = 1
            if r["source"] == "fns_debt" and r["amount"] is not None:
                floor = cfg["debt_min_relevance_factor"]
                materiality = floor + (1 - floor) * min(
                    1, max(0, r["amount"]) / cfg["debt_reference_rub"]
                )
            parts = components(
                r["confidence"],
                r["amount"],
                r["event_date"],
                r["msp_category"],
                now,
                base,
                cfg["half_life_days"],
                materiality,
            )
            valid_days = cfg["source_valid_days"].get(r["source"], cfg["valid_days"])
            expired = today > (r["event_date"] or "") and parts[
                "freshness_score"
            ] < 0.5 ** (valid_days / cfg["half_life_days"])
            ctx.store.update(
                "triggers",
                r["id"],
                **parts,
                scored_on=today,
                status="expired" if expired else "active",
                source_weight=max(
                    (s.get("trust", 0) for s in json.loads(r["sources"] or "[]")),
                    default=0,
                ),
            )
            if ctx.notifiers and r["score"] is None and not expired:
                new_events[r["event_id"]] = r["inn"]
        ctx.store._x(
            "WITH ordered AS (SELECT id,ROW_NUMBER() OVER (ORDER BY score DESC,rowid) pos FROM triggers"
            " WHERE status='active') UPDATE triggers SET rank=(SELECT pos FROM ordered WHERE ordered.id=triggers.id)"
        )
        ctx.store._x("DELETE FROM source_state WHERE source='rank_dirty'")
    for event_id in new_events:
        emit(ctx, event_id)
    ctx.count("ranked", len(rows))
    return len(rows)

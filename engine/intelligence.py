"""Доказательства и продуктовые гипотезы по подтверждённому ИНН."""

import json
import logging
import time

from .config import settings
from .models import short_hash
from .textutil import norm_company

log = logging.getLogger("engine.intelligence")

FOCUS = {
    "funding": "Какие расходы и сроки оплаты уже известны?",
    "operations": "Какие изменения в расчётах или обслуживании планирует компания?",
    "risk": "Какова текущая стадия события и какие документы её подтверждают?",
}


def recommendations(store, inn=None, limit=100, *, kind=None):
    predicates = []
    params = []
    if inn:
        predicates.append("inn=?")
        params.append(inn)
    if kind:
        predicates.append("kind=?")
        params.append(kind)
    where = " WHERE " + " AND ".join(predicates) if predicates else ""
    rows = store.rows(
        "SELECT * FROM recommendations" + where + " ORDER BY priority DESC, id LIMIT ?",
        (*params, limit),
    )
    for row in rows:
        facts = store.rows(
            "SELECT DISTINCT e.id,e.event_type,e.event_date,e.ref,e.amount,e.assertion,e.quote,e.url,e.source,e.sources,"
            " t.explanation,t.id trigger_id,t.score,t.base_weight,t.source_weight,t.confidence_score,t.relevance_score,t.freshness_score FROM triggers t JOIN company_events e ON e.id=t.event_id"
            " WHERE t.inn=? AND t.kind=? AND t.trigger=? AND t.status='active' AND e.is_valid=1"
            " ORDER BY e.event_date DESC,e.id",
            (row["inn"], row["kind"], row["trigger"]),
        )
        row["evidence"] = facts
        for fact in facts:
            fact["sources"] = json.loads(fact["sources"] or "[]")
        risks = store.rows(
            "SELECT DISTINCT event_id,trigger FROM triggers WHERE inn=? AND kind='risk'"
            " AND status='active' ORDER BY event_id,trigger",
            (row["inn"],),
        )
        row["risk_context"] = risks
        row["review_required"] = bool(risks)
        row["fingerprint"] = short_hash(
            [(f["id"], f["explanation"], f["sources"]) for f in facts], risks
        )
        row["analysis"] = "rules"
        row["focus"] = "risk" if risks else "operations"
        row["focus_events"] = [f["id"] for f in facts]
        note = store.rows(
            "SELECT * FROM recommendation_notes WHERE recommendation_id=? AND fingerprint=?",
            (row["id"], row["fingerprint"]),
        )
        if note:
            row.update(
                analysis="llm",
                analysis_provider=note[0]["provider"] or "llm",
                focus=note[0]["focus"],
                focus_events=json.loads(note[0]["event_ids"]),
            )
        row["question"] = FOCUS[row["focus"]]
        row["action"] = max(facts,key=lambda fact: fact["score"] or 0)["explanation"] if facts else row["question"]
        row["hypothesis"] = (
            "Требуется проверка риска"
            if row["kind"] == "risk"
            else "Возможная потребность в продукте"
        )
    return rows


def explain(ctx, inn):
    model = ctx.rank_llm or ctx.llm
    if (
        not model
        or not hasattr(model, "interpret")
        or not ctx.settings["llm"]["rank_explanations"]
    ):
        return
    provider = getattr(model, "provider", "llm")
    provider = provider if isinstance(provider, str) else "llm"
    ok = True
    for rec in recommendations(ctx.store, inn):
        if rec["kind"] == "risk" and rec["evidence"] and all(
            fact["source"] == "fns_debt" for fact in rec["evidence"]
        ):
            continue  # У выгрузки ФНС уже есть сумма, дата и типовое действие.
        if rec["analysis"] == "llm" and rec.get("analysis_provider") == provider:
            continue
        evidence = rec["evidence"][:10]
        try:
            company = ctx.store.company(inn) or {}
            answer = model.interpret(
                {
                    "company": {
                        k: company.get(k)
                        for k in (
                            "inn",
                            "name",
                            "okved",
                            "region",
                            "msp_category",
                            "status",
                        )
                    },
                    "hypothesis": rec["trigger"],
                    "weight": rec["priority"],
                    "events": evidence,
                    "risks": rec["risk_context"],
                }
            )
            ids = answer.get("event_ids")
            focus = answer.get("focus")
            allowed = {e["id"] for e in evidence}
            if focus not in FOCUS or (rec["risk_context"] and focus != "risk"):
                raise ValueError("focus")
            if (
                not isinstance(ids, list)
                or not ids
                or not all(isinstance(i, str) and i in allowed for i in ids)
            ):
                raise ValueError("event_ids")
            ctx.store.insert(
                "recommendation_notes",
                {
                    "recommendation_id": rec["id"],
                    "fingerprint": rec["fingerprint"],
                    "event_ids": list(dict.fromkeys(ids)),
                    "provider": provider,
                    "focus": focus,
                },
                ignore=False,
            )
        except Exception as exc:
            reason = getattr(exc, "code", None) or type(exc).__name__
            if isinstance(exc, ValueError) and exc.args in (("focus",), ("event_ids",)):
                reason = "invalid_" + exc.args[0]
            ctx.count("recommendation_fallback")
            ctx.count("recommendation_fallback_" + reason)
            log.info("Интерпретация %s через %s: %s, использованы правила", rec["id"], provider, reason)
            ok = False
    return ok


def interpret_pending(ctx):
    """Обработать ограниченную порцию компаний и отложить повтор при сбое модели."""
    model = ctx.rank_llm or ctx.llm
    if (
        not model
        or not hasattr(model, "interpret")
        or not ctx.settings["llm"]["rank_explanations"]
    ):
        return
    backend = str(getattr(model, "provider", "llm"))
    try:
        if ctx.store.get_state("rank_backend").get("provider") != backend:
            with ctx.store.transaction():
                ctx.store._x(
                    "INSERT OR IGNORE INTO interpretation_queue (inn,priority) "
                    "SELECT inn,MAX(score) FROM triggers WHERE status='active' AND score IS NOT NULL GROUP BY inn"
                )
                ctx.store.set_state("rank_backend", {"provider": backend})
        rows = ctx.store.rows(
            "SELECT q.inn,q.version FROM interpretation_queue q WHERE q.next_at<=? "
            "ORDER BY EXISTS (SELECT 1 FROM triggers t WHERE t.inn=q.inn AND t.kind='product' "
            "AND t.status='active') DESC,q.priority DESC,q.inn LIMIT ?",
            (time.time(), ctx.settings["llm"]["companies_per_poll"]),
        )
        for row in rows:
            key = row["inn"], row["version"]
            if explain(ctx, row["inn"]):
                ctx.store._x(
                    "DELETE FROM interpretation_queue WHERE inn=? AND version=?", key
                )
            else:
                ctx.store._x(
                    "UPDATE interpretation_queue SET next_at=? WHERE inn=? AND version=?",
                    (time.time() + ctx.settings["llm"]["retry_seconds"], *key),
                )
    finally:
        ctx.store.close_reader()


def dossier(store, inn):
    company = store.company(inn)
    if not company:
        return None
    facts = store.rows(
        "SELECT id,event_date,event_type,quote,url,assertion FROM company_events WHERE inn=?"
        " AND is_valid=1 ORDER BY event_date DESC",
        (inn,),
    )
    # ИНН и полное название — поисковые ключи; совпадение в архиве ещё не подтверждает связь события.
    name = norm_company(company["name"] or "")
    mentions = store.rows(
        "SELECT id,title,url,published_at FROM raw_news WHERE source_type IN ('news','manual','company_press') "
        "AND (instr(title||' '||text,?)>0 OR (length(?)>=4 AND instr(normalize_name(title||' '||text),?)>0))"
        " ORDER BY published_at DESC LIMIT 100",
        (inn, name, name),
    )
    hypotheses = []
    for group in settings()["company_hypotheses"]:
        relevant = [f for f in facts if f["event_type"] in group["types"]]
        if len({f["event_type"] for f in relevant}) >= 2:
            hypotheses.append(
                {"hypothesis": group["text"], "event_ids": [f["id"] for f in relevant]}
            )
    return {
        "company": company,
        "facts": facts,
        "hypotheses": hypotheses,
        "publications_to_check": mentions,
        "recommendations": recommendations(store, inn),
        "official_checks": [
            {"name": "Картотека арбитражных дел", "url": "https://kad.arbitr.ru/Kad", "lookup": inn},
            {"name": "Банк исполнительных производств ФССП", "url": "https://fssp.gov.ru/iss/ip/",
             "lookup": company["name"]},
        ],
    }

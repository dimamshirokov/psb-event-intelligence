"""Отраслевой скоринг, существенность, независимые Product/Risk/Priority Score и Decision Engine
с Next Best Action (ТЗ, разделы 17–29). Конфигурация — config/scoring.yaml.

Слой поверх подтверждённых триггеров: он не создаёт и не удаляет рекомендации и не меняет
сохранённые баллы ранжировщика (в том числе 641 риск-сигнала). Оценки детерминированы и
воспроизводимы: каждая возвращается с компонентами и версией конфигурации (SHA-256 файла).

    Product Score = 100 · base · confidence · industry · materiality · freshness   (обрезка 0..100)
    Risk Score    = 100 · base · confidence · max(materiality, критичность)          (без затухания)
    Priority      = max(Product, Risk) · (0.7 + 0.3 · срочность)
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parents[1] / "config" / "scoring.yaml"


@lru_cache(maxsize=4)
def load(path: str = str(CONFIG)) -> tuple[dict, str]:
    raw = Path(path).read_bytes()
    return yaml.safe_load(raw), hashlib.sha256(raw).hexdigest()[:12]


def industry_of(okved: str | None, cfg: dict) -> str:
    """Отраслевая группа по основному ОКВЭД: самый длинный совпавший префикс; нет ОКВЭД — other."""
    best, size = "other", 0
    for group, spec in cfg["industries"].items():
        for prefix in spec["okved"]:
            if okved and okved.startswith(prefix) and len(prefix) > size:
                best, size = group, len(prefix)
    return best


def materiality(amount: float | None, category: str | None, kind: str, cfg: dict) -> tuple[float, str]:
    m = cfg["materiality"]
    proxy = m["revenue_proxy_rub"].get(category or "")
    if not amount or not proxy:
        return m["unknown"], "существенность не определена: нет суммы или категории МСП (резервное значение)"
    ratio = amount / proxy
    value = m["floor"] + (1 - m["floor"]) * min(1.0, ratio / m["full_ratio"][kind])
    return round(value, 3), (f"сумма {amount:,.0f} ₽ ≈ {ratio:.2%} оценки выручки категории «{category}» "
                             f"(косвенная база)").replace(",", " ")


def freshness(event_date: str | None, today: date, half_life: float) -> float:
    try:
        age = max(0, (today - date.fromisoformat((event_date or "")[:10])).days)
    except ValueError:
        return 0.5
    return round(0.5 ** (age / half_life), 3)


def _action(score: float, table: list) -> str:
    return next(action for bound, action in table if score >= bound)


def score_trigger(t: dict, company: dict, cfg: dict, today: date) -> dict:
    """Компоненты и итог одной пары «событие → триггер»."""
    kind = t["kind"]
    industry = industry_of(company.get("okved"), cfg)
    conf = min(1.0, max(0.0, t.get("confidence") or 0.0))
    mat, mat_note = materiality(t.get("amount"), company.get("msp_category"), kind, cfg)
    rule = t.get("rule_id") or ""
    if kind == "product":
        base = cfg["product_base"].get(rule, cfg["product_base"]["default"])
        mult = cfg["industry_weights"].get(rule, {}).get(industry, 1.0)
        fresh = freshness(t.get("event_date"), today, cfg["freshness_half_life_days"])
        value = min(100.0, 100 * base * conf * mult * mat * fresh)
        comps = {"base_weight": base, "confidence": conf, "industry": industry, "industry_multiplier": mult,
                 "materiality": mat, "freshness": fresh}
    else:
        base = cfg["risk_base"].get(rule, cfg["risk_base"]["default"])
        critical = rule in cfg["critical_risks"]
        mat_used = max(mat, 1.0 if critical else 0.0)
        role = cfg.get("risk_role_factor", {}).get(rule, {}).get(t.get("role") or "", 1.0)
        value = min(100.0, 100 * base * conf * mat_used * role)
        comps = {"base_weight": base, "confidence": conf, "industry": industry, "materiality": mat_used,
                 "critical": critical, "role_factor": role}
    return {"event_id": t["event_id"], "rule_id": rule, "trigger": t["trigger"], "kind": kind,
            "score": round(value, 1), "components": comps, "materiality_note": mat_note}


def decisions(store, inn: str | None = None, today: date | None = None, limit: int = 1000) -> list[dict]:
    """Решения по компаниям: продукты и риски с оценками, действием и Next Best Action."""
    cfg, version = load()
    today = today or date.today()
    where, args = ("AND t.inn=?", (inn,)) if inn else ("", ())
    rows = store.rows(
        "SELECT t.event_id, t.inn, t.trigger, t.kind, t.rule_id, t.event_date, t.explanation, e.confidence, e.amount,"
        " e.event_type, e.quote, e.url, e.role FROM triggers t JOIN company_events e ON e.id=t.event_id"
        f" WHERE t.status='active' AND e.is_valid=1 {where} ORDER BY t.inn, t.rowid", args)
    by_inn: dict[str, list] = {}
    for r in rows:
        by_inn.setdefault(r["inn"], []).append(r)
    out = []
    for company_inn, triggers in list(by_inn.items())[:limit]:
        company = store.company(company_inn) or {}
        scored = [{**score_trigger(t, company, cfg, today), "event_type": t["event_type"], "quote": t["quote"],
                   "url": t["url"], "explanation": t["explanation"], "event_date": t["event_date"]} for t in triggers]
        products: dict[str, dict] = {}
        risks: dict[str, dict] = {}
        for s in scored:  # агрегация по ИНН и продукту/риску: лучший балл, все доказательства
            bucket = products if s["kind"] == "product" else risks
            cur = bucket.setdefault(s["trigger"], {"trigger": s["trigger"], "kind": s["kind"], "score": 0,
                                                     "rule_ids": [], "evidence": []})
            cur["evidence"].append(s)
            if s["rule_id"] not in cur["rule_ids"]:
                cur["rule_ids"].append(s["rule_id"])
            if s["score"] > cur["score"]:
                cur.update(score=s["score"], components=s["components"], materiality_note=s["materiality_note"])
        risk_score = max((r["score"] for r in risks.values()), default=0.0)
        critical = any(r["components"].get("critical") for r in risks.values())
        for r in risks.values():
            r["action"] = _action(r["score"], cfg["thresholds"]["risk"])
        for p in products.values():
            p["action"] = _action(p["score"], cfg["thresholds"]["product"])
            low_conf = p["components"]["confidence"] < cfg["min_confidence"]
            credit = any(rid in cfg["conflict"]["credit_products"] for rid in p["rule_ids"])
            if low_conf:
                p["action"], p["conflict"] = "request_additional_information", "недостаточная достоверность события"
            elif critical:
                p["action"], p["conflict"] = "manual_risk_review", "критический риск: решение — после проверки специалистом"
            elif risk_score >= cfg["conflict"]["review_threshold"] and credit:
                p["action"], p["conflict"] = "request_additional_information", (
                    f"высокий риск компании ({risk_score:.0f}) — дополнительная проверка до кредитного предложения")
        priority = max([p["score"] for p in products.values()] + [risk_score] + [0])
        latest = max((s["event_date"] or "" for s in scored), default="")
        urgency = freshness(latest, today, cfg["freshness_half_life_days"])
        out.append({
            "inn": company_inn, "company": company.get("name"), "okved": company.get("okved"),
            "msp_category": company.get("msp_category"), "industry": industry_of(company.get("okved"), cfg),
            "products": sorted(products.values(), key=lambda x: -x["score"]),
            "risks": sorted(risks.values(), key=lambda x: -x["score"]),
            "risk_score": round(risk_score, 1),
            "priority_score": round(priority * (0.7 + 0.3 * urgency), 1),
            "next_best_action": next_best_action(products, risks, critical, risk_score, cfg),
            "config_version": version,
        })
    return sorted(out, key=lambda d: -d["priority_score"])


def next_best_action(products: dict, risks: dict, critical: bool, risk_score: float, cfg: dict) -> str:
    """Что сделать сотруднику: из сработавших правил и оценок, без генерации фактов."""
    best = max(products.values(), key=lambda p: p["score"], default=None)
    worst = max(risks.values(), key=lambda r: r["score"], default=None)
    if critical and worst:
        tail = f" После проверки вернуться к предложению «{best['trigger']}»." if best else ""
        return f"Передать на приоритетную проверку специалисту: {worst['trigger']}.{tail}"
    if best and worst and risk_score >= cfg["conflict"]["review_threshold"]:
        return (f"Проверить финансовое состояние ({worst['trigger']}), затем рассмотреть «{best['trigger']}»: "
                f"{best['evidence'][0]['explanation']}")
    if best:
        verb = {"priority_contact": "Связаться в приоритетном порядке", "recommend_product": "Предложить",
                "clarify_need": "Уточнить потребность", "request_additional_information": "Запросить сведения",
                "defer_recommendation": "Отложить и наблюдать"}.get(best["action"], "Уточнить потребность")
        risk_tail = f" Учесть риск: {worst['trigger']}." if worst else ""
        return f"{verb}: «{best['trigger']}» — {best['evidence'][0]['explanation']}.{risk_tail}"
    if worst:
        return {"manual_risk_review": "Приоритетная проверка риска специалистом",
                "request_additional_information": "Дополнительная проверка сведений",
                "monitor_company": "Наблюдение за компанией", "no_action": "Низкий приоритет, наблюдение"}[
            worst["action"]] + f": {worst['trigger']}."
    return "Нет действий"


def compare_rankings(store, today: date | None = None) -> dict:
    """Старое (ранжировщик) и новое (Priority) ранжирование одних и тех же активных триггеров."""
    from statistics import mean

    new = decisions(store, today=today)
    new_rank = {d["inn"]: i for i, d in enumerate(new, 1)}
    old = store.rows("SELECT inn, MAX(score) s FROM triggers WHERE status='active' GROUP BY inn ORDER BY s DESC, inn")
    old_rank = {r["inn"]: i for i, r in enumerate(old, 1)}
    common = [i for i in old_rank if i in new_rank]
    n = len(common)
    if n < 2:
        return {"companies": n}
    d2 = sum((old_rank[i] - new_rank[i]) ** 2 for i in common)
    spearman = 1 - 6 * d2 / (n * (n * n - 1))
    moved = sorted(common, key=lambda i: -abs(old_rank[i] - new_rank[i]))[:10]
    return {"companies": n, "spearman": round(spearman, 3),
            "mean_abs_shift": round(mean(abs(old_rank[i] - new_rank[i]) for i in common), 2),
            "largest_shifts": [{"inn": i, "old": old_rank[i], "new": new_rank[i]} for i in moved]}


def as_json(store, inn: str | None = None) -> str:
    return json.dumps(decisions(store, inn), ensure_ascii=False)

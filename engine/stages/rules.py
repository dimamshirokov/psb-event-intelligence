"""5. Правила: company_events(validated, is_valid) → triggers по config/rules.yaml.

Основное соответствие — `тип события: [триггер1, триггер2, ...]`. Дополнительно в YAML:
risk (какие триггеры — риск-сигналы), blocking (ликвидация и свежий риск блокируют продуктовые
предложения) и details (условия when по ОКВЭД, сумме, категории МСП и пояснение why).
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import yaml

from ..models import now_iso, short_hash
from ..textutil import fmt_rub
from . import ROOT, Context

log = logging.getLogger("engine.rules")
RULES_FILE = ROOT / "config" / "rules.yaml"


class Rules:
    def __init__(self, path: Path = RULES_FILE) -> None:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.source = path.name
        self.triggers: dict[str, list[str]] = cfg["triggers"]
        self.risk = set(cfg.get("risk") or [])
        b = cfg.get("blocking") or {}
        self.block_liquidating = b.get("liquidating_blocks_products", True)
        self.block_days = b.get("risk_blocks_products_days", 0)
        self.details: dict[str, dict] = cfg.get("details") or {}

    @staticmethod
    def matches(when: dict, ev: dict, c: dict) -> bool:
        okved = c.get("okved") or ""
        if "okved_prefix" in when and not okved.startswith(tuple(when["okved_prefix"])):
            return False
        if "min_amount" in when and (ev["amount"] or 0) < when["min_amount"]:
            return False
        if "msp_category" in when and c.get("msp_category") not in when["msp_category"]:
            return False
        if "min_employees" in when and (c.get("employees") or 0) < when["min_employees"]:
            return False
        if "max_age_days" in when:
            try:
                age = (datetime.now() - datetime.fromisoformat(c.get("reg_date") or "")).days
            except ValueError:
                return False
            if age > when["max_age_days"]:
                return False
        return True


def _blocker(ctx: Context, rules: Rules, ev: dict, c: dict) -> str | None:
    if rules.block_liquidating and c.get("status") == "liquidating":
        return "компания в стадии ликвидации"
    if rules.block_days:
        risk_types = [t for t, s in ctx.catalog.specs.items() if s.polarity == "risk"]
        marks = ",".join("?" * len(risk_types))
        for r in ctx.store.rows(f"SELECT event_type, event_date FROM company_events WHERE inn=? AND is_valid=1"
                                f" AND status='validated' AND event_type IN ({marks}) AND id<>?",
                                (ev["inn"], *risk_types, ev["id"])):
            try:
                days = (datetime.fromisoformat((ev["event_date"] or now_iso())[:10])
                        - datetime.fromisoformat(r["event_date"][:10])).days
            except (TypeError, ValueError):
                continue
            if 0 <= days <= rules.block_days:
                return f"действующий риск-сигнал «{ctx.catalog.label(r['event_type'])}» от {r['event_date'][:10]}"
    return None


def apply(ctx: Context, rules: Rules, ev: dict) -> tuple[list[dict], str | None]:
    c = ctx.store.company(ev["inn"]) or {}
    fmt = {"label": ctx.catalog.label(ev["event_type"]), "amount": f" на {fmt_rub(ev['amount'])}" if ev["amount"] else "",
           "okved": c.get("okved") or "—", "region": c.get("region") or "—", "source": ev["source"]}
    out, blocked, blocker = [], [], None
    for name in rules.triggers.get(ev["event_type"], []):
        det = (rules.details.get(ev["event_type"]) or {}).get(name) or {}
        if not rules.matches(det.get("when") or {}, ev, c):
            continue
        kind = "risk" if name in rules.risk else "product"
        if kind == "product":
            blocker = blocker or _blocker(ctx, rules, ev, c)
            if blocker:
                blocked.append(name)
                continue
        out.append({
            "id": "tr_" + short_hash(ev["id"], name), "event_id": ev["id"], "inn": ev["inn"],
            "event_type": ev["event_type"], "trigger": name, "kind": kind, "event_date": ev["event_date"],
            "explanation": (det.get("why") or f"{fmt['label']} → {name}").format(**fmt),
            "rule_id": det.get("id") or f"{ev['event_type']}→{name}", "rule_source": rules.source,
        })
    note = f"Офферы не выданы ({', '.join(blocked)}): {blocker}" if blocked else (
        None if out else "Ни одно правило не подошло")
    return out, note


def run(ctx: Context, limit: int = 500) -> int:
    rules = Rules()
    rows = ctx.store.rows("SELECT * FROM company_events WHERE status='validated' AND is_valid=1 AND inn IS NOT NULL"
                          " AND ruled_at IS NULL ORDER BY created_at, rowid LIMIT ?", (limit,))
    for ev in rows:
        try:
            triggers, note = apply(ctx, rules, ev)
            for t in triggers:
                ctx.store.insert("triggers", t)
            ctx.store.update("company_events", ev["id"], ruled_at=now_iso(), rules_note=note)
            ctx.count("triggers", len(triggers))  # запись в поток уходит после ранжировщика (с rank)
            if ctx.on_event:
                ctx.on_event(ev["id"])
        except Exception:
            ctx.count("rules_errors")
            log.exception("правила: ошибка на %s", ev["id"])
            ctx.store.update("company_events", ev["id"], ruled_at=now_iso(), rules_note="ошибка правил")
    return len(rows)

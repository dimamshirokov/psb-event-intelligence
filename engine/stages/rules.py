"""5. Правила: company_events(validated, is_valid) → triggers по config/rules.yaml.

Основное соответствие — `тип события: [триггер1, триггер2, ...]`. Дополнительно в YAML:
risk (какие триггеры — риск-сигналы), blocking (ликвидация и свежий риск блокируют продуктовые
предложения) и details (условия when по ОКВЭД, сумме, категории МСП и пояснение why).
"""
from __future__ import annotations

import json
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
    def failed_condition(when: dict, ev: dict, c: dict) -> str | None:
        """Первое невыполненное условие when (машинная запись «условие: требование, факт») или None."""
        okved = c.get("okved") or ""
        if "okved_prefix" in when and not okved.startswith(tuple(when["okved_prefix"])):
            return f"okved_prefix: {', '.join(when['okved_prefix'])}; у компании {okved or 'нет ОКВЭД'}"
        if "min_amount" in when and (ev["amount"] or 0) < when["min_amount"]:
            return f"min_amount: {fmt_rub(when['min_amount'])}; сумма события {fmt_rub(ev['amount']) or 'не указана'}"
        if "msp_category" in when and c.get("msp_category") not in when["msp_category"]:
            return f"msp_category: {', '.join(when['msp_category'])}; у компании {c.get('msp_category') or '—'}"
        if "min_employees" in when and (c.get("employees") or 0) < when["min_employees"]:
            return f"min_employees: {when['min_employees']}; у компании {c.get('employees') or 'нет данных'}"
        if "max_age_days" in when:
            try:
                age = (datetime.now() - datetime.fromisoformat(c.get("reg_date") or "")).days
            except ValueError:
                return f"max_age_days: {when['max_age_days']}; дата регистрации неизвестна"
            if age > when["max_age_days"]:
                return f"max_age_days: {when['max_age_days']}; компании {age} дн."
        return None

    @classmethod
    def matches(cls, when: dict, ev: dict, c: dict) -> bool:
        return cls.failed_condition(when, ev, c) is None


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


def apply(ctx: Context, rules: Rules, ev: dict) -> tuple[list[dict], str | None, str, dict]:
    """(триггеры, пояснение, код, детали). Код: triggered | rule_no_match | offers_blocked."""
    c = ctx.store.company(ev["inn"]) or {}
    fmt = {"label": ctx.catalog.label(ev["event_type"]), "amount": f" на {fmt_rub(ev['amount'])}" if ev["amount"] else "",
           "okved": c.get("okved") or "—", "region": c.get("region") or "—", "source": ev["source"]}
    out, blocked, blocker, unmet = [], [], None, []
    candidates = rules.triggers.get(ev["event_type"], [])
    for name in candidates:
        det = (rules.details.get(ev["event_type"]) or {}).get(name) or {}
        failed = rules.failed_condition(det.get("when") or {}, ev, c)
        if failed:
            unmet.append({"rule": det.get("id") or name, "trigger": name, "condition": failed})
            continue
        kind = "risk" if name in rules.risk else "product"
        if kind == "product":
            blocker = blocker or _blocker(ctx, rules, ev, c)
            if blocker:
                blocked.append({"rule": det.get("id") or name, "trigger": name})
                continue
        out.append({
            "id": "tr_" + short_hash(ev["id"], name), "event_id": ev["id"], "inn": ev["inn"],
            "event_type": ev["event_type"], "trigger": name, "kind": kind, "event_date": ev["event_date"],
            "explanation": (det.get("why") or f"{fmt['label']} → {name}").format(**fmt),
            "rule_id": det.get("id") or f"{ev['event_type']}→{name}", "rule_source": rules.source,
        })
    if out:
        return out, None, "triggered", {"unmet": unmet} if unmet else {}
    if blocked:
        names = ", ".join(f"{b['rule']} «{b['trigger']}»" for b in blocked)
        return out, f"Офферы не выданы ({names}): {blocker}", "offers_blocked", {"blocked": blocked, "blocker": blocker,
                                                                                    "unmet": unmet}
    if not candidates:
        return out, f"В config/rules.yaml нет триггеров для типа {ev['event_type']}", "rule_no_match", {"unmet": []}
    why = "; ".join(f"{u['rule']}: {u['condition']}" for u in unmet)
    return out, f"Ни одно правило не подошло — {why}", "rule_no_match", {"unmet": unmet}


def run(ctx: Context, limit: int = 500) -> int:
    rules = Rules()
    rows = ctx.store.rows("SELECT * FROM company_events WHERE status='validated' AND is_valid=1 AND inn IS NOT NULL"
                          " AND ruled_at IS NULL ORDER BY created_at, rowid LIMIT ?", (limit,))
    for ev in rows:
        try:
            triggers, note, code, detail = apply(ctx, rules, ev)
            for t in triggers:
                ctx.store.insert("triggers", t)
            ctx.store.update("company_events", ev["id"], ruled_at=now_iso(), rules_note=note, reason_code=code,
                             reason_detail={**json.loads(ev["reason_detail"] or "{}"), **detail})
            ctx.count("triggers", len(triggers))  # запись в поток уходит после ранжировщика (с rank)
            if ctx.on_event:
                ctx.on_event(ev["id"])
        except Exception:
            ctx.count("rules_errors")
            log.exception("правила: ошибка на %s", ev["id"])
            ctx.store.update("company_events", ev["id"], ruled_at=now_iso(), rules_note="ошибка правил",
                             reason_code="rules_error")
    return len(rows)

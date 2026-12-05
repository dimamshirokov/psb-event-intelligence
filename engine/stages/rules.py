"""5. Правила: company_events(validated, is_valid) → triggers по config/rules.yaml.

Основное соответствие — `тип события: [триггер1, триггер2, ...]`. Дополнительно в YAML:
risk (какие триггеры — риск-сигналы), blocking (статус ликвидации блокирует продуктовые
предложения) и details (условия when по ОКВЭД, сумме, категории МСП и пояснение why).
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path

import yaml

from ..event_intelligence import OBSERVATION_ONLY
from ..models import now_iso, short_hash
from ..textutil import fmt_rub, norm
from . import ROOT, Context

log = logging.getLogger("engine.rules")
RULES_FILE = ROOT / "config" / "rules.yaml"
_EQUIPMENT_FINANCING = re.compile(
    r"(?:привлек|получил|предоставил|одобрил)\w*[^.!?]{0,105}лизинг"
    r"|лизинговое финансировани\w*[^.!?]{0,105}позволил"
    r"|за счет[^.!?]{0,90}по программ\w* льготного лизинга"
    # заём или кредит уже получен: «привлекла … 5 млн рублей по ставке 7,9 % … для закупки оборудования»
    r"|(?:привлек|получил)\w*[^.!?]{0,120}(?:млн|млрд|тыс)\w*\.? руб\w*[^.!?]{0,80}(?:ставк|за[её]м|займ|кредит)"
    r"|(?:привлек|получил)\w*[^.!?]{0,60}(?:льготн\w* )?(?:за[её]м|займ|микрозайм|кредит)"
)


class Rules:
    def __init__(self, path: Path = RULES_FILE) -> None:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.configure(cfg, path.name)

    @classmethod
    def from_config(cls, cfg, source):
        instance = cls.__new__(cls)
        instance.configure(cfg, source)
        return instance

    def configure(self, cfg, source):
        self.source = source
        self.triggers: dict[str, list[str]] = cfg["triggers"]
        self.risk = set(cfg.get("risk") or [])
        b = cfg.get("blocking") or {}
        self.block_liquidating = b.get("liquidating_blocks_products", True)
        self.details: dict[str, dict] = cfg.get("details") or {}

    @staticmethod
    def failed_condition(when: dict, ev: dict, c: dict) -> str | None:
        """Первое невыполненное условие when (машинная запись «условие: требование, факт») или None."""
        okved = c.get("okved") or ""
        if "okved_prefix" in when and not okved.startswith(tuple(when["okved_prefix"])):
            return f"okved_prefix: {', '.join(when['okved_prefix'])}; у компании {okved or 'нет ОКВЭД'}"
        if "equipment_financed" in when:
            financed = bool(_EQUIPMENT_FINANCING.search(norm(ev.get("quote") or "")))
            if financed != when["equipment_financed"]:
                return "equipment_financed: в цитате уже указано финансирование" if financed else "equipment_financed: подтверждения финансирования нет"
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


def _blocker(rules: Rules, c: dict) -> str | None:
    if rules.block_liquidating and c.get("status") in {"liquidating","liquidated"}:
        return "компания в стадии ликвидации"
    return None


def apply(ctx: Context, rules: Rules, ev: dict, company: dict | None = None) -> tuple[list[dict], str | None, str, dict]:
    """(триггеры, пояснение, код, детали). Код: triggered | rule_no_match | offers_blocked."""
    if ev["event_type"] in OBSERVATION_ONLY:
        return [], "Наблюдение доступно в радаре возможностей", "observation_only", {}
    c = company if company is not None else (ctx.store.company(ev["inn"]) or {})
    fmt = {"label": ctx.catalog.label(ev["event_type"]), "amount": f" на {fmt_rub(ev['amount'])}" if ev["amount"] else "",
           "okved": c.get("okved") or "—", "region": c.get("region") or "—", "source": ev["source"]}
    out, blocked, blocker, unmet = [], [], None, []
    candidates = rules.triggers.get(ev["event_type"], [])
    for name in candidates:
        det = (rules.details.get(ev["event_type"]) or {}).get(name) or {}
        if ev["source"] == "tenderguru" and det.get("id") == "P-CONTRACT-SAVE":
            unmet.append({"rule": det["id"], "trigger": name, "condition": "В контракте нет подтверждения свободной ликвидности"})
            continue
        failed = rules.failed_condition(det.get("when") or {}, ev, c)
        if failed:
            unmet.append({"rule": det.get("id") or name, "trigger": name, "condition": failed})
            continue
        kind = "risk" if name in rules.risk else "product"
        if kind == "product":
            blocker = blocker or _blocker(rules, c)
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
        note = None
        if any(t["kind"] == "product" for t in out):
            risk_types = [k for k, spec in ctx.catalog.specs.items() if spec.polarity == "risk"]
            has_risk = ctx.store.rows(
                "SELECT 1 FROM company_events WHERE inn=? AND is_valid=1 AND event_type IN ("
                + ",".join("?" for _ in risk_types) + ") LIMIT 1", (ev["inn"], *risk_types),
            )
            if has_risk:
                note = "Проверить риски перед предложением"
        return out, note, "triggered", {"unmet": unmet} if unmet else {}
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
    if ctx.store.rows("SELECT 1 FROM company_review_queue LIMIT 1"):
        with ctx.store.transaction():
            condition = "c.is_msp=0"
            if rules.block_liquidating:
                condition += " OR c.status IN ('liquidating','liquidated')"
            ctx.store._x("UPDATE triggers SET status='blocked',rank=NULL WHERE kind='product' AND status='active' "
                         "AND inn IN (SELECT c.inn FROM company_review_queue q JOIN companies c ON q.inn=c.inn "
                         f"WHERE {condition})")
            ctx.store._x("DELETE FROM company_review_queue")
    rows = ctx.store.rows("SELECT * FROM company_events INDEXED BY ix_ce_rules_wait WHERE status='validated' AND is_valid=1 AND inn IS NOT NULL"
                          " AND ruled_at IS NULL ORDER BY created_at, rowid LIMIT ?", (limit,))
    for ev in rows:
        try:
            with ctx.store.transaction():
                company = ctx.store.company(ev["inn"]) or {}
                enrichment = {k:company.get(k) for k in (
                    "name","ogrn","region","okved","msp_category","employees","status","checked_at",
                )}
                triggers, note, code, detail = apply(ctx, rules, ev, company)
                for t in triggers:
                    ctx.store.insert("triggers", t)
                if ev["source"] == "fns_debt":
                    ctx.store._x("UPDATE triggers SET status='superseded',rank=NULL WHERE inn=? AND kind='risk'"
                                 " AND status='active' AND event_id IN (SELECT id FROM company_events WHERE inn=?"
                                 " AND source='fns_debt' AND event_date < (SELECT MAX(event_date) FROM company_events"
                                 " WHERE inn=? AND source='fns_debt' AND is_valid=1))", (ev["inn"],)*3)
                ctx.store.update("company_events", ev["id"], ruled_at=now_iso(), rules_note=note, reason_code=code,
                                 enrichment=enrichment,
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

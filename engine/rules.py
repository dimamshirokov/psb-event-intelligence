"""Правила триггеров: событие + контекст компании → продуктовые триггеры и риск-сигналы."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .extract import Catalog
from .models import Event, Trigger
from .store import Store
from .textutil import fmt_rub

ROOT = Path(__file__).resolve().parent.parent


class RuleEngine:
    def __init__(self, store: Store, catalog: Catalog) -> None:
        self.store = store
        self.label_of = catalog.label
        self.risk_types = [t for t, s in catalog.specs.items() if s.polarity == "risk"]
        self.rules = json.loads((ROOT / "config" / "rules.json").read_text(encoding="utf-8"))["rules"]
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        self.context_days = settings["rules"]["risk_context_days"]

    def _matches(self, rule: dict, ev: Event) -> bool:
        if ev.type not in rule["event_types"]:
            return False
        w = rule.get("when", {})
        c = ev.company or {}
        okved = c.get("okved") or ""
        if "okved_prefix" in w and not okved.startswith(tuple(w["okved_prefix"])):
            return False
        if "min_amount" in w and (ev.amount or 0) < w["min_amount"]:
            return False
        if "msp_category" in w and c.get("msp_category") not in w["msp_category"]:
            return False
        if "max_age_days" in w and (c.get("age_days") is None or c["age_days"] > w["max_age_days"]):
            return False
        if "min_employees" in w and (c.get("employees") or 0) < w["min_employees"]:
            return False
        return True

    def _risk_context(self, ev: Event) -> str | None:
        when = datetime.fromisoformat(ev.date[:10])
        for e in self.store.events_for(ev.inn, self.risk_types):
            if e["status"] == "confirmed" and 0 <= (when - datetime.fromisoformat(e["date"][:10])).days <= self.context_days:
                return f"действующий риск-сигнал «{self.label_of(e['type'])}» от {e['date'][:10]}"
        return None

    def apply(self, ev: Event) -> tuple[list[Trigger], list[str]]:
        """Вернуть сработавшие триггеры и пояснения по заблокированным правилам."""
        triggers: list[Trigger] = []
        blocked: list[str] = []
        blocker = None
        ctx = {
            "label": self.label_of(ev.type),
            "amount": f" на {fmt_rub(ev.amount)}" if ev.amount else "",
            "okved": (ev.company or {}).get("okved") or "—",
            "region": (ev.company or {}).get("region") or "—",
            "source": ev.source,
        }
        for rule in self.rules:
            if not self._matches(rule, ev):
                continue
            if rule["kind"] == "product":
                blocker = "компания в стадии ликвидации" if ev.company.get("status") in {"liquidating", "liquidated"} else None
                if blocker:
                    blocked.append(rule["id"])
                    continue
            triggers.append(Trigger(rule["kind"], rule["product"], rule["id"], rule["why"].format(**ctx)))
        notes = [f"Офферы не выданы ({', '.join(blocked)}): {blocker}"] if blocked else []
        if any(t.kind == "product" for t in triggers):
            risk = self._risk_context(ev)
            if risk:
                notes.append("Перед обсуждением продукта проверить " + risk)
        return triggers, notes

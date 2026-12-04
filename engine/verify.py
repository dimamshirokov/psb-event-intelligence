"""Проверка достоверности: доверие к источникам, подтверждение, дубли, опровержения.

Уверенность события считается как noisy-OR по независимым источникам:
    conf = 1 - Π(1 - trust_i)
Слухи не участвуют в подтверждении событий.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .models import Event
from .store import Store
from .textutil import norm

SETTINGS = Path(__file__).resolve().parent.parent / "config" / "settings.json"


@dataclass
class Verdict:
    action: str  # confirmed | corroborated | duplicate | pending | rejected | retract
    event: Event
    retracted: list[dict] | None = None  # события, по которым надо отозвать сигнал


def _day(iso: str) -> datetime:
    return datetime.fromisoformat(iso[:10])


class Verifier:
    def __init__(self, store: Store, settings: dict | None = None) -> None:
        self.store = store
        cfg = settings or json.loads(SETTINGS.read_text(encoding="utf-8"))["verification"]
        self.trust_by_source: dict[str, float] = cfg["trust_by_source"]
        self.trust_by_type: dict[str, float] = cfg["trust_by_source_type"]
        self.hedge_factor: float = cfg["hedge_factor"]
        self.threshold: float = cfg["confirm_threshold"]
        self.window: int = cfg["dedup_window_days"]
        self.official = set(cfg["official_source_types"])

    def trust(self, source: str, source_type: str, hedged: bool) -> float:
        t = self.trust_by_source.get(source, self.trust_by_type.get(source_type, 0.4))
        return round(t * (self.hedge_factor if hedged else 1.0), 3)

    def confidence(self, sources: list[dict]) -> float:
        best: dict[str, float] = {}  # один источник (РБК) дважды — не независимое подтверждение
        for s in sources:
            best[s["source"]] = max(best.get(s["source"], 0.0), s["trust"])
        miss = 1.0
        for t in best.values():
            miss *= 1.0 - t
        return round(1.0 - miss, 3)

    def _related(self, ev: Event) -> list[dict]:
        out = []
        for e in self.store.events_for(ev.inn, [ev.type]):
            if e["id"] == ev.id:
                continue
            if abs((_day(e["date"]) - _day(ev.date)).days) > self.window:
                continue
            if ev.ref or e.get("ref"):
                same = bool(ev.ref and norm(ev.ref) == norm(e.get("ref") or ""))
            else:
                same = norm(ev.title).strip() == norm(e["title"]).strip() and norm(ev.description) == norm(e["description"])
            if same and e.get("assertion_status", "reported") != "rumor":
                out.append(e)
        return out

    def verify(self, ev: Event) -> Verdict:
        src = ev.sources[0]
        src["trust"] = self.trust(ev.source, ev.source_type, ev.hedged)
        if ev.assertion_status == "rumor":
            ev.status = "pending"
            ev.reasons.append("Неподтверждённое сообщение. Исключено из расчёта сигналов.")
            return Verdict("pending", ev)
        related = self._related(ev)
        official = ev.source_type in self.official

        if ev.negated:
            ev.status, ev.confidence = "rejected", 0.0
            ev.reasons.append(f"Источник {ev.source} опровергает событие")
            hit = [e for e in related if e["status"] in ("pending", "confirmed")]
            for e in hit:
                e["status"] = "rejected"
                e["reasons"].append(f"Опровергнуто: {ev.source}, {ev.date[:10]} — {ev.title}")
            return Verdict("retract" if hit else "rejected", ev, hit)

        denials = [e for e in related if e["negated"]]
        if denials and not official:
            ev.status = "rejected"
            ev.reasons.append("Противоречит более раннему опровержению — сигнал не формируется")
            return Verdict("rejected", ev)

        alive = [e for e in related if e["status"] in ("pending", "confirmed")
                 and e.get("assertion_status", "reported") == ev.assertion_status]
        if alive:
            base = alive[0]
            if any(s["doc_id"] == src["doc_id"] for s in base["sources"]):
                return Verdict("duplicate", Event(**base))
            base["sources"].append(src)
            was = base["status"]
            base["confidence"] = self.confidence(base["sources"])
            if was == "confirmed":
                base["reasons"].append(f"Дубль: то же событие в источнике {ev.source}")
                return Verdict("duplicate", Event(**base))
            if base["confidence"] >= self.threshold:
                base["status"] = "confirmed"
                base["reasons"].append(
                    f"Подтверждено вторым источником ({ev.source}), уверенность {base['confidence']:.2f}"
                )
                return Verdict("corroborated", Event(**base))
            base["reasons"].append(f"Ещё один источник ({ev.source}), уверенность {base['confidence']:.2f}")
            return Verdict("pending", Event(**base))

        ev.confidence = self.confidence(ev.sources)
        if ev.confidence >= self.threshold:
            ev.status = "confirmed"
            kind = "официальный источник" if official else "источник"
            ev.reasons.append(f"{kind} {ev.source}, уверенность {ev.confidence:.2f}")
            return Verdict("confirmed", ev)
        ev.status = "pending"
        why = "неуверенная формулировка, " if ev.hedged else ""
        ev.reasons.append(f"Ждёт подтверждения: {why}уверенность {ev.confidence:.2f} < {self.threshold}")
        return Verdict("pending", ev)

"""Конвейер: Источник → Извлечение → Идентификация ИНН → Проверка → Правила → Выход."""
from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from .extract import Catalog, Extractor
from .models import Document, Event, Trigger, now_iso, short_hash
from .resolve import Resolver
from .rules import RuleEngine
from .store import Store
from .verify import Verifier

log = logging.getLogger("engine")
ROOT = Path(__file__).resolve().parent.parent


def load_settings() -> dict:
    return json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))


class Engine:
    def __init__(self, store: Store, notifiers: list | None = None, on_event=None, online=None) -> None:
        self.store = store
        self.catalog = Catalog()
        self.extractor = Extractor(self.catalog)
        self.resolver = Resolver(store, online)
        self.verifier = Verifier(store)
        self.rules = RuleEngine(store, self.catalog)
        self.notifiers = notifiers or []
        self.on_event = on_event or (lambda ev: None)  # для живого журнала обработки в дашборде
        self.stats: Counter = Counter()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------------
    def ingest(self, docs: list[Document]) -> list[dict]:
        records: list[dict] = []
        with self._lock:
            for doc in docs:
                try:
                    records += self._process(doc)
                except Exception:  # один сбойный документ (в т.ч. занятая БД) не останавливает поток
                    self.stats["document_errors"] += 1
                    log.exception("ошибка обработки документа %s (%s)", doc.id, doc.title[:80])
        return records

    def _process(self, doc: Document) -> list[dict]:
        self.stats["documents"] += 1
        if not self.store.add_document(doc):
            self.stats["duplicate_documents"] += 1
            return []
        if doc.meta.get("upsert_company"):  # реестровый коннектор сообщил о новой/изменённой компании
            self.store.upsert_companies([doc.meta["upsert_company"]])
            self.resolver.refresh()
        events = self.extractor.extract(doc)
        if not events:
            self.stats["irrelevant_documents"] += 1
            return []
        text = f"{doc.title}. {doc.text}"
        records: list[dict] = []
        for raw in events:
            for ev in self.resolver.resolve(raw, text, self.catalog.polarity(raw.type)):
                records += self._handle(ev)
        return records

    def _handle(self, ev: Event) -> list[dict]:
        self.stats["events"] += 1
        if ev.status in ("unresolved", "not_msp"):
            return self._finish(ev, ev.status)

        v = self.verifier.verify(ev)
        out: list[dict] = []
        if v.action == "retract":
            for old in map(lambda e: Event(**e), v.retracted or []):
                self._finish(old, "rejected")
                if self.store.has_record_for(old.id):
                    out.append(self._emit(old, [], "retraction"))
            self._finish(v.event, "rejected")
            return out
        if v.action not in ("confirmed", "corroborated"):
            return self._finish(v.event, v.action)

        ev = v.event
        if ev.type == "LIQUIDATION" and ev.inn:
            self._mark_liquidating(ev.inn)
            ev.company["status"] = "liquidating"
        triggers, notes = self.rules.apply(ev)
        ev.reasons += notes
        if triggers:
            out.append(self._emit(ev, triggers, "signal"))
        else:
            ev.status = "suppressed"
            if not notes:
                ev.reasons.append("Ни одно правило триггеров не подошло")
        self._finish(ev, ev.status)
        return out

    def _finish(self, ev: Event, stat: str) -> list[dict]:
        self.stats[f"events_{stat}"] += 1
        self.store.save_event(ev)
        self.on_event(self.event_view(asdict(ev)))
        return []

    def _mark_liquidating(self, inn: str) -> None:
        c = self.store.company(inn)
        if c:
            c["status"] = "liquidating"
            self.store.upsert_companies([c])

    # ------------------------------------------------------------------------
    def event_view(self, e: dict) -> dict:
        return {**e, "label": self.catalog.label(e["type"]), "polarity": self.catalog.polarity(e["type"])}

    def _emit(self, ev: Event, triggers: list[Trigger], record_type: str) -> dict:
        c = ev.company or {}
        rec = {
            "record_id": "rec_" + short_hash(ev.id, record_type),
            "record_type": record_type,  # signal | retraction
            "emitted_at": now_iso(),
            "inn": ev.inn,
            "company": {k: c.get(k) for k in ("name", "okved", "region", "msp_category", "employees", "status")},
            "event": {
                "id": ev.id,
                "type": ev.type,
                "label": self.catalog.label(ev.type),
                "polarity": self.catalog.polarity(ev.type),
                "title": ev.title,
                "description": ev.description,
                "date": ev.date,
                "amount": ev.amount,
                "confidence": ev.confidence,
                "sources": [{"source": s["source"], "url": s.get("url", "")} for s in ev.sources],
                "reasons": ev.reasons,
            },
            "triggers": [asdict(t) for t in triggers],
        }
        self.store.add_record(rec)
        self.stats[f"records_{record_type}"] += 1
        for notify in self.notifiers:
            try:
                notify(rec)
            except Exception:  # один сломанный канал не должен останавливать остальные
                log.exception("notifier failed")
        return rec

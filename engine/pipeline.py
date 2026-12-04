"""Конвейер: Источник → Извлечение → Идентификация ИНН → Проверка → Правила → Выход."""
from __future__ import annotations

import json
import logging
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from .extract import Catalog, Extractor, assertion_status
from .llm import Models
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
    def __init__(self, store: Store, notifiers: list | None = None, on_event=None, online=None,
                 models: Models | None = None, workers: int = 4) -> None:
        self.store = store
        self.models = models or Models()
        self.workers = workers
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
        with self._lock:
            batch = {}
            for doc in docs:
                self.stats["documents"] += 1
                if doc.id in batch or (not self.store.add_document(doc, "queued")
                                       and self.store.document_status(doc.id) == "done"):
                    self.stats["duplicate_documents"] += 1
                    continue
                batch[doc.id] = doc
            return self._run(list(batch.values()))

    def retry_pending(self):
        with self._lock:
            return self._run(self.store.pending_documents())

    def _run(self, docs):
        records = []
        if not docs:
            return records
        with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="psb-doc") as pool:
            jobs = [(doc, pool.submit(self.models.extract, doc, self.extractor)) for doc in docs]
            # Порядок входа важен: отзыв должен идти за сигналом, а обновление реестра — перед поиском.
            for doc, job in jobs:
                views = []
                before = self.stats.copy()
                try:
                    events = job.result()
                    with self.store.transaction():
                        result = self._process(doc, events, views)
                        self.store.mark_document(doc.id, "done")
                except Exception as exc:
                    self.stats.clear()
                    self.stats.update(before)
                    self.resolver.refresh()
                    self.store.mark_document(doc.id, "failed", type(exc).__name__)
                    self.stats["document_errors"] += 1
                    log.warning("Документ %s отложен (%s)", doc.id, type(exc).__name__)
                    continue
                for view in views:
                    try:
                        self.on_event(view)
                    except Exception:
                        log.exception("Ошибка публикации в журнал")
                for rec in result:
                    self._deliver(rec)
                records.extend(result)
        return records

    def _process(self, doc: Document, events, views) -> list[dict]:
        if doc.meta.get("upsert_company"):  # реестровый коннектор сообщил о новой/изменённой компании
            self.store.upsert_companies([doc.meta["upsert_company"]])
            self.resolver.refresh()
        if not events:
            self.stats["irrelevant_documents"] += 1
            return []
        text = f"{doc.title}. {doc.text}"
        records: list[dict] = []
        for raw in events:
            if assertion_status(text) == "rumor" or raw.assertion_status == "rumor":
                self.stats["events"] += 1
                raw.assertion_status = "rumor"
                raw.status = "pending"
                raw.reasons.append("Слух. Компания и продукты не анализируются до появления фактов.")
                self._finish(raw, "pending", views)
                continue
            subject_text = raw.description if raw.extraction_method == "local_model" and raw.type != "INDUSTRY_SUPPORT" else text
            for ev in self.resolver.resolve(raw, subject_text, self.catalog.polarity(raw.type)):
                records += self._handle(ev, views)
        return records

    def _handle(self, ev: Event, views) -> list[dict]:
        self.stats["events"] += 1
        if ev.status in ("unresolved", "not_msp"):
            return self._finish(ev, ev.status, views)

        v = self.verifier.verify(ev)
        out: list[dict] = []
        if v.action == "retract":
            for old in map(lambda e: Event(**e), v.retracted or []):
                self._finish(old, "rejected", views)
                if self.store.has_record_for(old.id):
                    out.append(self._emit(old, [], "retraction"))
            self._finish(v.event, "rejected", views)
            return out
        if v.action not in ("confirmed", "corroborated"):
            return self._finish(v.event, v.action, views)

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
        self._finish(ev, ev.status, views)
        return out

    def _finish(self, ev: Event, stat: str, views) -> list[dict]:
        self.stats[f"events_{stat}"] += 1
        self.store.save_event(ev)
        views.append(self.event_view(asdict(ev)))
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
                "score_kind": "source_trust_heuristic",
                "assertion_status": ev.assertion_status,
                "subject_role": ev.subject_role,
                "extraction_method": ev.extraction_method,
                "evidence": ev.evidence or [ev.description],
                "region_targets": ev.region_targets,
                "effective_at": ev.effective_at,
                "conditions": ev.conditions,
                "sources": [{"source": s["source"], "url": s.get("url", "")} for s in ev.sources],
                "reasons": ev.reasons,
            },
            "triggers": [asdict(t) for t in triggers],
        }
        self.store.add_record(rec)
        self.stats[f"records_{record_type}"] += 1
        return rec

    def _deliver(self, rec):
        if self.models.cloud and rec["record_type"] == "signal":
            try:
                question = self.models.manager_question(rec)
                rec["manager_question"] = question
            except Exception as exc:
                self.stats["brief_errors"] += 1
                log.warning("Вопрос менеджеру недоступен (%s)", type(exc).__name__)
            if "manager_question" in rec:
                try:
                    self.store.add_record(rec)
                except Exception:
                    log.exception("Не удалось сохранить вопрос менеджеру")
        for notify in self.notifiers:
            try:
                notify(rec)
            except Exception:  # один сломанный канал не должен останавливать остальные
                log.exception("notifier failed")
        return rec

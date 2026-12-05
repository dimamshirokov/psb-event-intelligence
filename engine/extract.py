"""Извлечение событий из документа.

Два пути:
* структурные источники (реестры, суды, ФССП, закупки, вакансии) уже несут тип
  события в ``meta.event_type`` — коннектор знает, что означает запись;
* текстовые источники (новости, ручной ввод) разбираются правилами из
  ``config/events.yaml``: шаблоны событий, опровержений и неуверенных формулировок.
"""
from __future__ import annotations

import yaml
import re
from dataclasses import dataclass
from pathlib import Path

from .models import Document, Event
from .textutil import find_amount, norm

CONFIG = Path(__file__).resolve().parent.parent / "config" / "events.yaml"


@dataclass
class EventSpec:
    type: str
    label: str
    polarity: str
    patterns: list[re.Pattern]
    industry: bool = False
    suppressed_by: tuple[str, ...] = ()
    refine: tuple[re.Pattern, str] | None = None
    requires: re.Pattern | None = None  # без этого шаблона в тексте событие не засчитывается


class Catalog:
    def __init__(self, path: Path = CONFIG) -> None:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.denial = [re.compile(p) for p in cfg["denial_patterns"]]
        self.hedge = [re.compile(p) for p in cfg["hedge_patterns"]]
        self.specs: dict[str, EventSpec] = {}
        for e in cfg["events"]:
            refine = None
            if e.get("refine"):
                refine = (re.compile(e["refine"]["pattern"]), e["refine"]["type"])
            self.specs[e["type"]] = EventSpec(
                type=e["type"],
                label=e["label"],
                polarity=e["polarity"],
                patterns=[re.compile(p) for p in e["patterns"]],
                industry=e.get("industry", False),
                suppressed_by=tuple(e.get("suppressed_by", ())),
                refine=refine,
                requires=re.compile(e["requires"]) if e.get("requires") else None,
            )

    def label(self, event_type: str) -> str:
        spec = self.specs.get(event_type)
        return spec.label if spec else event_type

    def polarity(self, event_type: str) -> str:
        spec = self.specs.get(event_type)
        return spec.polarity if spec else "sales"


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def source_text(title: str, text: str) -> str:
    """Текст документа, в котором ищутся события и цитаты (заголовок + текст)."""
    return f"{title}. {text}" if text else title


class Extractor:
    def __init__(self, catalog: Catalog | None = None) -> None:
        self.catalog = catalog or Catalog()

    def extract(self, doc: Document) -> list[Event]:
        if doc.meta.get("event_type"):
            return [self._structured(doc)]
        return self._from_text(doc)

    # --- структурные источники -------------------------------------------------
    def _structured(self, doc: Document) -> Event:
        m = doc.meta
        etype = m["event_type"]
        spec = self.catalog.specs.get(etype)
        full = norm(f"{doc.title}. {doc.text}")
        if spec and spec.refine and spec.refine[0].search(full):
            etype = spec.refine[1]
        return Event(
            type=etype,
            doc_id=doc.id,
            source=doc.source,
            source_type=doc.source_type,
            title=doc.title,
            description=doc.text or doc.title,
            date=m.get("event_date") or doc.published_at,
            url=doc.url,
            inn=m.get("inn"),
            company_name=m.get("company"),
            amount=m.get("amount") or find_amount(doc.text),
            ref=m.get("ref"),
            okved_targets=m.get("okved_targets", []),
            negated=bool(m.get("negated")),
            quote=m.get("quote") or doc.title,
        )

    # --- текст ------------------------------------------------------------------
    def _from_text(self, doc: Document) -> list[Event]:
        raw = source_text(doc.title, doc.text)
        full = norm(raw)
        originals = _sentences(raw)  # цитата берётся из исходного текста, сопоставление — по нормализованному
        events: list[Event] = []
        for spec in self.catalog.specs.values():
            quote = next((s for s in originals if any(p.search(norm(s)) for p in spec.patterns)), None)
            if quote is None or (spec.requires and not spec.requires.search(full)):
                continue
            hit = norm(quote)
            etype = spec.type
            if spec.refine and spec.refine[0].search(full):
                etype = spec.refine[1]
            if any(e.type == etype for e in events):
                continue
            # опровержение / неуверенность оцениваем по предложению с событием и заголовку
            scope = f"{norm(doc.title)} {hit}"
            events.append(
                Event(
                    type=etype,
                    doc_id=doc.id,
                    source=doc.source,
                    source_type=doc.source_type,
                    title=doc.title,
                    description=(doc.text or doc.title)[:600],
                    date=doc.published_at,
                    url=doc.url,
                    inn=doc.meta.get("inn"),
                    company_name=doc.meta.get("company"),
                    amount=find_amount(hit),
                    okved_targets=doc.meta.get("okved_targets", []),
                    negated=any(p.search(scope) for p in self.catalog.denial
                                if etype != "CONTRACT_TERMINATION" or p.pattern != "расторг"),
                    hedged=any(p.search(scope) for p in self.catalog.hedge),
                    quote=quote,
                )
            )
        # «заключил контракт по итогам тендера» — это победа в тендере, не отдельное событие
        found = {e.type for e in events}
        return [e for e in events if not (e.type in self.catalog.specs and found.intersection(self.catalog.specs[e.type].suppressed_by))]

"""Структуры данных движка: документ → событие → сигнал."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def short_hash(*parts: object) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class Document:
    """Сырой документ из открытого источника (новость, запись реестра, закупка...)."""

    source: str  # rbc, ria, egrul, msp, kad, fssp, zakupki, hh, manual
    source_type: str  # news | registry | court | fssp | procurement | vacancies | manual
    title: str
    text: str = ""
    url: str = ""
    published_at: str = field(default_factory=now_iso)
    meta: dict = field(default_factory=dict)  # структурные поля источника: inn, amount, okved...

    @property
    def id(self) -> str:
        return short_hash(self.source, self.url or "", self.title, self.text)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


@dataclass
class Event:
    """Значимое событие, извлечённое из документа и привязанное (или нет) к компании."""

    type: str
    doc_id: str
    source: str
    source_type: str
    title: str
    description: str
    date: str
    url: str = ""
    inn: str | None = None
    company_name: str | None = None
    amount: float | None = None
    ref: str | None = None  # номер закупки / дела / ИП — для точной дедупликации
    okved_targets: list[str] = field(default_factory=list)  # для отраслевых событий
    negated: bool = False  # документ опровергает событие
    hedged: bool = False  # формулировка «по слухам», «может», «планирует»
    assertion_status: str = "reported"  # reported | planned | rumor | proposal | adopted | effective
    extraction_method: str = "rules"
    subject_role: str | None = None
    evidence: list[str] = field(default_factory=list)
    region_targets: list[str] = field(default_factory=list)
    effective_at: str | None = None
    conditions: list[str] = field(default_factory=list)
    confidence: float = 0.0
    status: str = "new"  # new | pending | confirmed | rejected | duplicate | unresolved | suppressed
    reasons: list[str] = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)
    company: dict = field(default_factory=dict)  # обогащение из реестра
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            self.id = "ev_" + short_hash(self.doc_id, self.type, self.inn, self.title,
                                         self.description, self.ref, self.company_name)
        if not self.sources:
            self.sources = [{"source": self.source, "type": self.source_type, "url": self.url, "doc_id": self.doc_id}]


@dataclass
class Trigger:
    kind: str  # product | risk
    name: str
    rule_id: str
    why: str

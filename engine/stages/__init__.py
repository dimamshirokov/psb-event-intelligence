"""Стадии конвейера по схеме Scheduler. Стадии связаны только таблицами БД и статусами:

    collector  источники            → raw_news(status=new)
    parser     raw_news(new)         → company_events(pending), raw_news → processed   [LLM | правила]
    mapper     company_events(pending) → mapped | not_found                            [реестр МСП, ЕГРЮЛ]
    validator  company_events(mapped)  → validated (is_valid, validation_reason)       [другие источники]
    rules      company_events(validated, is_valid) → triggers                          [config/rules.yaml]
    ranker     triggers(score is null) → score, rank

Каждая стадия — функция run(ctx, limit) → число обработанных записей; её можно перезапускать
независимо: она берёт следующую порцию записей в нужном статусе.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..extract import Catalog
from ..store import Store

ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger("engine.stages")


def load_settings() -> dict:
    return json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))


@dataclass
class Context:
    store: Store
    sources: list = field(default_factory=list)  # коннекторы для сборщика
    online: object | None = None  # FnsClient: ЕГРЮЛ, реестр МСП, pb.nalog
    llm: object | None = None  # LLMClient или None → правила
    notifiers: list = field(default_factory=list)
    on_event: object | None = None  # callback(dict) для живого журнала дашборда
    settings: dict = field(default_factory=load_settings)
    catalog: Catalog = field(default_factory=Catalog)
    stats: dict = field(default_factory=dict)

    _resolver: object | None = None

    def resolver(self):
        """Идентификация компаний (общая для маппера), создаётся один раз."""
        if self._resolver is None:
            from ..resolve import Resolver

            self._resolver = Resolver(self.store, self.online)
        return self._resolver

    def count(self, key: str, n: int = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + n

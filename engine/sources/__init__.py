"""Коннекторы к открытым источникам. Каждый возвращает список Document."""
from __future__ import annotations

import json
from pathlib import Path

from .base import Source
from .demo import DemoSource
from .fns_watch import FnsStatusSource
from .hh import HhVacanciesSource
from .rss import RssSource
from .zakupki import ZakupkiContractsSource

ROOT = Path(__file__).resolve().parents[2]


def build_sources(names: list[str] | None = None) -> list[Source]:
    """Собрать коннекторы из config/sources.json (включённые или перечисленные явно)."""
    cfg = json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))["sources"]
    out: list[Source] = []
    for c in cfg:
        if names is not None and c["name"] not in names:
            continue
        if names is None and not c.get("enabled"):
            continue
        kind = c["kind"]
        if kind == "demo":
            out.append(DemoSource(c["name"], ROOT / c["path"], batch=c.get("batch", 2)))
        elif kind == "rss":
            out.append(RssSource(c["name"], c["url"]))
        elif kind == "hh":
            out.append(HhVacanciesSource(c["name"], c.get("min_growth", 0.3), c.get("min_delta", 5),
                                         per_poll=c.get("per_poll", 40)))
        elif kind == "zakupki":
            out.append(ZakupkiContractsSource(c["name"], c["url"], per_poll=c.get("per_poll", 60),
                                              min_amount=c.get("min_amount", 1_000_000)))
        elif kind == "fns_status":
            out.append(FnsStatusSource(c["name"], per_poll=c.get("per_poll", 30)))
    return out


__all__ = ["Source", "DemoSource", "RssSource", "HhVacanciesSource", "FnsStatusSource", "ZakupkiContractsSource",
           "build_sources"]

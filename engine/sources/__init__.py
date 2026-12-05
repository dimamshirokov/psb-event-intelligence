"""Коннекторы к открытым источникам. Каждый возвращает список Document."""
from __future__ import annotations

import yaml
from pathlib import Path

from .base import Source
from .company_news import CompanyNewsSource
from .demo import DemoSource
from .debt import DebtSource
from .fedresurs import FedresursSource
from .fns_watch import FnsStatusSource
from .legislation import LegislationSource
from .niche import NicheSource
from .hh import HhVacanciesSource
from .press import DevelopmentNewsSource
from .rss import RssSource
from .procurement import SprosRadar, TenderGuru
from .support import SupportSource
from .tavily import TavilySource
from .work_russia import WorkRussiaSource
from .zakupki import ZakupkiContractsSource

ROOT = Path(__file__).resolve().parents[2]


def build_sources(names: list[str] | None = None) -> list[Source]:
    """Собрать коннекторы из config/sources.yaml (включённые или перечисленные явно)."""
    cfg = yaml.safe_load((ROOT / "config" / "sources.yaml").read_text(encoding="utf-8"))
    news_window_days = cfg.get("news_window_days", 30)
    out: list[Source] = []
    for c in cfg["sources"]:
        if names is not None and c["name"] not in names:
            continue
        if names is None and not c.get("enabled"):
            continue
        kind = c["kind"]
        if kind == "fns_debt":
            out.append(DebtSource(c.get("members_per_poll", 1)))
        elif kind == "company_news":
            out.append(CompanyNewsSource(revisit_days=c["revisit_days"], window_days=news_window_days))
        elif kind == "fedresurs":
            out.append(FedresursSource(limit=c["per_poll"]))
        elif kind == "laws":
            out.append(LegislationSource(pages_per_poll=c["pages_per_poll"], window_days=c["window_days"], history=c["history"]))
        elif kind == "demo":
            out.append(DemoSource(c["name"], ROOT / c["path"], batch=c.get("batch", 2)))
        elif kind == "rss":
            out.append(RssSource(c["name"], c["url"], limit=c.get("per_poll"), window_days=news_window_days))
        elif kind == "development_news":
            out.append(DevelopmentNewsSource(c["name"], limit=c["per_poll"],
                                             archive_pages=c.get("pages_per_poll", 1), window_days=news_window_days))
        elif kind == "niche_html":
            out.append(NicheSource(c, window_days=news_window_days))
        elif kind == "work_russia":
            out.append(WorkRussiaSource(per_poll=c["per_poll"], min_delta=c["min_delta"], min_growth=c["min_growth"]))
        elif kind == "sprosradar":
            out.append(SprosRadar(pages=c.get("pages_per_poll", 2)))
        elif kind == "tenderguru":
            out.append(TenderGuru(pages=c.get("pages_per_poll", 2)))
        elif kind == "fns_support":
            out.append(SupportSource(c.get("members_per_poll", 5), c.get("window_days", 45)))
        elif kind == "tavily":
            out.append(TavilySource(c["tasks"], c.get("per_poll", 3), c.get("daily_limit", 12),
                                    window_days=news_window_days, verification_domains=c.get("verification_domains", ())))
        elif kind == "hh":
            out.append(HhVacanciesSource(c["name"], c.get("min_growth", 0.3), c.get("min_delta", 5),
                                         per_poll=c.get("per_poll", 40)))
        elif kind == "zakupki":
            out.append(ZakupkiContractsSource(c["name"], c["url"], per_poll=c.get("per_poll", 60),
                                              min_amount=c.get("min_amount", 1_000_000)))
        elif kind == "fns_status":
            out.append(FnsStatusSource(c["name"], per_poll=c.get("per_poll", 30)))
        else:
            raise ValueError(f"Неизвестный вид источника {kind}")
        out[-1].interval = c["interval_seconds"]
    return out


__all__ = ["Source", "DemoSource", "RssSource", "HhVacanciesSource", "FnsStatusSource", "ZakupkiContractsSource",
           "build_sources"]

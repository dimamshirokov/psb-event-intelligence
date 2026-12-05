"""Реестр источников пилота 2.0 (ТЗ 3.3): описание из config/sources.yaml и фактическое состояние из БД.

Для каждого источника: ниша, регион, вид, ожидаемые события, режим получения (список и полный текст),
интервал опроса, состояние (status, last_success, ошибка, отказы), курсор (сохранённые карточки, шаблон
дат newsworker, дрейф), объём и результативность: документы, события, уникальные проверенные пары
ИНН + продукт на 100 документов. Знаменатель 0 — значение None (N/A), а не 0 %."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from .oss import fulltext, newsworker_listing

ROOT = Path(__file__).resolve().parents[1]
STRUCTURED = {"fns_debt", "fns_status", "fns_support", "work_russia", "sprosradar", "tenderguru", "zakupki", "hh",
              "laws", "fedresurs"}


def _fetch_mode(spec: dict) -> dict:
    kind = spec["kind"]
    if kind == "niche_html":
        listing = spec.get("listing", "auto")
        text = spec.get("fulltext", "auto")
        return {"listing": "newsworker" if listing in ("auto", "newsworker") and newsworker_listing.available() else "links",
                "fulltext": "trafilatura" if text in ("auto", "trafilatura") and fulltext.available() else "selectors"}
    if kind in STRUCTURED:
        return {"listing": "api_or_registry", "fulltext": "structured"}
    if kind == "rss":
        return {"listing": "rss", "fulltext": "rss+article" if spec["name"] in ("cnews", "agroinvestor") else "rss"}
    return {"listing": kind, "fulltext": "selectors"}


def registry(store, config_path: Path | None = None, *, specs=None, since=None, until=None) -> list[dict]:
    if specs is None:
        specs = yaml.safe_load((config_path or ROOT / "config" / "sources.yaml").read_text(encoding="utf-8"))["sources"]
    counts = {r["source"]: r for r in store.rows(
        """SELECT r.source, COUNT(DISTINCT r.id) documents, MAX(r.fetched_at) last_document,
                  COUNT(DISTINCT e.id) events,
                  COUNT(DISTINCT CASE WHEN e.is_valid=1 THEN e.id END) verified_events,
                  COUNT(DISTINCT CASE WHEN r.status='processed' THEN r.id END) processed_documents,
                  COUNT(DISTINCT CASE WHEN json_valid(r.meta) AND
                        (json_extract(r.meta,'$.content_scope')='article' OR json_extract(r.meta,'$.fulltext_engine') IS NOT NULL)
                        THEN r.id END) fulltext_documents,
                  COUNT(DISTINCT CASE WHEN json_valid(r.meta) AND json_extract(r.meta,'$.content_scope') IS NOT NULL
                        THEN r.id END) observed_scope,
                  COUNT(DISTINCT CASE WHEN t.kind='product' AND t.status='active' AND e.is_valid=1
                        THEN e.inn || '|' || t.trigger END) verified_inn_products,
                  COUNT(DISTINCT CASE WHEN t.kind='risk' AND t.status='active' THEN e.inn || '|' || t.trigger END) risks
           FROM raw_news r LEFT JOIN company_events e ON e.raw_id=r.id LEFT JOIN triggers t ON t.event_id=e.id
           WHERE (? IS NULL OR substr(r.published_at,1,10)>=?)
             AND (? IS NULL OR substr(r.published_at,1,10)<=?)
           GROUP BY r.source""", (since,since,until,until))}
    out = []
    for spec in specs:
        name = spec["name"]
        poll = store.get_state("poll:" + name)
        state = store.get_state(name)
        nw = state.get("newsworker") or {}
        c = counts.get(name, {})
        docs = c.get("documents", 0) or 0
        out.append({
            "name": name, "kind": spec["kind"], "enabled": bool(spec.get("enabled")),
            "source_kind": "structured" if spec["kind"] in STRUCTURED else "text",
            "niche": spec.get("niche"), "region": spec.get("region"), "expected_events": spec.get("expected_events", []),
            "url": spec.get("url"), "interval_seconds": spec.get("interval_seconds"), "fetch_mode": _fetch_mode(spec),
            "status": poll.get("status") or ("disabled" if not spec.get("enabled") else "not_polled"),
            "next_at": poll.get("next_at"), "latency_ms": poll.get("latency_ms"),
            "last_received": poll.get("documents"), "last_duplicates": poll.get("duplicates"),
            "fulltext_documents": c.get("fulltext_documents") if c.get("observed_scope") or c.get("fulltext_documents") else None,
            "observed_scope": c.get("observed_scope", 0), "verified_events": c.get("verified_events", 0),
            "last_success": poll.get("last_success"), "error": poll.get("error"), "failures": poll.get("failures", 0),
            "cursor": {"cards_known": len(state.get("listing_urls") or []), "seen": len(state.get("seen") or {}),
                       "skipped_by_listing_date": state.get("skipped_by_listing_date"),
                       "listing_strategy": nw.get("strategy"), "date_patterns": nw.get("patterns"),
                       "drift_count": nw.get("drift_count"), "feeds_found": nw.get("feeds")},
            "documents": docs, "last_document": c.get("last_document"), "events": c.get("events", 0) or 0,
            "verified_inn_products": c.get("verified_inn_products", 0) or 0, "risks": c.get("risks", 0) or 0,
            "yield_per_100_docs": round(100 * (c.get("verified_inn_products") or 0) / c["processed_documents"], 2) if c.get("processed_documents") else None,
            "cost": {"llm_calls": None, "search_credits": None},  # заполняется ниже по фактическим журналам
        })
    logged = _has_column(store, "llm_calls", "raw_id")
    llm = {r["source"]: r["n"] for r in store.rows(
        "SELECT r.source, COUNT(*) n FROM llm_calls l JOIN raw_news r ON r.id=l.raw_id GROUP BY r.source")} if logged else {}
    for row in out:
        row["cost"]["llm_calls"] = llm.get(row["name"], 0) if logged else None
        if row["kind"] == "tavily":
            state = store.get_state(row["name"])
            trace = state.get("last_searches") or []
            row["cost"]["search_requests_today"] = state.get("requests")
            row["cost"]["search_credits"] = sum(t.get("credits") or 0 for t in trace) if trace else None
    return out


def _has_column(store, table: str, column: str) -> bool:
    try:
        return any(r["name"] == column for r in store.rows(f"PRAGMA table_info({table})"))
    except Exception:  # noqa: BLE001
        return False


def as_json(store) -> str:
    return json.dumps(registry(store), ensure_ascii=False)

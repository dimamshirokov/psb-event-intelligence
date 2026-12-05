"""Представления таблиц стадий для API и дашборда."""
from __future__ import annotations

from .diagnostics import active_signal_counts
from .extract import Catalog
from .stages.output import build_record
from .store import Store

STAGE_TABLES = [
    ("collector", "сборщик", "raw_news"), ("parser", "фильтр + парсер", "company_events"),
    ("mapper", "маппер", "company_events"), ("validator", "валидатор", "company_events"),
    ("rules", "правила", "triggers"), ("ranker", "ранжировщик", "triggers"),
]


def display_status(e: dict, has_triggers: bool) -> str:
    """Статус события для журнала проверки дашборда (на основе статуса стадии)."""
    st = e["status"]
    if st in ("pending", "mapped"):
        return "pending"
    if st == "not_found":
        return "not_msp" if "не входит в реестр МСП" in (e.get("map_reason") or "") else "unresolved"
    if e["is_valid"]:
        if not e["inn"]:
            return "confirmed"
        return "confirmed" if has_triggers or not e.get("ruled_at") else "suppressed"
    if e.get("awaiting"):
        return "pending"
    if (e.get("validation_reason") or "").find("Дубль") >= 0:
        return "duplicate"
    return "rejected"


def event_view(store: Store, catalog: Catalog, e: dict, has_triggers: bool | None = None) -> dict:
    if has_triggers is None:
        has_triggers = bool(store.rows("SELECT 1 FROM triggers WHERE event_id=? AND status='active' LIMIT 1", (e["id"],)))
    reasons = [x for r in (e.get("map_reason"), e.get("validation_reason"), e.get("rules_note")) if r
               for x in r.split("; ") if x]
    return {
        "id": e["id"], "type": e["event_type"], "label": catalog.label(e["event_type"]),
        "polarity": catalog.polarity(e["event_type"]), "status": display_status(e, has_triggers),
        "stage_status": e["status"], "is_valid": e["is_valid"], "inn": e["inn"],
        "company_name": e["company_name"], "company_type": e["company_type"], "role": e["role"],
        "mapping_status":e["mapping_status"], "validation_status":e["validation_status"], "assertion":e["assertion"],
        "location": e["location"], "event_date": e["event_date"], "quote": e["quote"], "parser": e["parser"],
        "source": e["source"], "url": e["url"], "title": e["title"], "reasons": reasons,
    }


def list_events(store: Store, catalog: Catalog, limit: int = 300) -> list[dict]:
    rows = store.rows("SELECT e.*, EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='active') has_tr FROM company_events e"
                      " WHERE e.parent_id IS NULL OR e.status<>'validated' OR e.is_valid=0"
                      " ORDER BY e.updated_at DESC, e.rowid DESC LIMIT ?", (limit,))
    return [event_view(store, catalog, e, bool(e["has_tr"])) for e in rows]


def list_records(store: Store, catalog: Catalog, limit: int = 300, kind: str | None = None) -> list[dict]:
    """В каждой витрине лимит применяется после фильтра по типу сигнала."""
    evs = store.rows(
        "SELECT e.*, MAX(t.created_at) last FROM triggers t JOIN company_events e ON e.id=t.event_id"
        " WHERE (:kind IS NULL OR (t.kind=:kind AND t.status='active' AND e.is_valid=1)) "
        " GROUP BY e.id ORDER BY last DESC, MAX(t.rowid) DESC LIMIT :limit",
        {"kind": kind, "limit": limit},
    )
    out = []
    for e in evs:
        trs = store.rows("SELECT * FROM triggers WHERE event_id=? ORDER BY rank IS NULL, rank, rowid", (e["id"],))
        kind = "retraction" if all(t["status"] in {"retracted","blocked","expired","superseded"} for t in trs) else "signal"
        out.append(build_record(store, catalog, e, trs, kind))
    return out


def list_triggers(store: Store, limit: int = 300) -> list[dict]:
    return store.rows("SELECT t.*, c.name company, e.source, e.url FROM triggers t"
                      " LEFT JOIN companies c ON c.inn=t.inn LEFT JOIN company_events e ON e.id=t.event_id"
                      " ORDER BY t.status='active' DESC, t.rank IS NULL, t.rank, t.rowid DESC LIMIT ?", (limit,))


def funnel(store: Store) -> dict:
    raw = store.status_counts("raw_news")
    ce = store.status_counts("company_events")
    valid = store.status_counts("company_events WHERE status='validated'", "is_valid")
    tr = store.status_counts("triggers")
    kinds = store.status_counts("triggers WHERE status='active'", "kind")
    risks = [t for t,s in Catalog().specs.items() if s.polarity == "risk"]
    risk_flow = store.rows(
        "SELECT COUNT(*) extracted, COUNT(CASE WHEN mapping_status='mapped' OR status IN ('mapped','validated') THEN 1 END) mapped,"
        " COUNT(CASE WHEN is_valid=1 THEN 1 END) validated FROM company_events WHERE event_type IN ("
        + ",".join("?" for _ in risks) + ")", tuple(risks))[0]
    risk_flow["active_triggers"] = kinds.get("risk",0)
    mapping_losses = store.rows(
        "SELECT coalesce(reason_code,'legacy_unknown') reason, COUNT(*) n"
        " FROM company_events WHERE status='not_found' GROUP BY 1 ORDER BY n DESC, reason"
    )
    docs_without_events = store.rows(
        "SELECT COUNT(*) n FROM raw_news WHERE status='processed' AND outcome_code IN"
        " ('no_events','llm_failed_no_events')"
    )[0]["n"]

    return {
        "negative_events":risk_flow["extracted"], "risk_funnel":risk_flow, "identified_companies":store.rows("SELECT count(DISTINCT inn) n FROM company_events WHERE status IN ('mapped','validated')")[0]["n"],
        "recommendations":store.rows("SELECT count(*) n FROM recommendations")[0]["n"],
        "raw_news": raw, "company_events": ce,
        "validated": {"valid": valid.get("1", 0), "invalid": valid.get("0", 0)},
        "triggers": tr, "trigger_kinds": kinds,
        "parsers": store.status_counts("company_events", "parser"),
        "document_parsers": store.status_counts("raw_news WHERE parser_used IS NOT NULL", "parser_used"),
        "documents_without_events": docs_without_events,
        "mapping_losses": {row["reason"]: row["n"] for row in mapping_losses},
        "stages": [{"stage": s, "label": label, "table": t} for s, label, t in STAGE_TABLES],
    }


def stats(store: Store, catalog: Catalog, pipeline: dict) -> dict:
    f = funnel(store)
    ev = list_events(store, catalog, 100_000)
    st: dict[str, int] = {}
    for e in ev:
        st[e["status"]] = st.get(e["status"], 0) + 1
    return {
        "companies": store.count_companies(), "msp_companies": store.count_companies(msp_only=True),
        "documents": store.doc_counts(), "event_status": st, "pipeline": pipeline, "funnel": f,
        "active_signals": active_signal_counts(store),  # по всей БД, не по последним записям ленты
    }

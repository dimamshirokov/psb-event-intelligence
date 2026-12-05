"""Когорты входных документов и полученных из них событий, правил и рекомендаций."""

import json
from datetime import datetime, timezone
from itertools import pairwise

from .diagnostics import EVENT_REASONS
from .event_intelligence import OBSERVATION_ONLY

GROUPS = {
    "media": "СМИ",
    "industry": "Отраслевые источники",
    "company_press": "Пресс-службы и поддержка МСП",
    "fns_debt": "Массовая выгрузка ФНС",
    "registry": "Государственные реестры",
    "procurement": "Закупки",
    "vacancies": "Вакансии",
    "government": "Официальные публикации",
    "other": "Другие источники",
}
INDUSTRY_MEDIA = ("cnews", "new_retail", "retail_ru", "agroinvestor", "oborot", "frp")
SCORE_BOUNDS = (0, 20, 40, 60, 80, 100)


def _scoped(period, group, cycle):
    conditions = {
        "all": "1=1",
        "24h": "r.fetched_at >= datetime('now','-24 hours')",
        "cycle": "r.collection_id = :collection_id",
    }
    if period not in conditions or group not in {"", *GROUPS}:
        raise ValueError("Неизвестный период или тип источника")
    industry = ",".join(f"'{source}'" for source in INDUSTRY_MEDIA)
    selection = f"""WITH docs AS (
        SELECT r.id,r.source,r.outcome_code,r.parser_used,r.status,
            CASE WHEN r.source_type IN ('company_press','government','news')
                   AND (NOT json_valid(r.meta) OR json_extract(r.meta,'$.content_scope') IS NOT 'listing')
                   AND length(trim(COALESCE(r.text,''))) >= 800 THEN 1 ELSE 0 END AS substantial_text,
            CASE WHEN r.source_type IN ('company_press','government','news')
                   AND trim(COALESCE(r.text,''))='' THEN 1 ELSE 0 END AS title_only,
            CASE
            WHEN r.source='fns_debt' THEN 'fns_debt'
            WHEN r.source IN ({industry}) THEN 'industry'
            WHEN r.source_type='news' THEN 'media'
            WHEN r.source_type IN ('company_press','procurement','vacancies','government') THEN r.source_type
            WHEN r.source_type IN ('registry','court','fssp') THEN 'registry' ELSE 'other'
        END source_group
        FROM raw_news r WHERE {conditions[period]}
    ), scope AS (SELECT * FROM docs WHERE :source_group IS NULL OR source_group=:source_group),
    events AS (
        SELECT e.*,d.source_group,
          COALESCE(e.parent_id,CASE WHEN e.validation_status='duplicate' THEN e.related_event_id END,e.id) event_key,
          COALESCE(e.reason_code,
          CASE WHEN e.status='not_found' THEN 'company_unknown' WHEN e.is_valid=0 THEN 'uncertain' END) audit_reason
        FROM scope d JOIN company_events e ON e.raw_id=d.id
    ), signal AS (
        SELECT t.*,e.source,e.source_group,e.event_key,e.is_valid FROM events e JOIN triggers t ON t.event_id=e.id
    ) """
    return selection, {"source_group": group or None, "collection_id": cycle.get("id")}


def _event_counts(risk_sql):
    return f"""
    COUNT(*) extracted_rows,
    COUNT(DISTINCT event_key) unique_events,
    COUNT(DISTINCT inn) found_inns,
    COUNT(DISTINCT CASE WHEN EXISTS (SELECT 1 FROM companies c WHERE c.inn=events.inn AND c.is_msp=1) THEN inn END) msp_companies,
    COUNT(DISTINCT CASE WHEN is_valid=1 THEN event_key END) verified_events,
    COUNT(CASE WHEN status='not_found' OR (is_valid=0 AND COALESCE(awaiting,0)=0) THEN 1 END) rejected_rows,
    COUNT(CASE WHEN reason_code='rule_no_match' THEN 1 END) no_rule,
    COUNT(DISTINCT CASE WHEN event_type NOT IN ({risk_sql}) THEN event_key END) product_candidates,
    COUNT(DISTINCT CASE WHEN event_type NOT IN ({risk_sql}) AND inn IS NOT NULL AND status IN ('mapped','validated') THEN event_key END) product_mapped,
    COUNT(DISTINCT CASE WHEN event_type NOT IN ({risk_sql}) AND inn IS NOT NULL AND is_valid=1 THEN event_key END) product_validated,
    COUNT(DISTINCT CASE WHEN event_type NOT IN ({risk_sql}) AND reason_code='rule_no_match' THEN event_key END) product_no_rule
    """


def activity_report(store, catalog, period="all", group=""):
    last = store.get_state("collection:last")
    base, params = _scoped(period, group, last)
    excluded = {key for key, spec in catalog.specs.items() if spec.polarity == "risk"} | OBSERVATION_ONLY
    risk_sql = ",".join(f":risk{i}" for i, _ in enumerate(sorted(excluded)))
    params.update({f"risk{i}": key for i, key in enumerate(sorted(excluded))})

    def q(sql):
        return store.rows(base + sql, params)

    def counts(sql):
        grouped = {
            row["source"]: row for row in q("SELECT source," + sql + " GROUP BY source")
        }
        return grouped, q("SELECT " + sql)[0]

    doc_sql = """
        COUNT(*) documents, COALESCE(SUM(substantial_text),0) substantial_text,
        COALESCE(SUM(title_only),0) title_only, COUNT(CASE WHEN status='new' THEN 1 END) queued,
        COUNT(CASE WHEN outcome_code IN ('no_events','llm_failed_no_events','parser_error') THEN 1 END)
            documents_without_events FROM scope
    """
    event_sql = _event_counts(risk_sql) + " FROM events"
    signal_sql = """
        COUNT(CASE WHEN kind='product' AND status='active' AND is_valid=1 THEN 1 END) product_triggers,
        COUNT(CASE WHEN kind='risk' AND status='active' AND is_valid=1 THEN 1 END) risk_triggers,
        COUNT(DISTINCT CASE WHEN kind='product' AND status='active' AND is_valid=1 THEN event_key END) product_trigger_events,
        COUNT(DISTINCT CASE WHEN status='active' AND is_valid=1 AND score IS NOT NULL THEN json_array(inn,kind,trigger) END) recommendations,
        COUNT(DISTINCT CASE WHEN status='active' AND is_valid=1 AND score IS NOT NULL AND kind='product' THEN json_array(inn,trigger) END) product_recommendations,
        COUNT(DISTINCT CASE WHEN status='active' AND is_valid=1 AND score IS NOT NULL AND kind='risk' THEN json_array(inn,trigger) END) risk_recommendations FROM signal
    """
    tables = [counts(sql) for sql in (doc_sql, event_sql, signal_sql)]
    summary = {k: v for _, total in tables for k, v in total.items()}
    sources = {}
    for row in q(
        "SELECT source,MIN(source_group) source_group FROM scope GROUP BY source"
    ):
        source = row["source"]
        sources[source] = {
            **row,
            **{
                k: by_source.get(source, {}).get(k, 0)
                for by_source, total in tables
                for k in total
            },
            "types": {},
            "reasons": {},
            "parsers": {},
        }
    for row in q(
        "SELECT source,event_type,audit_reason,COUNT(*) n FROM events GROUP BY 1,2,3"
    ):
        source = sources[row["source"]]
        etype, reason, n = row["event_type"], row["audit_reason"], row["n"]
        source["types"][etype] = source["types"].get(etype, 0) + n
        if reason and reason not in {"valid", "mapped", "triggered", "industry_group"}:
            source["reasons"][reason] = source["reasons"].get(reason, 0) + n
    for row in q(
        "SELECT source,COALESCE(parser_used,'queued') parser,COUNT(*) n FROM scope GROUP BY 1,2"
    ):
        sources[row["source"]]["parsers"][row["parser"]] = row["n"]

    health = {}
    for row in store.rows(
        "SELECT source,state FROM source_state WHERE source LIKE 'poll:%' OR source='integration:dadata'"
    ):
        state = json.loads(row["state"])
        safe = {
            key: state.get(key)
            for key in ("status", "last_success", "error", "documents")
        }
        health[row["source"].split(":", 1)[1]] = safe
    for name in (
        "tavily",
        "tenderguru",
        "fns_support",
        "sprosradar",
        "export67",
        "dadata",
    ):
        health.setdefault(
            name,
            {
                "status": "configured"
                if name in {"sprosradar", "export67"}
                else "disabled"
            },
        )
    losses = q(f"""SELECT audit_reason reason,COUNT(DISTINCT event_key) total,COUNT(*) rows FROM events
        WHERE event_type NOT IN ({risk_sql}) AND audit_reason IS NOT NULL
          AND audit_reason NOT IN ('valid','triggered','mapped','industry_group')
        GROUP BY 1 ORDER BY total DESC,reason""")
    for row in losses:
        timepoint, label, _ = EVENT_REASONS.get(row["reason"], ("", row["reason"], ""))
        row.update(stage=timepoint, label=label)
    scored = q("""SELECT MIN(4,CAST(score/20 AS INTEGER)) bin, COUNT(*) n,
        SUM(CASE WHEN status='active' AND is_valid=1 THEN 1 ELSE 0 END) active FROM signal
        WHERE kind='product' AND score IS NOT NULL GROUP BY bin""")
    bins = {row["bin"]: row for row in scored}
    return {
        "period": period,
        "group": group,
        "groups": GROUPS,
        "cycle": {
            **last,
            "started_at": datetime.fromtimestamp(
                last["started"], timezone.utc
            ).isoformat(),
        }
        if last
        else {},
        "summary": summary,
        "health": health,
        "sources": list(sources.values()),
        "product_losses": losses,
        "scores": {
            "min_score": None,
            "bins": [
                {
                    "from": a,
                    "to": b,
                    "scored": bins.get(i, {}).get("n", 0),
                    "active": bins.get(i, {}).get("active", 0),
                }
                for i, (a, b) in enumerate(pairwise(SCORE_BOUNDS))
            ],
            "unscored": q(
                "SELECT COUNT(*) n FROM signal WHERE kind='product' AND score IS NULL"
            )[0]["n"],
        },
        "reason_labels": {reason: spec[1] for reason, spec in EVENT_REASONS.items()},
        "event_labels": {key: event.label for key, event in catalog.specs.items()},
    }

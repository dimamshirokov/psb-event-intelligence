"""Project hypotheses and bounded verification using the existing pipeline."""

import json
import re
import time
from datetime import date, datetime, timedelta

from . import crosscheck
from .models import MOSCOW, short_hash
from .textutil import inn_is_valid, norm

VERSION = "v2.1"
CONTRACTS = ("NEW_CONTRACT", "TENDER_WIN", "CONSTRUCTION_TENDER_WIN", "CONTRACT_TERMINATION")
OBSERVATION_ONLY = {"EARLY_RESIDENCY"}
EXPANSION = ("BRANCH_OPENING", "CAPITAL_INVESTMENT", "EQUIPMENT_PURCHASE", "HIRING_GROWTH", "EARLY_RESIDENCY")
TYPES = CONTRACTS + EXPANSION
_SQL_TYPES = ",".join(repr(kind) for kind in TYPES)
_NEED = re.compile(r"\b(?:ищет финансировани|нуждается в финансировани|не хват(?:ает|ило) финансировани|требуется финансировани)")
_FUNDED = re.compile(r"\b(?:финансирование уже получено|получил[аи]? льготный лизинг|потребность закрыта)\b")
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS intelligence_queue (event_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS event_evidence (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL, raw_id TEXT, source TEXT, origin TEXT,
    quote TEXT, event_type TEXT, fact_date TEXT, published_at TEXT, first_seen TEXT,
    stage TEXT, fact_state TEXT, version TEXT, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hypotheses (
    id TEXT PRIMARY KEY, scenario TEXT NOT NULL, inn TEXT, project_id TEXT, project_ref TEXT,
    actor TEXT, region TEXT, state TEXT NOT NULL, opportunity TEXT NOT NULL, first_seen TEXT,
    next_action TEXT NOT NULL, checks TEXT NOT NULL, version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_hypotheses_inn ON hypotheses(inn,scenario);
CREATE TABLE IF NOT EXISTS hypothesis_evidence (
    hypothesis_id TEXT REFERENCES hypotheses(id), event_id TEXT, evidence_id TEXT REFERENCES event_evidence(id),
    PRIMARY KEY (hypothesis_id,event_id)
);
CREATE INDEX IF NOT EXISTS ix_hypothesis_facts ON hypothesis_evidence(event_id);
CREATE TABLE IF NOT EXISTS hypothesis_history (
    id INTEGER PRIMARY KEY, hypothesis_id TEXT REFERENCES hypotheses(id), state TEXT,
    opportunity TEXT, checks TEXT, recorded_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS verification_tasks (
    id TEXT PRIMARY KEY, hypothesis_id TEXT REFERENCES hypotheses(id), predicate TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    next_at REAL NOT NULL DEFAULT 0, last_error TEXT
);
CREATE INDEX IF NOT EXISTS ix_verification_due ON verification_tasks(state,next_at);
CREATE TABLE IF NOT EXISTS trend_snapshots (
    as_of TEXT, topic TEXT, region TEXT, payload TEXT, version TEXT,
    PRIMARY KEY(as_of,topic,region,version)
);
CREATE TRIGGER IF NOT EXISTS intelligence_on_event_insert AFTER INSERT ON company_events
WHEN NEW.event_type IN ({_SQL_TYPES})
BEGIN INSERT INTO intelligence_queue SELECT NEW.id WHERE NOT EXISTS (SELECT 1 FROM intelligence_queue WHERE event_id=NEW.id); END;
CREATE TRIGGER IF NOT EXISTS intelligence_on_event_update
AFTER UPDATE OF status,is_valid,validation_status,sources,inn ON company_events
WHEN NEW.event_type IN ({_SQL_TYPES})
BEGIN INSERT INTO intelligence_queue SELECT NEW.id WHERE NOT EXISTS (SELECT 1 FROM intelligence_queue WHERE event_id=NEW.id); END;
CREATE TRIGGER IF NOT EXISTS intelligence_on_company_update AFTER UPDATE OF is_msp,status ON companies
WHEN OLD.is_msp IS NOT NEW.is_msp OR OLD.status IS NOT NEW.status
BEGIN
    INSERT INTO intelligence_queue SELECT e.id FROM company_events e
    WHERE e.inn=NEW.inn AND e.event_type IN ({_SQL_TYPES})
      AND NOT EXISTS (SELECT 1 FROM intelligence_queue WHERE event_id=e.id);
END;
"""


def seed(db):
    if db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('psb_v2_intelligence')").rowcount:
        db.execute(f"INSERT OR IGNORE INTO intelligence_queue SELECT id FROM company_events "
                   f"WHERE event_type IN ({_SQL_TYPES}) AND parent_id IS NULL")


def load_json(value, default):
    return json.loads(value) if value else default


def _scope(event):
    quote = norm(event["quote"] or "")
    okved = event["okved"] or ""
    if event["event_type"] in CONTRACTS:
        return "contract", event["ref"]
    food_service = okved.startswith("56") or any(term in quote for term in ("кафе", "кофейн", "ресторан"))
    if not food_service and event["event_type"] == "BRANCH_OPENING" and not (
        okved[:2].isdigit() and 10 <= int(okved[:2]) <= 33
        or any(term in quote for term in ("цех", "фабрик", "завод", "производств"))
    ):
        return None, None
    attrs = load_json(event["attributes"], {})
    site = attrs.get("project_ref") or attrs.get("site_address")
    # Text from a model cannot establish a common project unless present in the evidence.
    site = site if isinstance(site, str) and len(site) >= 8 and norm(site) in quote else None
    return "food_service" if food_service else "production", site


def _snapshot(event):
    stage = {"plan": "planned", "fact": "observed", "cancelled": "cancelled"}.get(event["assertion"], "unknown")
    status = "validated" if event["is_valid"] else (
        "needs_inn" if event["reason_code"] in {"company_unknown", "company_ambiguous", "lookup_failed"}
        else "rejected" if event["status"] in {"not_found", "validated"} else "observed"
    )
    payload = {key: event[key] for key in ("inn", "company_name", "role", "amount", "ref", "reason_code", "parser", "confidence")}
    payload["sources"] = load_json(event["sources"], [])
    payload["contradictions"] = load_json(event["contradictory_sources"], [])
    payload["upstream_verification_task"] = load_json(event["raw_meta"], {}).get("verification_task")
    fields = {"event_id": event["id"], "raw_id": event["raw_id"], "source": event["source"],
              "origin": event["origin_key"] or event["url"], "quote": event["quote"],
              "event_type": event["event_type"], "fact_date": event["event_date"],
              "published_at": event["published_at"], "first_seen": event["fetched_at"],
              "stage": stage, "fact_state": status, "version": VERSION, "payload": payload}
    return {"id": "ev_" + short_hash(json.dumps(fields, sort_keys=True, ensure_ascii=False)), **fields}


def _checks(store, h, facts, as_of=None):
    company = store.company(h["inn"]) or {} if h["inn"] else {}
    valid = [item for item in facts if item["fact_state"] == "validated" and item["origin"] and item["quote"]]
    contrary = [item for item in facts if item["fact_state"] == "validated" and item["event_type"] == "CONTRACT_TERMINATION"
                or load_json(item["payload"], {}).get("reason_code") in {"retracted", "denied", "conflict", "contradicts_denial"}]
    entity = "pass" if company.get("is_msp") and company.get("status") not in {"liquidating", "liquidated"} else (
        "fail" if (company and (company.get("is_msp") == 0 or company.get("status") in {"liquidating", "liquidated"}))
        or any(load_json(item["payload"], {}).get("reason_code") == "not_msp" for item in facts) else "unknown"
    )
    need = [item for item in valid if _NEED.search(norm(item["quote"]))]
    funded = [item for item in valid if _FUNDED.search(norm(item["quote"]))]
    return {
        "entity": {"state": entity, "reason": "ИНН и статус МСП по сохранённому реестру", "evidence": [item["id"] for item in facts]},
        "fact": {"state": "pass" if valid else "unknown", "reason": "Цитата и факт проверены валидатором", "evidence": [item["id"] for item in valid]},
        "contradiction": {"state": "fail" if contrary else "unknown", "reason": "Отмена, опровержение или конфликт по факту", "evidence": [item["id"] for item in contrary]},
        "product_need": {"state": "fail" if funded else "pass" if need else "unknown",
                         "reason": "Цитата о потребности или уже полученном финансировании",
                         "evidence": [item["id"] for item in funded or need]},
        # Перекрёстные проверки по сценарию (роль, независимость, время, сумма, ОКВЭД, подписание).
        "cross": crosscheck.cross_checks(company, h["scenario"], facts,
                                         as_of or datetime.now(MOSCOW).date().isoformat()),
    }


def _refresh(store, hypothesis_id, as_of=None):
    h = store.rows("SELECT * FROM hypotheses WHERE id=?", (hypothesis_id,))[0]
    facts = store.rows("SELECT e.* FROM hypothesis_evidence l JOIN event_evidence e ON e.id=l.evidence_id "
                       "WHERE l.hypothesis_id=? ORDER BY e.id", (hypothesis_id,))
    checks = _checks(store, h, facts, as_of)
    cross = checks.get("cross") or {}
    if not facts:
        state, opportunity, action = "closed", "closed", "Исходный факт перенесён или уточнён"
    elif checks["contradiction"]["state"] == "fail":
        state, opportunity, action = "refuted", "blocked", "Проверить отмену или противоречие"
    elif checks["entity"]["state"] == "fail":
        state, opportunity, action = "closed", "blocked", "Сохранить как контекст"
    elif checks["entity"]["state"] == "pass" and checks["fact"]["state"] == "pass":
        state = "supported"
        need = checks["product_need"]["state"]
        opportunity = {"pass": "eligible_for_contact", "fail": "closed", "unknown": "needs_clarification"}[need]
        action = {"pass": "Уточнить параметры финансирования", "fail": "Потребность закрыта по источнику",
                  "unknown": "Уточнить потребность и действующее финансирование"}[need]
        stale = (cross.get("checks") or {}).get("timing", {}).get("state") == "fail"
        missing = [m for m in cross.get("missing_predicates", []) if m not in {"entity", "fact"}]
        if opportunity == "eligible_for_contact" and (stale or missing):
            opportunity = "needs_clarification"  # потенциальная потребность не становится доказанным спросом
            action = "Подтвердить: " + ", ".join((["актуальность факта"] if stale else []) + missing)
    else:
        state, opportunity, action = "needs_evidence", "needs_clarification", "Подтвердить факт и юрлицо"
    encoded = json.dumps(checks, ensure_ascii=False, sort_keys=True)
    if (h["state"], h["opportunity"], h["checks"]) != (state, opportunity, encoded):
        store.update("hypotheses", hypothesis_id, state=state, opportunity=opportunity, next_action=action, checks=encoded)
        store.insert("hypothesis_history", {"hypothesis_id": hypothesis_id, "state": state,
                                            "opportunity": opportunity, "checks": encoded})
    if h["actor"] and state in {"needs_evidence", "supported"} and opportunity == "needs_clarification":
        predicate = "product_need" if state == "supported" else "entity_and_fact"
        store.insert("verification_tasks", {"id": "vt_" + short_hash(hypothesis_id, predicate, VERSION),
                                            "hypothesis_id": hypothesis_id, "predicate": predicate})
        store._x("UPDATE verification_tasks SET state='closed' WHERE hypothesis_id=? AND predicate<>? AND state IN ('pending','retry')",
                 (hypothesis_id, predicate))
    else:
        store._x("UPDATE verification_tasks SET state='closed' WHERE hypothesis_id=? AND state IN ('pending','retry')", (hypothesis_id,))


def verification_query(store, domains, now=None):
    now = time.time() if now is None else now
    tasks = store.rows("SELECT v.*,h.actor,h.region,h.project_ref FROM verification_tasks v JOIN hypotheses h ON h.id=v.hypothesis_id "
                       "WHERE v.state IN ('pending','retry') AND v.next_at<=? AND v.attempts<3 AND h.actor IS NOT NULL "
                       "AND EXISTS (SELECT 1 FROM hypothesis_evidence e WHERE e.hypothesis_id=h.id) "
                       "ORDER BY v.next_at,v.id LIMIT 8", (now,))
    for task in tasks:
        if store.get_state("verify:" + task["id"]).get("attempt", 0) > task["attempts"]:
            continue
        terms = ("отмена расторжение финансирование уже получено" if task["attempts"] == 1 else
                 "ИНН юрлицо официальный проект" if task["predicate"] == "entity_and_fact" else
                 "финансирование закупка оборудование сроки")
        identity = " ".join(str(task[key])[:120] for key in ("actor", "region", "project_ref") if task[key])
        return {"kind": "event_verification", "query": f"{identity} {terms}", "domains": domains,
                "verification_task": task["id"], "attempt": task["attempts"] + 1}
    return None


def _apply_verification_results(store):
    marks = store.rows("SELECT source,state FROM source_state WHERE source LIKE 'verify:vt_%'")
    for mark in marks:
        result = load_json(mark["state"], {})
        attempt = result["attempt"]
        store._x("UPDATE verification_tasks SET state=?,attempts=?,next_at=?,last_error=? WHERE id=? AND attempts<? "
                 "AND state IN ('pending','retry')",
                 ("exhausted" if attempt >= 3 else "retry", attempt, result["retry_at"], result.get("error"),
                  mark["source"].split(":", 1)[1], attempt))
        store._x("DELETE FROM source_state WHERE source=?", (mark["source"],))
    return len(marks)


def trend_snapshot(store, as_of):
    """Use dated, distinct observations and sources present in both windows."""
    end = date.fromisoformat(as_of)
    recent = (end - timedelta(days=6)).isoformat()
    start = (end - timedelta(days=34)).isoformat()
    rows = store.rows("""SELECT h.scenario,h.region,h.inn,e.event_type,e.origin,e.source,e.published_at
        FROM hypothesis_evidence l JOIN event_evidence e ON e.id=l.evidence_id
        JOIN hypotheses h ON h.id=l.hypothesis_id
        WHERE e.fact_state='validated' AND e.origin IS NOT NULL AND substr(e.published_at,1,10) BETWEEN ? AND ?
          AND date(e.first_seen,'+3 hours')<=? AND h.region IS NOT NULL ORDER BY e.id""", (start, as_of, as_of))
    groups = {}
    for row in rows:
        key = (row["scenario"], row["region"])
        groups.setdefault(key, [[], []])[row["published_at"][:10] >= recent].append(row)
    output = []
    for (scenario, region), (prior, current) in sorted(groups.items()):
        topics = {i["event_type"] for i in (*prior, *current)}
        sources = {i["source"] for i in prior} & {i["source"] for i in current}
        prior = {i["origin"]: i for i in prior if i["source"] in sources}
        current = {i["origin"]: i for i in current if i["source"] in sources}
        for etype in sorted(topics):
            prev = sum(i["event_type"] == etype for i in prior.values())
            curr = sum(i["event_type"] == etype for i in current.values())
            enough = len(prior) >= 5 and len(current) >= 5 and len({i["published_at"][:10] for i in prior.values()}) >= 4
            data = {"state": "exploratory" if enough else "insufficient_data", "sources": sorted(sources),
                    "recent_count": curr, "recent_observations": len(current), "prior_count": prev, "prior_observations": len(prior),
                    "recent_companies": len({i["inn"] for i in current.values() if i["inn"] and i["event_type"] == etype}),
                    "delta": curr / len(current) - prev / len(prior) if enough else None}
            output.append({"as_of": as_of, "topic": f"{scenario}:{etype}", "region": region, "payload": data, "version": VERSION})
    return output


def process(ctx, limit=500):
    store = ctx.store
    rows = store.rows("""SELECT e.*,r.fetched_at,r.published_at,r.meta raw_meta,c.region,c.okved
        FROM intelligence_queue q JOIN company_events e ON e.id=q.event_id
        LEFT JOIN raw_news r ON r.id=e.raw_id LEFT JOIN companies c ON c.inn=e.inn
        WHERE e.status IN ('validated','not_found') ORDER BY q.rowid LIMIT ?""", (limit,))
    as_of = datetime.now(MOSCOW).date().isoformat()
    affected = set()
    with store.transaction():
        feedback = _apply_verification_results(store)
        for event in rows:
            store._x("DELETE FROM intelligence_queue WHERE event_id=?", (event["id"],))
            if event["parent_id"] or event["validation_status"] == "duplicate":
                continue
            scenario, ref = _scope(event)
            if not scenario or (not event["inn"] and not event["company_name"]):
                continue
            evidence = _snapshot(event)
            store.insert("event_evidence", evidence)
            project = "pr_" + short_hash(scenario, event["inn"], norm(ref).strip()) if ref and event["inn"] else None
            hid = "hy_" + short_hash(project or event["id"], scenario, VERSION)
            prior = store.rows("SELECT hypothesis_id FROM hypothesis_evidence WHERE event_id=?", (event["id"],))
            for link in prior:
                if link["hypothesis_id"] != hid:
                    store._x("DELETE FROM hypothesis_evidence WHERE hypothesis_id=? AND event_id=?", (link["hypothesis_id"], event["id"]))
                    affected.add(link["hypothesis_id"])
            store.insert("hypotheses", {"id": hid, "scenario": scenario, "inn": event["inn"], "project_id": project,
                                        "project_ref": ref, "region": event["region"], "actor": event["company_name"],
                                        "state": "open", "opportunity": "needs_clarification", "first_seen": event["fetched_at"],
                                        "version": VERSION, "checks": {}, "next_action": "Проверить сведения"})
            if not project and event["inn"]:
                store._x("UPDATE hypotheses SET inn=?,region=COALESCE(?,region) WHERE id=?", (event["inn"], event["region"], hid))
            store._x("INSERT INTO hypothesis_evidence VALUES (?,?,?) ON CONFLICT(hypothesis_id,event_id) "
                     "DO UPDATE SET evidence_id=excluded.evidence_id", (hid, event["id"], evidence["id"]))
            affected.add(hid)
        for hid in sorted(affected):
            _refresh(store, hid, as_of)
        if not rows and store.get_state("intelligence:trend").get("as_of") != as_of:
            for snapshot in trend_snapshot(store, as_of):
                store.insert("trend_snapshots", snapshot)
            from . import weak_signals  # тематический корпус до сопоставления с ИНН (ТЗ 2.0, 4.1)
            weak_signals.record(store, as_of)
            store.set_state("intelligence:trend", {"as_of": as_of, "version": VERSION})
    if affected:
        ctx.count("hypotheses_refreshed", len(affected))
    return len(rows) + feedback


def project_calendar(store, limit):
    return store.rows("""SELECT h.id hypothesis_id,h.project_id,h.inn,h.scenario,h.opportunity,h.next_action,
        e.id evidence_id,e.event_type,e.stage,e.origin,
        CASE WHEN e.source IN ('tenderguru','zakupki') AND e.event_type IN ('NEW_CONTRACT','TENDER_WIN')
                  AND e.stage='observed' THEN e.fact_date END recorded_date,
        (SELECT min(v.next_at) FROM verification_tasks v WHERE v.hypothesis_id=h.id AND v.state='retry') next_check_at
        FROM hypotheses h JOIN hypothesis_evidence l ON l.hypothesis_id=h.id JOIN event_evidence e ON e.id=l.evidence_id
        WHERE h.project_id IS NOT NULL AND e.fact_state='validated' ORDER BY e.first_seen DESC,e.id LIMIT ?""", (limit,))


def domino_links(store, limit):
    rows = store.rows("""SELECT h.id hypothesis_id,h.project_id,h.project_ref,h.inn supplier_inn,
         e.id evidence_id,e.origin,e.fact_date,CAST(json_extract(r.meta,'$.evidence.CustomerINN') AS TEXT) customer_inn
         FROM hypotheses h JOIN hypothesis_evidence l ON l.hypothesis_id=h.id JOIN event_evidence e ON e.id=l.evidence_id
         JOIN raw_news r ON r.id=e.raw_id JOIN companies supplier ON supplier.inn=h.inn AND supplier.is_msp=1
         JOIN companies customer ON customer.inn=json_extract(r.meta,'$.evidence.CustomerINN') AND customer.is_msp=0
         WHERE h.state='supported' AND h.project_id IS NOT NULL AND e.source='tenderguru' AND e.event_type='NEW_CONTRACT'
          AND e.fact_state='validated' AND json_extract(r.meta,'$.evidence.INN')=h.inn
         ORDER BY e.first_seen DESC,e.id LIMIT ?""", (limit,))
    return [row for row in rows if inn_is_valid(row["customer_inn"]) and row["customer_inn"] != row["supplier_inn"]]


def dashboard(store, limit=50, p1_preview=False):
    rows = store.rows("SELECT * FROM hypotheses ORDER BY (state='supported') DESC,first_seen DESC,id LIMIT ?", (limit,))
    for row in rows:
        row["checks"] = load_json(row["checks"], {})
        row["evidence"] = store.rows("SELECT origin,quote,stage,fact_state,event_type FROM hypothesis_evidence l "
                                      "JOIN event_evidence e ON e.id=l.evidence_id WHERE l.hypothesis_id=? ORDER BY e.id", (row["id"],))
        row["verification"] = store.rows("SELECT predicate,state,attempts,next_at,last_error FROM verification_tasks "
                                          "WHERE hypothesis_id=? ORDER BY id", (row["id"],))
    trends = store.rows("SELECT * FROM trend_snapshots WHERE topic NOT LIKE 'corpus:%' ORDER BY as_of DESC,topic,region LIMIT ?", (limit,))
    for trend in trends:
        trend["payload"] = load_json(trend["payload"], {})
    calls = store.rows("SELECT provider,task,outcome,COUNT(*) n FROM llm_calls WHERE ts>=datetime('now','-24 hours') GROUP BY 1,2,3")
    latency = store.rows("""WITH sorted AS (
           SELECT latency_ms,ROW_NUMBER() OVER (ORDER BY latency_ms) r,COUNT(*) OVER () n
           FROM llm_calls WHERE latency_ms IS NOT NULL AND ts>=datetime('now','-24 hours')
           AND outcome='ok') SELECT MAX(n) n,MAX(CASE WHEN r=(50*n+99)/100 THEN latency_ms END) p50,
           MAX(CASE WHEN r=(95*n+99)/100 THEN latency_ms END) p95 FROM sorted""")[0]
    result = {"as_of": datetime.now(MOSCOW).date().isoformat(), "version": VERSION, "hypotheses": rows,
              "queue": store.rows("SELECT state,COUNT(*) n FROM verification_tasks GROUP BY 1"), "trends": trends,
              "llm_calls_24h": calls, "llm_latency_ms_24h": latency,
              "tavily": {k: v for k, v in store.get_state("tavily").items() if k in {"day", "requests", "status", "error"}}}
    from .oss import drift  # ряды наблюдаемых предприятий: River ADWIN и простой baseline (ТЗ 2.0, 4.2)
    drift.ensure(store)
    pairs = store.rows("SELECT inn,metric FROM metric_observations GROUP BY 1,2 ORDER BY MAX(observed_at) DESC LIMIT ?", (limit,))
    result["series"] = [drift.assess(store, p["inn"], p["metric"]) for p in pairs]
    corpus = store.rows("SELECT as_of,topic,payload FROM trend_snapshots WHERE topic LIKE 'corpus:%' "
                        "AND as_of=(SELECT MAX(as_of) FROM trend_snapshots WHERE topic LIKE 'corpus:%') ORDER BY topic")
    result["corpus_topics"] = [load_json(row["payload"], {}) | {"as_of": row["as_of"]} for row in corpus]
    if p1_preview:
        from . import p1  # реальные контракты ЕИС/TenderGuru: этапы с основанием дат и рёбра заказчик → поставщик
        edges = p1.domino_edges(store)
        result.update(calendar=project_calendar(store, limit), domino=domino_links(store, limit),
                      contract_calendar=p1.project_calendar(store, limit), domino_edges=edges[-limit:],
                      domino_increment=p1.domino_increment(store, edges))
    return result

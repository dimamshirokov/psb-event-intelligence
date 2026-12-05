"""Manager read model and separately stored workflow."""
from __future__ import annotations

import hmac
import json
import os
import re
from collections import defaultdict
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import p1, scoring
from .intelligence import dossier
from .workbench_admin import Error, date_value, first, number, page_rows, radar, record_audit, text, timestamp

MOSCOW = ZoneInfo("Europe/Moscow")
BUCKETS = ("NOW", "CLARIFY", "FUTURE", "WATCH", "REVIEW_RISK", "CLOSED", "RETRACTED")
TASKS = {"in_progress", "contacted", "clarify", "deferred", "closed"}
INN = re.compile(r"(?:[0-9]{10}|[0-9]{12})")
CONTACT_FIELDS = ("deadline", "planned_start", "obligation_start", "financing_deadline")
DUE_QUOTE = re.compile(
    r"(?:срок (?:подачи заявок|начала работ|финансирования|оплаты)|заявки принимаются|финансирование требуется|начало работ)"
    r"\s*(?:[:—–-]\s*)?(?:до |не позднее |назначено на )?"
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})(?!\d)", re.I
)
SCOPES = {"active", "all", "history"}


def authorized(headers, mutate=False):
    expected = os.getenv("PSB_MANAGER_TOKEN", "")
    if not expected:
        return (not mutate, "Для изменения задач задайте PSB_MANAGER_TOKEN на сервере")
    given = headers.get("X-PSB-Manager-Token", "")
    return (hmac.compare_digest(expected.encode(), given.encode()), "Токен менеджера недействителен")


def read_date(value):
    try:
        return date.fromisoformat((value or "")[:10])
    except (ValueError, TypeError):
        return None


def documented_due(fact):
    # Строгое основание даты: проверенный факт, разрешённое поле и та же дата в цитате.
    attrs = json.loads(fact.get("attributes") or "{}")
    quote = fact.get("quote") or ""
    if not (fact["is_valid"] and fact.get("url") and quote):
        return None, None
    for field in CONTACT_FIELDS:
        if not isinstance(attrs.get(field), str):
            continue
        if due := read_date(attrs[field]):
            forms = (due.isoformat(), due.strftime("%d.%m.%Y"))
            if any(re.search(r"(?<!\d)" + re.escape(value) + r"(?!\d)", quote) for value in forms):
                return due, field
    if match := DUE_QUOTE.search(quote):
        value = match.group(1)
        if "." in value:
            try:
                return datetime.strptime(value, "%d.%m.%Y").date(), "цитата с документальным сроком"
            except ValueError:
                return None, None
        if due := read_date(value):
            return due, "цитата с документальным сроком"
    return None, None


def urgency(fact, today, policy, *, finance=False, critical_risk=False):
    event_date = read_date(fact.get("event_date"))
    due, basis = documented_due(fact)
    days = (due - today).days if due else None
    qualified = fact["is_valid"] and fact.get("is_msp") == 1 and fact.get("company_status") not in {"liquidated", "liquidating"}
    valid_origin = bool(fact.get("url") and fact.get("quote"))
    fresh = bool(event_date and 0 <= (today - event_date).days <= policy["recent_days"])
    action = fact.get("explanation") or "Уточнить потребность по первоисточнику."
    if fact["trigger_status"] == "retracted" or fact["assertion"] == "cancelled":
        bucket, reason, action = "RETRACTED", "Основание отозвано или событие отменено.", "Проверить причину отзыва."
    elif fact["kind"] == "risk":
        bucket, reason, action = "REVIEW_RISK", "Зарегистрирован отдельный риск-сигнал.", action
    elif fact.get("hypothesis_closed") or fact.get("task_state") == "closed" or fact["trigger_status"] != "active":
        bucket, reason, action = "CLOSED", "Работа завершена или потребность закрыта по источнику.", "Проверить историю."
    elif not qualified or not valid_origin or fact["assertion"] not in {"fact","plan"}:
        bucket, reason, action = "WATCH", "Требуется подтвердить компанию или основание.", "Сверить ИНН и первоисточник."
    elif critical_risk:
        bucket, reason, action = "REVIEW_RISK", "Есть существенный риск, требующий проверки перед контактом.", "Передать на проверку риска."
    elif days is not None and days < 0:
        bucket, reason, action = "CLARIFY", "Документальный срок прошёл. Текущая потребность неизвестна.", "Проверить исход и действующие обязательства."
    elif valid_origin and ((finance and fresh) or
                           (days is not None and days <= policy["now_days"] and fact["assertion"] == "fact" and fresh)):
        bucket, reason = "NOW", ("Есть подтверждённый срок по источнику." if days is not None
                                 else "Свежий источник подтверждает открытый поиск финансирования.")
    elif days is not None and days > policy["now_days"]:
        bucket, reason, action = "FUTURE", "Источник подтверждает более поздний этап.", "Проверить потребность ближе к указанной дате."
    elif fact["assertion"] == "plan" and (fact["trigger"] in {"Лизинг", "Лизинг оборудования"}):
        bucket, reason, action = "FUTURE", "Потребность зависит от следующего этапа проекта.", "Уточнить сроки закупки оборудования."
    else:
        bucket, reason, action = "CLARIFY", "Есть подтверждённое событие. Потребность или срок нужно уточнить.", "Уточнить потребность и действующее финансирование."
    return {
        "contact_priority": bucket, "urgency_reason": reason, "action_due_at": due.isoformat() if due else None,
        "date_basis": basis, "next_best_action": action, "rule_version": policy["version"],
        "evidence_ids": [fact["event_id"]], "risk_first": critical_risk, "urgent_evidence": bool(bucket == "NOW" and (finance or due)),
    }


def lists(query, field):
    return [text(item, field, 160) for item in (query.get(field) or [])[:25]]


def filter_base(query):
    clauses, args = [], []
    kind = first(query, "kind", "product")
    if kind not in {"product", "risk"}:
        raise Error("Выберите продуктовые возможности или риски")
    clauses.extend(["t.kind=?", "(t.status!='active' OR (t.score IS NOT NULL AND e.is_valid=1))"])
    args.append(kind)
    needle = text(first(query, "q", ""), "Компания или ИНН", 120)
    if needle:
        clauses.append("(instr(t.inn,?)>0 OR instr(normalize_name(COALESCE(c.name,e.company_name,'')),normalize_name(?))>0)")
        args.extend([needle, needle])
    for key, column in (
        ("region", "COALESCE(NULLIF(c.region,''),'unknown')"), ("product", "t.trigger"), ("event_type", "e.event_type"),
        ("stage", "COALESCE(e.assertion,'unknown')"), ("category", "COALESCE(c.msp_category,'unknown')"),
        ("source", "e.source"), ("work_state", "COALESCE(w.state,'unassigned')"),
    ):
        choices = lists(query,key)
        if choices:
            clauses.append(f"{column} IN ({','.join('?'*len(choices))})")
            args.extend(choices)
    if value := first(query, "okved"):
        clauses.append("substr(c.okved,1,length(?))=?")
        args.extend([value,value])
    dimension = "e.event_date" if first(query, "date_by") != "detected" else "r.fetched_at"
    for key, op in (("from", ">="), ("to", "<=")):
        if value := date_value(first(query, key)):
            clauses.append(f"substr({dimension},1,10){op}?")
            args.append(value)
    limits = []
    for key, op in (("amount_from", ">="), ("amount_to", "<=")):
        if value := first(query, key):
            limits.append(f"e.amount {op} ?")
            args.append(number(value, "Сумма", 0, 10**14))
    if first(query, "amount_unknown") == "1":
        clauses.append("(e.amount IS NULL" + (" OR ("+" AND ".join(limits)+")" if limits else "") + ")")
    elif limits:
        clauses.extend(limits)
    if first(query, "risk") in {"yes", "no"}:
        exists = "EXISTS" if first(query, "risk") == "yes" else "NOT EXISTS"
        clauses.append(exists + " (SELECT 1 FROM triggers risk WHERE risk.inn=t.inn AND risk.kind='risk' AND risk.status='active')")
    return " AND ".join(clauses), args, kind


BASE = """
 SELECT t.id trigger_id,t.event_id,t.inn,t.kind,t.trigger,t.status trigger_status,t.score,t.rule_id,t.explanation,
        e.event_type,e.event_date,e.amount,e.updated_at,e.source,e.source_type,e.url,e.quote,e.assertion,e.attributes,
        e.is_valid,e.confidence,e.role,e.ref,c.is_msp,c.status company_status,c.region,c.okved,c.msp_category,
        COALESCE(c.name,e.company_name) company_name,r.fetched_at,w.state task_state,w.follow_up,w.note,w.version task_version
 FROM triggers t JOIN company_events e ON e.id=t.event_id
 LEFT JOIN companies c ON c.inn=t.inn LEFT JOIN raw_news r ON r.id=e.raw_id
 LEFT JOIN workbench_tasks w ON w.recommendation_id=t.inn||':'||t.kind||':'||t.trigger
"""


def priority_key(row, sort="priority", today=None):
    date_or_last = row["action_due_at"] or "9999-12-31"
    overdue = row.get("follow_up") and today and row["follow_up"] <= today.isoformat()
    ordered = (BUCKETS.index(row["contact_priority"]), not row["urgent_evidence"], not bool(overdue), date_or_last,
               -(row["priority_score"] or 0), -(read_date(row["updated_at"]) or date.min).toordinal(), row["id"])
    if sort == "amount":
        return row["amount"] is None, -(row["amount"] or 0), ordered
    if sort == "date":
        return -(read_date(row["event_date"]) or date.min).toordinal(), ordered
    if sort == "confidence":
        return -(row["confidence"] or 0), ordered
    if sort == "score":
        return -(row["priority_score"] or 0), ordered
    return ordered


def opportunities(ctx, query):
    store = ctx.store
    today = datetime.now(MOSCOW).date()
    policy = ctx.settings["workbench_contact"]
    scoring_cfg, scoring_version = scoring.load()
    where, args, kind = filter_base(query)
    rows = store.rows(BASE + " WHERE " + where + " ORDER BY t.inn,t.trigger,e.event_date DESC,t.id", tuple(args))
    linked = defaultdict(list)
    for row in store.rows("""SELECT h.inn,l.event_id,h.state,h.opportunity,h.checks FROM hypotheses h
                             JOIN hypothesis_evidence l ON l.hypothesis_id=h.id WHERE h.inn IS NOT NULL"""):
        linked[(row["inn"],row["event_id"])].append(row)
    risk_scores = defaultdict(list)
    score_max = defaultdict(float)
    latest = defaultdict(str)
    active_company = store.rows(BASE + " WHERE t.status='active' AND e.is_valid=1 AND t.inn IN "
                                "(SELECT DISTINCT inn FROM triggers WHERE kind=?)", (kind,))
    for fact in active_company:
        score = scoring.score_trigger(fact, fact, scoring_cfg, today)
        key = fact["inn"]
        score_max[key] = max(score_max[key], score["score"])
        latest[key] = max(latest[key], fact["event_date"] or "")
        if fact["kind"] == "risk":
            risk_scores[key].append(score)
    groups = defaultdict(list)
    for row in rows:
        key = row["inn"],row["kind"],row["trigger"]
        groups[key].append(row)
    result = []
    for (inn, row_kind, trigger), facts in groups.items():
        risks = risk_scores[inn]
        credit = any(f["rule_id"] in scoring_cfg["conflict"]["credit_products"] for f in facts)
        critical = any(r["components"]["critical"] for r in risks) or (credit and any(
            r["score"] >= scoring_cfg["conflict"]["review_threshold"] for r in risks))
        priority_score = round(score_max[inn] * (0.7 + 0.3 * scoring.freshness(latest[inn], today, scoring_cfg["freshness_half_life_days"])), 1)
        reference = f"{inn}:{row_kind}:{trigger}"
        candidates = []
        active = [f for f in facts if f["trigger_status"] == "active"]
        for f in active or facts:
            hypotheses = linked[(inn,f["event_id"])]
            funded = any(h["state"] in {"supported","closed","refuted"} and h["opportunity"] in {"closed","blocked"}
                         for h in hypotheses)
            finance = trigger in policy["finance_products"] and any(
                h["state"] == "supported" and h["opportunity"] == "eligible_for_contact" for h in hypotheses)
            f["hypothesis_closed"] = funded and not finance
            row = {**f, **urgency(f,today,policy,finance=finance,critical_risk=critical), "id": reference,
                   "priority_score": priority_score, "risk_count": len(risks)}
            candidates.append(row)
        top = min(candidates, key=lambda row: priority_key(row,"priority",today))
        top["events"] = sorted({f["event_type"] for f in facts})
        top["event_count"] = len({f["event_id"] for f in facts})
        top["work_state"] = top.pop("task_state") or "unassigned"
        top["product"] = top.pop("trigger")
        top["rank_score"] = top.pop("score")
        for field in ("attributes","hypothesis_closed","note"):
            top.pop(field,None)
        result.append(top)
    counts = {bucket: sum(r["contact_priority"] == bucket for r in result) for bucket in BUCKETS}
    picked = first(query, "bucket", "")
    if picked and picked not in BUCKETS:
        raise Error("Неизвестная очередь контакта")
    scope = first(query,"scope","active")
    if scope not in SCOPES:
        raise Error("Неизвестный срез")
    if picked:
        result = [r for r in result if r["contact_priority"] == picked]
    elif scope == "history":
        result = [r for r in result if r["contact_priority"] in {"CLOSED","RETRACTED"}]
    elif scope == "active":
        result = [r for r in result if r["contact_priority"] not in {"CLOSED","RETRACTED"}]
    if first(query,"task_only") == "1":
        result = [r for r in result if r["work_state"] != "unassigned"]
    items = sorted(result,key=lambda r: priority_key(r,first(query,"sort"),today))
    facts = store.rows("""SELECT DISTINCT COALESCE(NULLIF(c.region,''),'unknown') region, c.msp_category category,e.event_type,
                    e.source,e.assertion stage,t.trigger product FROM triggers t JOIN company_events e ON e.id=t.event_id
                    LEFT JOIN companies c ON c.inn=t.inn WHERE t.kind=?""",(kind,))
    options = {k: sorted({r[k] for r in facts if r[k] is not None})
               for k in ("region","category","event_type","source","stage","product")}
    options["event_labels"] = {key:spec.label for key,spec in ctx.catalog.specs.items()}
    for field, column in (("region", "COALESCE(NULLIF(c.region,''),'unknown')"),
                          ("product", "t.trigger"), ("event_type", "e.event_type")):
        options[field+"_counts"] = {row["category"]: row["n"] for row in store.rows(
            f"""SELECT {column} category, COUNT(DISTINCT t.inn||':'||t.trigger) n
                FROM triggers t JOIN company_events e ON e.id=t.event_id
                LEFT JOIN companies c ON c.inn=t.inn WHERE t.kind=? AND t.status='active' GROUP BY 1""", (kind,))}
    return {**page_rows(items,query), "as_of": timestamp(), "as_of_day": today.isoformat(), "counts": counts,
            "facets": options, "read_only": not bool(os.getenv("PSB_MANAGER_TOKEN")), "scoring_version": scoring_version}


def task(store, body):
    key = text(body.get("recommendation_id", ""), "Рекомендация", 300, True)
    state = body.get("state")
    if not isinstance(state, str) or state not in TASKS:
        raise Error("Выберите статус задачи")
    note = text(body.get("note", ""), "Заметка", 1200, required=state=="closed")
    due = date_value(body.get("follow_up"))
    version = number(body.get("version",0),"Версия",0,100_000_000)
    with store.transaction():
        existing = store.rows("SELECT * FROM workbench_tasks WHERE recommendation_id=?", (key,))
        prior = existing[0] if existing else {}
        recommendation = store.rows("SELECT inn,trigger FROM triggers WHERE inn||':'||kind||':'||trigger=? LIMIT 1", (key,))
        if not recommendation:
            raise Error("Рекомендация не найдена",404)
        if (prior.get("state"),prior.get("note"),prior.get("follow_up")) == (state,note,due):
            return prior
        if version != prior.get("version",0):
            raise Error("Задача уже обновлена. Откройте её заново",409)
        r = recommendation[0]
        store.db.execute("""INSERT INTO workbench_tasks(recommendation_id,inn,product,state,note,follow_up,version)
                         VALUES (?,?,?,?,?,?,?) ON CONFLICT(recommendation_id) DO UPDATE SET state=excluded.state,note=excluded.note,
                         follow_up=excluded.follow_up,version=excluded.version,updated_at=CURRENT_TIMESTAMP""",
                         (key,r["inn"],r["trigger"],state,note,due,version+1))
        saved = store.rows("SELECT * FROM workbench_tasks WHERE recommendation_id=?", (key,))[0]
        record_audit(store.db,"task","recommendation",key,prior or None,saved,actor="manager")
        return saved


def causal_graph(profile, store, inn, product=None):
    nodes, edges = [], []
    labels = {"supports":"Подтверждённое основание", "rule_inference":"Вывод по продуктовому правилу",
              "requires":"Нужна дополнительная проверка", "refutes":"Основание отозвано", "weakens":"Ограничение до проверки",
              "observed":"Факт из источника"}
    def node(key, kind, title, state, **body):
        if not any(n["id"]==key for n in nodes):
            nodes.append({"id":key,"kind":kind,"title":title,"state":state,**body})
        return key

    def edge(origin,target,kind,**body):
        edges.append({"from":origin, "to":target, "type":kind, "label":labels[kind], **body})

    rows = store.rows(BASE + " WHERE t.inn=? AND (? IS NULL OR t.trigger=? OR t.kind='risk') "
                      "ORDER BY (t.kind='risk'),(t.status='active') DESC,e.event_date DESC,t.id LIMIT 80", (inn,product,product))
    fact_ids = set()
    for row in rows:
        event_id = row["event_id"]
        fact_ids.add(event_id)
        fact = node("event:"+event_id,"fact",row["event_type"],"validated" if row["is_valid"] else "needs_evidence",
                    quote=row["quote"],source=row["source"],url=row["url"],date=row["event_date"],role=row["role"],
                    inn=inn,ref=row["ref"],amount=row["amount"],confidence=row["confidence"],assertion=row["assertion"])
        check = node("check:"+event_id,"verification","Проверка факта и компании","validated" if row["is_valid"] else "needs_evidence",
                     inn=inn, source=row["source"],url=row["url"],date=row["event_date"],role=row["role"],
                     note="Результат валидатора движка. Статус МСП приведён по текущей записи реестра.",
                     msp=row["is_msp"])
        offering = node("trigger:"+row["trigger_id"],row["kind"],row["trigger"],row["trigger_status"],
                        rule_id=row["rule_id"],score=row["score"],url=row["url"], note=row["explanation"],
                        recommendation_id=f"{inn}:{row['kind']}:{row['trigger']}")
        edge(fact,check,"observed", date=row["event_date"], source=row["source"])
        edge(check,offering, "refutes" if row["trigger_status"]=="retracted" else "rule_inference",
             rule_id=row["rule_id"], reason=row["explanation"])
        if row["kind"]=="risk":
            for rec in profile["recommendations"]:
                if rec["kind"]=="product" and (not product or rec["trigger"]==product):
                    rec_node=node("rec:"+rec["id"],"product",rec["trigger"],"active",note=rec["action"],recommendation_id=rec["id"])
                    edge(offering,rec_node,"weakens",reason="Риск относится к этой компании. Проверка зависит от продукта и существенности.")
    if not fact_ids:
        for record in profile["facts"][:30]:
            fact_ids.add(record["id"])
            node("event:"+record["id"],"fact",record["event_type"],"validated",
                 quote=record["quote"],url=record["url"],date=record["event_date"],assertion=record["assertion"],inn=inn)
    for h in store.rows("SELECT id,scenario,state,opportunity,next_action,checks,version FROM hypotheses WHERE inn=? ORDER BY first_seen DESC,id LIMIT 30", (inn,)):
        supporting = store.rows("SELECT event_id FROM hypothesis_evidence WHERE hypothesis_id=? ORDER BY event_id", (h["id"],))
        common = [e["event_id"] for e in supporting if e["event_id"] in fact_ids]
        if not common:
            continue
        key = node("hypothesis:"+h["id"],"hypothesis",h["scenario"],h["state"],note=h["next_action"],
                   checks=json.loads(h["checks"]),rule_version=h["version"])
        for event_id in common:
            edge("event:"+event_id,key,"refutes" if h["state"]=="refuted" else
                 "supports" if h["state"]=="supported" else "requires", reason=h["next_action"], rule_version=h["version"])
    return {"nodes":nodes,"edges":edges,"label":"Основания события, проверки, правила и риски"}


def company(ctx, inn, query):
    if not INN.fullmatch(inn):
        raise Error("Укажите ИНН из 10 или 12 цифр")
    store = ctx.store
    profile = dossier(store, inn)
    if not profile:
        raise Error("Компания с этим ИНН не найдена",404)
    product = first(query,"product")
    return {"as_of":timestamp(), **profile, "graph":causal_graph(profile,store,inn,product),
            "decision":next(iter(scoring.decisions(store,inn,limit=1)), None),
            "tasks":store.rows("SELECT * FROM workbench_tasks WHERE inn=? ORDER BY updated_at DESC,recommendation_id",(inn,)),
            "task_history":store.rows("SELECT entity_id,after,created_at FROM workbench_audit "
                                      "WHERE actor='manager' AND substr(entity_id,1,length(?)+1)=?||':' ORDER BY id DESC LIMIT 50",
                                      (inn,inn)),
            "read_only":not bool(os.getenv("PSB_MANAGER_TOKEN"))}


def schedule(ctx, query):
    configured = ctx.settings["event_intelligence"].get("p1_preview",False)
    rows = []
    if configured:
        for item in p1.project_calendar(ctx.store, 100):
            row = ctx.store.company(item["inn"]) or {}
            item["company"] = row.get("name")
            item["region"] = row.get("region")
            region, product, inn, state = (first(query, key) for key in ("region","product","inn","state"))
            if ((region and region != item["region"]) or (product and product not in item["products"])
                    or (inn and inn != item["inn"]) or (state and state != item["status"])):
                continue
            rows.append(item)
    return {**page_rows(rows,query),"enabled":configured,"as_of":timestamp()}


def relations(ctx, query):
    configured = ctx.settings["event_intelligence"].get("p1_preview",False)
    needle = first(query,"inn")
    result = []
    if configured:
        for relationship in reversed(p1.domino_edges(ctx.store)):
            if relationship["status"] != "included" or (needle and needle not in {
                relationship["supplier_inn"],relationship["customer_inn"]
            }):
                continue
            row = {**relationship}
            for role in ("supplier","customer"):
                row[role] = (ctx.store.company(row[role+"_inn"]) or {}).get("name")
            result.append(row)
    return {**page_rows(result,query),"enabled":configured,"as_of":timestamp()}


def get(ctx, route, query):
    if route in {"opportunities","tasks"}:
        if route == "tasks":
            query = {**query,"task_only":["1"],"scope":["all"]}
        return opportunities(ctx,query)
    if route == "radar":
        return radar(ctx,query)
    if route == "calendar":
        return schedule(ctx,query)
    if route == "relations":
        return relations(ctx,query)
    if route.startswith("company/"):
        return company(ctx,route.split("/")[-1],query)
    raise Error("Раздел не найден",404)


DEMO = {
    "name": "Условное предприятие «Северный цех»",
    "nodes": [
        {"id":"plan","kind":"fact","title":"Объявлено строительство цеха","state":"validated",
         "quote":"Предприятие планирует построить новый цех.", "date":"2026-12-01",
         "note":"Подтверждённое заявление о плане."},
        {"id":"approval","kind":"verification","title":"Проект утверждён","state":"validated",
         "quote":"Работы по утверждённому проекту начнутся 12.12.2026.", "date":"2026-12-12"},
        {"id":"equipment","kind":"hypothesis","title":"Потребуются материалы и оборудование","state":"needs_evidence",
         "note":"Проект предусматривает закупку. Нужны спецификация, объём и сроки оплаты."},
        {"id":"finance","kind":"fact","title":"Предприятие ищет финансирование","state":"validated",
         "quote":"Финансирование закупки материалов требуется до 14.12.2026.", "date":"2026-12-14"},
        {"id":"credit","kind":"product","title":"Кредит на развитие бизнеса","state":"NOW",
         "note":"Уточнить сумму и график выплат до документального срока."},
        {"id":"later","kind":"hypothesis","title":"Закупка оборудования на следующем этапе","state":"needs_evidence",
         "note":"Нужны дата закупки и подтверждение источника финансирования."},
        {"id":"lease","kind":"product","title":"Лизинг","state":"FUTURE",
         "note":"Вернуться после подтверждения сроков и наличия финансирования."},
        {"id":"refutation","kind":"risk","title":"Финансирование получено или проект отменён","state":"refuted",
         "note":"В условной альтернативе основание для контакта закрывается. Нужен документ."},
        {"id":"risk","kind":"risk","title":"Существенный риск","state":"REVIEW_RISK",
         "note":"В условной альтернативе проверить риск до продуктового контакта."},
    ],
    "edges": [
        {"from":"plan","to":"approval","type":"supports","label":"Подтверждение этапа"},
        {"from":"approval","to":"equipment","type":"requires","label":"Проверка состава закупки"},
        {"from":"equipment","to":"finance","type":"supports","label":"Отдельное подтверждение потребности"},
        {"from":"finance","to":"credit","type":"rule_inference","label":"Основание для контакта"},
        {"from":"approval","to":"later","type":"requires","label":"Условие следующего этапа"},
        {"from":"later","to":"lease","type":"requires","label":"Уточнить сроки лизинга"},
        {"from":"finance","to":"refutation","type":"refutes","label":"Проверка закрытия потребности"},
        {"from":"risk","to":"credit","type":"weakens","label":"Проверить до контакта"},
    ],
}

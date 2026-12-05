"""Диагностика «Почему нет сигнала»: где и почему документ или событие остановились.

Причины берутся из машинных кодов, которые стадии сохраняют в момент решения
(raw_news.outcome_code, company_events.reason_code, статусы triggers), а не из разбора русских
фраз. Записи старой версии без кода попадают в «причина не сохранена».

Счётчик причины и список по клику строятся одним построителем SQL (`_base`): одинаковые
фильтры и одно и то же выражение причины, поэтому число на дашборде всегда равно числу записей
в списке.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .extract import Catalog, source_text
from .stages.validator import quote_found
from .store import Store

# --- справочник причин: уровень, стадия, подпись, что считается ------------------------------
DOC_REASONS = {
    "doc_signal": ("signal", "Дал сигнал", "Документы, из которых хотя бы одно событие стало активным сигналом"),
    "doc_no_signal": ("events", "События есть, сигнала нет",
                      "Документы с событиями, ни одно из которых не стало активным сигналом (причины — по событиям)"),
    "no_events": ("parser", "Парсер не нашёл событий",
                  "Документы, которые парсер разобрал успешно, но не извлёк ни одного события"),
    "llm_failed_no_events": ("parser", "Модель упала, правила тоже ничего не нашли",
                             "Документы: модель не ответила или ответила некорректно, резервные правила событий не нашли"),
    "parser_error": ("parser", "Ошибка парсера", "Документы, на которых парсер завершился исключением"),
    "structured_observation": ("parser", "Структурированное наблюдение",
                               "Извещение или решение сохранено, условия подтверждённого события ещё отсутствуют"),
    "queued_parser": ("parser", "Ждёт парсера", "Документы в raw_news со статусом new"),
    "no_events_legacy": ("parser", "0 событий (причина не сохранена)",
                         "Документы старой версии с нулём событий: исход парсера тогда не сохранялся"),
}
DOC_FLAGS = {
    "llm_fallback": ("parser", "Модель упала, спасли правила",
                     "Документы обработаны успешно, но события нашли резервные правила, а не модель (предупреждение)"),
}
EVENT_REASONS = {
    "signal": ("signal", "Стало сигналом", "События с активными триггерами"),
    "queued_mapper": ("mapper", "Ждёт маппера", "События в статусе pending"),
    "company_unknown": ("mapper", "Компания не определена", "Маппер не нашёл компанию события в реестре МСП или ЕГРЮЛ"),
    "company_ambiguous": ("mapper", "Неоднозначная компания или роль", "Несколько тёзок, разные стороны или несогласованные идентификаторы"),
    "inn_invalid": ("mapper", "ИНН некорректен", "ИНН из источника не проходит проверку контрольной суммы"),
    "registry_missing": ("mapper", "Нет записи в локальном реестре", "ИНН известен, но в загруженной базе карточки нет"),
    "not_msp": ("mapper", "Компания вне МСП", "Компания найдена в ЕГРЮЛ, но не входит в реестр МСП"),
    "lookup_failed": ("mapper", "Сбой внешней проверки", "ЕГРЮЛ / реестр МСП не ответили — это не ответ «не МСП»"),
    "industry_no_okved": ("mapper", "Отрасль не определена", "Отраслевое событие без распознанного ОКВЭД"),
    "industry_no_companies": ("mapper", "Нет компаний отрасли", "В реестре МСП нет компаний с ОКВЭД отрасли"),
    "mapper_error": ("mapper", "Ошибка маппера", "Маппер завершился исключением"),
    "queued_validator": ("validator", "Ждёт валидатора", "События в статусе mapped"),
    "company_missing": ("validator", "Компании нет в реестрах", "ИНН не найден ни в реестре МСП, ни в ЕГРЮЛ"),
    "company_inactive": ("validator", "Компания не действует", "Деятельность компании прекращена"),
    "quote_missing": ("validator", "Нет цитаты", "Событие распознано, но цитаты из источника нет"),
    "quote_not_found": ("validator", "Цитата не найдена в тексте", "Цитата не найдена дословно в тексте сырой новости"),
    "actor_not_in_quote": ("validator", "Компании нет в цитате", "Компания найдена в тексте, но цитата, подтверждающая событие, о другом"),
    "awaiting_confirmation": ("validator", "Ждёт подтверждения",
                              "Уверенность одного источника ниже порога — нужен второй независимый источник"),
    "duplicate": ("validator", "Дубль", "Повтор уже известного события (ссылка на исходное)"),
    "denied": ("validator", "Опровержение", "Документ опровергает событие"),
    "contradicts_denial": ("validator", "Противоречит опровержению", "Событие уже было опровергнуто раньше"),
    "retracted": ("validator", "Сигнал отозван", "Событие прошло, но позже опровергнуто; триггеры отозваны"),
    "uncertain": ("validator", "Нужна проверка факта", "Тип утверждения, дата или извлечённая сумма требуют проверки"),
    "conflict": ("validator", "Конфликт сведений", "Противоречивые данные об одном событии"),
    "validator_error": ("validator", "Ошибка валидатора", "Валидатор завершился исключением"),
    "expired": ("ranker", "Срок истёк", "Триггер достиг предельного возраста"),
    "superseded": ("ranker", "Есть новый снимок", "По ИНН опубликованы более свежие сведения ФНС"),
    "queued_rules": ("rules", "Ждёт правил", "Валидные события, ещё не обработанные правилами"),
    "rule_no_match": ("rules", "Правило не подошло", "Валидное событие, но ни одно правило rules.yaml не выполнилось"),
    "offers_blocked": ("rules", "Выдача заблокирована", "Продуктовые предложения заблокированы условием (ликвидация, свежий риск)"),
    "rules_error": ("rules", "Ошибка правил", "Стадия правил завершилась исключением"),
    "legacy_unknown": ("unknown", "Причина не сохранена", "Записи старой версии: точная причина тогда не сохранялась"),
}
STAGES = {"parser": "фильтр + парсер", "mapper": "маппер", "validator": "валидатор", "rules": "правила",
          "signal": "сигнал", "events": "события", "unknown": "—"}
PARSER_LABELS = {"structured": "структурный источник (без LLM)", "gigachat": "GigaChat", "local": "локальная модель", "qwen": "Qwen", "deepseek": "DeepSeek",
                 "llm": "LLM", "rules": "правила"}

_ACTIVE = "EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='active')"
_RETRACTED = "EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='retracted')"
EVENT_REASON_SQL = f"""CASE
  WHEN e.status='pending' THEN 'queued_mapper'
  WHEN e.status='mapped' THEN 'queued_validator'
  WHEN e.status='not_found' THEN CASE WHEN e.reason_code IN ({",".join(repr(k) for k, v in EVENT_REASONS.items() if v[0] == "mapper")})
                                      THEN e.reason_code ELSE 'legacy_unknown' END
  WHEN {_ACTIVE} THEN 'signal'
  WHEN EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='blocked') THEN 'offers_blocked'
  WHEN EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='expired') THEN 'expired'
  WHEN EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='superseded') THEN 'superseded'
  WHEN {_RETRACTED} OR e.reason_code='retracted' THEN 'retracted'
  WHEN e.is_valid=0 THEN CASE WHEN e.reason_code IN ({",".join(repr(k) for k, v in EVENT_REASONS.items() if v[0] == "validator")})
                              THEN e.reason_code ELSE 'legacy_unknown' END
  WHEN e.ruled_at IS NULL THEN 'queued_rules'
  WHEN e.reason_code IN ('rule_no_match','offers_blocked','rules_error') THEN e.reason_code
  ELSE 'legacy_unknown' END"""
EVENT_STAGE_SQL = f"""CASE
  WHEN e.status IN ('pending','not_found') THEN 'mapper'
  WHEN e.status='mapped' THEN 'validator'
  WHEN {_ACTIVE} THEN 'signal'
  WHEN e.is_valid=0 OR {_RETRACTED} THEN 'validator'
  ELSE 'rules' END"""
_DOC_SIGNAL = ("EXISTS(SELECT 1 FROM company_events e2 JOIN triggers t ON t.event_id=e2.id "
               "WHERE e2.raw_id=r.id AND t.status='active')")
DOC_REASON_SQL = f"""CASE
  WHEN r.status='new' THEN 'queued_parser'
  WHEN r.outcome_code IN ('parser_error','llm_failed_no_events','no_events','structured_observation') THEN r.outcome_code
  WHEN r.outcome_code IS NULL AND COALESCE(r.n_events,0)=0 THEN 'no_events_legacy'
  WHEN {_DOC_SIGNAL} THEN 'doc_signal'
  ELSE 'doc_no_signal' END"""


@dataclass
class Filters:
    date_from: str | None = None  # YYYY-MM-DD по дате документа (published_at, иначе время сбора)
    date_to: str | None = None
    source: str | None = None
    stage: str | None = None  # parser | mapper | validator | rules | signal
    event_type: str | None = None
    risk_only: bool = False  # только события, распознанные как рисковые
    sales_only: bool = False

    @classmethod
    def from_query(cls, q: dict) -> "Filters":
        get = lambda k: (q.get(k) or [None])[0] or None  # noqa: E731
        return cls(get("from"), get("to"), get("source"), get("stage"), get("event_type"),
                   get("risk") in ("1", "true", "on"), get("sales") in ("1", "true", "on"))


class Diagnostics:
    def __init__(self, store: Store, catalog: Catalog | None = None) -> None:
        self.store = store
        self.catalog = catalog or Catalog()
        self.risk_types = sorted(t for t, s in self.catalog.specs.items() if s.polarity == "risk")

    # --- единый построитель запроса для счётчиков и списков ------------------------------
    def _base(self, level: str, f: Filters) -> tuple[str, list]:
        """SELECT с колонками reason и stage и всеми фильтрами. Счётчики и списки берут его же."""
        doc_date = "substr(COALESCE(r.published_at, r.fetched_at), 1, 10)"
        where, args = [], []
        if f.date_from:
            where.append(f"{doc_date} >= ?")
            args.append(f.date_from)
        if f.date_to:
            where.append(f"{doc_date} <= ?")
            args.append(f.date_to)
        if f.source:
            where.append("r.source = ?")
            args.append(f.source)
        risk_in = ",".join("?" * len(self.risk_types))
        if level == "event":
            if f.event_type:
                where.append("e.event_type = ?")
                args.append(f.event_type)
            if f.risk_only or f.sales_only:
                op = "IN" if f.risk_only else "NOT IN"
                where.append(f"e.event_type {op} ({risk_in})")
                args.extend(self.risk_types)
            where.append("COALESCE(e.reason_code,'') <> 'industry_group'")  # родитель отраслевого события
            sql = (f"SELECT e.id, e.raw_id, e.event_type, e.company_name, e.inn, e.status, e.parser, e.title, "
                   f"e.source, e.url, e.event_date, r.published_at, ({EVENT_REASON_SQL}) AS reason, "
                   f"({EVENT_STAGE_SQL}) AS stage FROM company_events e LEFT JOIN raw_news r ON r.id = e.raw_id"
                   f" WHERE {' AND '.join(where)}")
            if f.stage:
                sql = f"SELECT * FROM ({sql}) WHERE stage = ?"
                args.append(f.stage)
            return sql, args
        # документы
        if f.event_type:
            where.append("EXISTS(SELECT 1 FROM company_events e WHERE e.raw_id=r.id AND e.event_type=?)")
            args.append(f.event_type)
        if f.risk_only or f.sales_only:
            op = "IN" if f.risk_only else "NOT IN"
            where.append(f"EXISTS(SELECT 1 FROM company_events e WHERE e.raw_id=r.id AND e.event_type {op} ({risk_in}))")
            args.extend(self.risk_types)
        if f.stage and f.stage != "parser":
            where.append(f"EXISTS(SELECT 1 FROM company_events e WHERE e.raw_id=r.id AND ({EVENT_STAGE_SQL}) = ?)")
            args.append(f.stage)
        sql = (f"SELECT r.id, r.source, r.url, r.title, r.published_at, r.status, r.n_events, r.outcome_code, "
               f"r.parser_used, r.llm_error, ({DOC_REASON_SQL}) AS reason FROM raw_news r"
               + (f" WHERE {' AND '.join(where)}" if where else ""))
        if f.stage == "parser":
            sql = f"SELECT * FROM ({sql}) WHERE reason IN ('no_events','llm_failed_no_events','parser_error'," \
                  f"'queued_parser','no_events_legacy') OR outcome_code='llm_failed_rules_events'"
        return sql, args

    def _reason_where(self, level: str, reason: str) -> tuple[str, list]:
        if level == "document" and reason in DOC_FLAGS:
            return "outcome_code = 'llm_failed_rules_events'", []
        return "reason = ?", [reason]

    def count(self, level: str, f: Filters, reason: str) -> int:
        base, args = self._base(level, f)
        cond, cargs = self._reason_where(level, reason)
        return self.store.rows(f"SELECT COUNT(*) n FROM ({base}) WHERE {cond}", (*args, *cargs))[0]["n"]

    def counts(self, f: Filters) -> dict:
        out = {}
        for level, reasons, flags in (("document", DOC_REASONS, DOC_FLAGS), ("event", EVENT_REASONS, {})):
            base, args = self._base(level, f)
            got = {r["reason"]: r["n"] for r in self.store.rows(
                f"SELECT reason, COUNT(*) n FROM ({base}) GROUP BY reason", tuple(args))}
            for flag in flags:
                got[flag] = self.count(level, f, flag)
            total = self.store.rows(f"SELECT COUNT(*) n FROM ({base})", tuple(args))[0]["n"]
            items = []
            for code, (stage, label, what) in {**reasons, **flags}.items():
                if got.get(code):
                    items.append({"reason": code, "label": label, "what": what, "stage": stage,
                                  "stage_label": STAGES[stage], "count": got[code], "flag": code in flags})
            out[level] = {"total": total, "reasons": items}
        return out

    def list(self, level: str, f: Filters, reason: str, page: int = 1, per_page: int = 20) -> dict:
        base, args = self._base(level, f)
        cond, cargs = self._reason_where(level, reason)
        total = self.count(level, f, reason)
        page = max(1, page)
        order = "published_at DESC, id" if level == "document" else "published_at DESC, id"
        rows = self.store.rows(f"SELECT * FROM ({base}) WHERE {cond} ORDER BY {order} LIMIT ? OFFSET ?",
                               (*args, *cargs, per_page, (page - 1) * per_page))
        return {"level": level, "reason": reason, "label": self.label(level, reason), "total": total, "page": page,
                "per_page": per_page, "pages": max(1, -(-total // per_page)), "items": rows}

    @staticmethod
    def label(level: str, reason: str) -> str:
        table = {**DOC_REASONS, **DOC_FLAGS} if level == "document" else EVENT_REASONS
        return table.get(reason, ("", reason, ""))[1]

    # --- карточки ---------------------------------------------------------------------------
    def explain(self, e: dict, reason: str) -> str:
        """Конкретная причина остановки события: сохранённое объяснение стадии плюс детали кода."""
        detail = json.loads(e.get("reason_detail") or "{}") if isinstance(e.get("reason_detail"), str) else (
            e.get("reason_detail") or {})
        ru = lambda x: f"{x:.2f}".replace(".", ",")  # noqa: E731
        if reason == "awaiting_confirmation" and "score" in detail:
            return (f"Ждёт подтверждения: {ru(detail['score'])} при пороге {ru(detail['threshold'])}"
                    + (" (неуверенная формулировка)" if detail.get("hedged") else ""))
        if reason == "offers_blocked" and detail.get("blocked"):
            rules = ", ".join(f"{b['rule']} «{b['trigger']}»" for b in detail["blocked"])
            return f"Правила {rules} подошли, но выдачу заблокировало условие: {detail.get('blocker')}"
        if reason == "rule_no_match":
            unmet = detail.get("unmet") or []
            if unmet:
                return "Правило не подошло: " + "; ".join(f"{u['rule']} «{u['trigger']}» — условие {u['condition']}"
                                                          for u in unmet)
            return e.get("rules_note") or "В rules.yaml нет триггеров для этого типа события"
        if reason in ("queued_mapper", "queued_validator", "queued_rules"):
            return "Ещё не обработано следующей стадией"
        if reason == "legacy_unknown":
            return "Причина не сохранена (запись старой версии)"
        text = {"mapper": e.get("map_reason"), "validator": e.get("validation_reason"),
                "rules": e.get("rules_note")}.get(EVENT_REASONS.get(reason, ("",))[0])
        parts = [p for p in (text or "").split("; ") if p]
        return parts[-1] if parts else EVENT_REASONS.get(reason, ("", reason, ""))[2]

    def event_card(self, event_id: str) -> dict | None:
        base, args = self._base("event", Filters())
        hit = self.store.rows(f"SELECT reason, stage FROM ({base}) WHERE id=?", (*args, event_id))
        rows = self.store.rows("SELECT * FROM company_events WHERE id=?", (event_id,))
        if not rows:
            return None
        e, (r, s) = rows[0], ((hit[0]["reason"], hit[0]["stage"]) if hit else ("industry_group", "rules"))
        raw = (self.store.rows("SELECT * FROM raw_news WHERE id=?", (e["raw_id"],)) or [{}])[0]
        text = source_text(raw.get("title") or "", raw.get("text") or "")
        c = self.store.company(e["inn"]) if e["inn"] else None
        related = None
        if e.get("related_event_id"):
            rel = self.store.rows("SELECT id, event_type, title, source, url, event_date FROM company_events WHERE id=?",
                                  (e["related_event_id"],))
            related = rel[0] if rel else {"id": e["related_event_id"]}
        triggers = self.store.rows("SELECT trigger, kind, status, rule_id, explanation, score, rank FROM triggers "
                                   "WHERE event_id=?", (event_id,))
        return {
            "id": e["id"], "raw_id": e["raw_id"], "event_type": e["event_type"],
            "label": self.catalog.label(e["event_type"]), "polarity": self.catalog.polarity(e["event_type"]),
            "reason": r, "reason_label": EVENT_REASONS.get(r, ("", r))[1], "stage": s, "stage_label": STAGES.get(s, s),
            "explanation": self.explain(e, r), "parser": e["parser"], "parser_label": PARSER_LABELS.get(e["parser"], e["parser"]),
            "source": e["source"], "url": e["url"], "title": e["title"], "published_at": raw.get("published_at"),
            "text": text[:4000], "quote": e["quote"], "quote_found": quote_found(e["quote"] or "", text) if e["quote"] else False,
            "company_name": e["company_name"], "company_type": e["company_type"], "role": e["role"], "inn": e["inn"],
            "company": ({k: c.get(k) for k in ("name", "okved", "region", "msp_category", "status", "is_msp")} if c else None),
            "stage_texts": {"mapper": e["map_reason"], "validator": e["validation_reason"], "rules": e["rules_note"]},
            "mapping_status":e["mapping_status"], "validation_status":e["validation_status"],
            "validated_at":e["validated_at"], "assertion":e["assertion"],
            "contradictory_sources":json.loads(e["contradictory_sources"] or "[]"),
            "related": related, "triggers": triggers,
        }

    def document_card(self, raw_id: str) -> dict | None:
        base, args = self._base("document", Filters())
        rows = self.store.rows(f"SELECT * FROM ({base}) WHERE id=?", (*args, raw_id))
        if not rows:
            return None
        d = rows[0]
        raw = self.store.rows("SELECT title, text, note FROM raw_news WHERE id=?", (raw_id,))[0]
        events = [self.event_card(x["id"]) for x in self.store.rows(
            "SELECT id FROM company_events WHERE raw_id=? AND COALESCE(reason_code,'')<>'industry_group' ORDER BY rowid",
            (raw_id,))]
        reason = d["reason"]
        return {
            **d, "reason_label": DOC_REASONS.get(reason, ("", reason))[1],
            "warning": DOC_FLAGS["llm_fallback"][1] if d["outcome_code"] == "llm_failed_rules_events" else None,
            "parser_label": PARSER_LABELS.get(d["parser_used"], d["parser_used"] or "не сохранён"),
            "note": raw["note"], "text": source_text(raw["title"] or "", raw["text"] or "")[:4000],
            "events": [{k: ev[k] for k in ("id", "label", "reason", "reason_label", "stage_label", "explanation",
                                           "company_name", "inn", "quote", "parser_label")} for ev in events if ev],
        }

    def options(self) -> dict:
        return {
            "sources": [r["source"] for r in self.store.rows("SELECT DISTINCT source FROM raw_news ORDER BY source")],
            "event_types": [{"type": t, "label": s.label, "risk": s.polarity == "risk"}
                            for t, s in self.catalog.specs.items()],
            "stages": [{"stage": k, "label": v} for k, v in STAGES.items() if k not in ("events", "unknown")],
        }


def active_signal_counts(store: Store) -> dict:
    """Активные сигналы по всей БД (не по последним N записям ленты): событие — риск, если у него
    есть активный риск-триггер, иначе — продажи."""
    row = store.rows(
        "SELECT SUM(risk) risk, SUM(1 - risk) sales FROM (SELECT t.event_id, MAX(t.kind='risk') risk "
        "FROM triggers t WHERE t.status='active' GROUP BY t.event_id)")[0]
    return {"risk": row["risk"] or 0, "sales": row["sales"] or 0}

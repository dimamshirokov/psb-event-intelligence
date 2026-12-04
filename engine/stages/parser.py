"""2. Фильтр + парсер: raw_news(new) → company_events(pending), raw_news → processed.

Для каждой сырой новости:
* структурные источники (ЕИС, ФНС, hh) уже несут тип события и ИНН в meta — LLM не нужна
  (parser = "structured");
* текст новостей разбирает LLM (parser = "llm"), если она настроена (LLM_BASE_URL, LLM_MODEL);
* без LLM или при её сбое — правила из config/events.json (parser = "rules").

Нерелевантная новость (нет событий) помечается processed с пометкой «нерелевантно».
Каждое событие несёт дословную цитату из источника — её проверит валидатор.
"""
from __future__ import annotations

import json
import logging
import re

from ..extract import Extractor, source_text
from ..models import Document, Event, short_hash
from ..textutil import find_inns, find_org_names, find_quoted, norm
from . import Context

log = logging.getLogger("engine.parser")

_FORMS = r"ООО|ПАО|НАО|ЗАО|ОАО|АО|ИП|ГУП|МУП|ФГУП|АНО|КФХ"
_FORM_NAME_RE = re.compile(rf"(?<![А-Яа-яЁё])({_FORMS})\s+[«\"“]([^»\"”]{{2,80}})[»\"”]")
_LEAD_QUOTE_RE = re.compile(r"^\s*[«\"“]([^»\"”]{2,60})[»\"”]\s+[а-яё]")
_DEFENDANT_QUOTE_RE = re.compile(r"(?:\bк|\bпротив|\bу|в отношении)\s+(?:[А-ЯA-Z]{2,4}\s+)?[«\"“]([^»\"”]{2,60})[»\"”]")
_LOCATION_RE = re.compile(
    r"\b(?:в|во|на)\s+((?:[А-ЯЁ][а-яё-]+(?:ской|цкой|ском|ском)\s+(?:области|крае|округе|республике))"
    r"|Республике\s+[А-ЯЁ][а-яё]+|Москве|Санкт-Петербурге|Подмосковье)"
)


def _company_type(name: str, text: str) -> str | None:
    for form, n in _FORM_NAME_RE.findall(text):
        if n.strip() == name:
            return form
    return None


def rule_candidates(ev: Event, text: str, polarity: str) -> list[tuple[str, str]]:
    """Кандидаты в компанию события [(название, роль)] в порядке приоритета.

    Для рисковых событий с явным ответчиком («иск к „Х“») компания — объект события,
    истец не рассматривается. Иначе — подлежащее заголовка («Х» открыла…) и организации,
    названные с формой (ООО «Х», компания «Х»), затем прочие названия в кавычках."""
    out: list[tuple[str, str]] = []
    add = lambda n, r: n and all(n != x for x, _ in out) and out.append((n.strip(), r))  # noqa: E731
    if ev.company_name:
        add(ev.company_name, "subject")
    defendants = [m.strip() for m in _DEFENDANT_QUOTE_RE.findall(text)] if polarity == "risk" else []
    for d in defendants:
        add(d, "object")
    if not defendants:
        lead = _LEAD_QUOTE_RE.match(ev.title or "")
        if lead:
            add(lead.group(1), "subject")
        for n in find_org_names(text) + find_quoted(text):
            add(n, "subject")
    return out


def _location(text: str) -> str | None:
    m = _LOCATION_RE.search(text)
    return m.group(1) if m else None


def _row(raw: dict, ev: Event, parser: str, idx: int, **extra) -> dict:
    row = {
        "id": "ce_" + short_hash(raw["id"], ev.type, extra.get("company_name") or ev.company_name, ev.inn, idx),
        "raw_id": raw["id"], "company_name": ev.company_name, "inn": ev.inn,
        "event_type": ev.type, "event_date": (ev.date or "")[:10] or None, "amount": ev.amount, "ref": ev.ref,
        "okved_targets": ev.okved_targets or None, "quote": ev.quote, "confidence": None, "parser": parser,
        "negated": ev.negated, "hedged": ev.hedged, "source": raw["source"], "source_type": raw["source_type"],
        "url": raw["url"], "title": raw["title"], "status": "pending",
    }
    row.update(extra)
    return row


def _doc(raw: dict) -> Document:
    meta = raw["meta"]
    meta = json.loads(meta) if isinstance(meta, str) else (meta or {})
    return Document(source=raw["source"], source_type=raw["source_type"], title=raw["title"] or "",
                    text=raw["text"] or "", url=raw["url"] or "", published_at=raw["published_at"] or "", meta=meta)


def parse_rules(ctx: Context, raw: dict, extractor: Extractor) -> list[dict]:
    doc = _doc(raw)
    if doc.meta.get("upsert_company"):  # реестровая запись о новой/изменённой компании (ЕГРЮЛ)
        ctx.store.upsert_companies([doc.meta["upsert_company"]])
        ctx.resolver().refresh()
    text = source_text(doc.title, doc.text)
    rows = []
    for i, ev in enumerate(extractor.extract(doc)):
        if doc.meta.get("event_type"):  # структурный источник: компания и ИНН из meta
            rows.append(_row(raw, ev, "structured", i, company_name=ev.company_name,
                             company_type=_company_type(ev.company_name or "", text), role="subject",
                             location=None))
            continue
        cands = rule_candidates(ev, text, ctx.catalog.polarity(ev.type))
        name, role = cands[0] if cands else (None, "subject")
        inns = find_inns(text)
        rows.append(_row(raw, ev, "rules", i, company_name=name, role=role,
                         company_type=_company_type(name or "", text), location=_location(text),
                         inn=ev.inn or (inns[0] if inns else None),
                         alt_names=[n for n, _ in cands[1:4]] or None))
    return rows


def parse_llm(ctx: Context, raw: dict) -> list[dict]:
    doc = _doc(raw)
    provider = getattr(ctx.llm, "provider", "llm")
    key = f"llm:{provider}:{ctx.llm.model}:{raw['id']}"
    found = ctx.store.cache_get(key, ttl=30 * 86_400)
    if found is None:
        catalog = {t: s.label for t, s in ctx.catalog.specs.items() if s.patterns or t == "TENDER_WIN"}
        found = ctx.llm.extract(doc.title, doc.text, catalog)
        ctx.store.cache_put(key, found)
    full = norm(source_text(doc.title, doc.text))
    rows = []
    for i, e in enumerate(found):
        spec = ctx.catalog.specs.get(e["event_type"])
        etype = e["event_type"]
        if spec and spec.refine and spec.refine[0].search(full):
            etype = spec.refine[1]
        ev = Event(type=etype, doc_id=raw["id"], source=raw["source"], source_type=raw["source_type"],
                   title=doc.title, description=doc.text[:600], date=e["event_date"] or doc.published_at,
                   url=doc.url, inn=e["inn"], company_name=e["company_name"], amount=e["amount"],
                   negated=e["negated"], hedged=e["hedged"], quote=e["quote"])
        rows.append(_row(raw, ev, provider, i, company_type=e["company_type"], role=e["role"],
                         location=e["location"], confidence=e["confidence"]))
    return rows


LLM_ERROR_TEXT = {
    "timeout": "тайм-аут модели", "unavailable": "модель недоступна", "http_401": "ошибка авторизации (401)",
    "http_429": "ограничение частоты (429)", "rate_limited": "пауза после 429", "http_error": "ошибка HTTP модели",
    "bad_json": "модель вернула некорректный JSON", "bad_schema": "ответ модели не по схеме",
}


def parse_one(ctx: Context, raw: dict, extractor: Extractor) -> tuple[list[dict], dict]:
    """События документа и исход разбора для raw_news.

    outcome_code: events | no_events | llm_failed_rules_events | llm_failed_no_events.
    parser_used — какой парсер фактически дал результат: structured | gigachat | local | rules."""
    structured = '"event_type"' in (raw["meta"] or "")
    if structured:
        rows = parse_rules(ctx, raw, extractor)
        return rows, {"parser_used": "structured", "outcome_code": "events" if rows else "no_events"}
    if not ctx.llm:
        rows = parse_rules(ctx, raw, extractor)
        return rows, {"parser_used": "rules", "outcome_code": "events" if rows else "no_events",
                      "note": None if rows else "Правила не нашли событий в тексте"}
    provider = getattr(ctx.llm, "provider", "llm")
    try:
        rows = parse_llm(ctx, raw)
        return rows, {"parser_used": provider, "outcome_code": "events" if rows else "no_events",
                      "note": None if rows else f"Модель {provider} не нашла событий"}
    except Exception as exc:  # тайм-аут, недоступность, 401/429, некорректный JSON → правила
        code = getattr(exc, "code", None) or "unavailable"
        ctx.count("llm_fallback")
        log.warning("модель %s не разобрала %s (%s) — правила", provider, raw["id"], code)
        rows = parse_rules(ctx, raw, extractor)
        why = LLM_ERROR_TEXT.get(code, code)
        if rows:
            return rows, {"parser_used": "rules", "outcome_code": "llm_failed_rules_events", "llm_error": code,
                          "note": f"Модель {provider}: {why}; события нашли резервные правила"}
        return rows, {"parser_used": "rules", "outcome_code": "llm_failed_no_events", "llm_error": code,
                      "note": f"Модель {provider}: {why}; резервные правила тоже не нашли событий"}


def run(ctx: Context, limit: int = 500) -> int:
    extractor = Extractor(ctx.catalog)
    raws = ctx.store.rows("SELECT * FROM raw_news WHERE status='new' ORDER BY fetched_at, rowid LIMIT ?", (limit,))
    for raw in raws:
        try:
            rows, outcome = parse_one(ctx, raw, extractor)
            for r in rows:
                ctx.store.insert("company_events", r)
            ctx.count("events_parsed", len(rows))
            if not rows:
                ctx.count("raw_irrelevant")
            ctx.store.update("raw_news", raw["id"], status="processed", n_events=len(rows), processed_at=_now(),
                             **{"note": None, "llm_error": None, **outcome})
        except Exception as exc:  # не зацикливаемся на «битой» записи: помечаем и идём дальше
            ctx.count("parser_errors")
            log.exception("парсер: ошибка на %s", raw["id"])
            ctx.store.update("raw_news", raw["id"], status="processed", n_events=0, processed_at=_now(),
                             outcome_code="parser_error", parser_used=None,
                             note=f"ошибка парсера: {type(exc).__name__}")
    return len(raws)


def _now() -> str:
    from ..models import now_iso

    return now_iso()

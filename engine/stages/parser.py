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
from datetime import date

from ..extract import Extractor, coordinated_subjects, source_text, subject_name
from ..resolve import _DEFENDANT_QUOTE_RE
from ..parallel import prepare
from ..llm import PROMPT_VERSION, LLMRouter
from ..models import Document, Event, short_hash
from ..sources.press import PRESS_FEEDS
from ..sources.rss import ARTICLE_FEEDS, read_article
from ..textutil import (find_brands, find_inns, find_org_names, find_quoted, norm, norm_company,
                        plausible_company)
from . import Context

log = logging.getLogger("engine.parser")

_FORMS = r"ООО|ПАО|НАО|ЗАО|ОАО|АО|ИП|ГУП|МУП|ФГУП|АНО|КФХ"
_FORM_NAME_RE = re.compile(rf"(?<![А-Яа-яЁё])({_FORMS})\s+[«\"“]([^»\"”]{{2,80}})[»\"”]")
_LEAD_QUOTE_RE = re.compile(r"^\s*[«\"“]([^»\"”]{2,60})[»\"”]\s+[а-яё]")
_LOCATION_RE = re.compile(
    r"\b(?:в|во|на)\s+((?:[А-ЯЁ][а-яё-]+(?:ской|цкой|ском|ском)\s+(?:области|крае|округе|республике))"
    r"|Республике\s+[А-ЯЁ][а-яё]+|Москве|Санкт-Петербурге|Подмосковье)"
)


_NEW_PROGRAM_RE = re.compile(
    r"(?:начал|начат|откры|объяв|продл|возобнов)\w* (?:\w+ ){0,3}при[её]м заявок"
    r"|(?:запус|утвер|продл|объяв)\w* (?:\w+ ){0,3}программ"
    r"|(?:запус|утвер|продл)\w* (?:\w+ ){0,2}(?:льготн\w* кредитован|субсиди)"
    r"|при[её]м заявок (?:начал|откры|продл)"
)


_SIGNED_CONTRACT_RE = re.compile(
    r"(?:заключ|подпис)\w* (?:\w+ ){0,3}(?:контракт|договор|соглашени)"
    r"|стал\w* (?:официальн\w+ )?(?:поставщиком|партнером)"
)
_SPORT_SIGNING_RE = re.compile(r"\b(?:подпис|заключ)\w*\s+контракт\w*\b")
_SPORT_CONTEXT_RE = re.compile(
    r"\b(?:хоккеист\w*|футболист\w*|баскетболист\w*|спортсмен\w*|нхл|кхл|нба|нью-йорк рейнджерс)\b"
)
_COMMERCIAL_CONTEXT_RE = re.compile(r"\b(?:спонсор\w*|поставк\w*|подряд\w*)\b")
_FRAMEWORK_RE = re.compile(r"\b(?:соглашени\w*|меморандум\w*)\s+о\s+(?:партнерстве|сотрудничестве|взаимодействии)\b")
_PAYMENT_RE = re.compile(r"\b(?:оплат\w*|предоплат\w*|аванс\w*|коммерческ\w+\s+контракт\w*)\b")
_BACKGROUND_FEEDS = {"interfax", "ria", "tass", "kommersant", "vedomosti", "72ru", "rbc"}
_POSSIBLE_BUSINESS_ACTION = re.compile(
    r"\b(?:откр\w*|запуск\w*|запуст\w*|расшир\w*|контракт\w*|договор\w*|соглашени\w*|"
    r"станк\w*|оборудован\w*|постав\w*|закуп\w*|тендер\w*|резидент\w*|подряд\w*|"
    r"экспорт\w*|инвест\w*|кредит\w*|грант\w*|субсиди\w*|выручк\w*|финанс\w*|"
    r"ликвид\w*|обанкрот\w*|банкрот\w*|иск\w*|судеб\w*|задолж\w*|долг\w*|взыск\w*|"
    r"сокраще\w*|наем\w*|ваканси\w*|производств\w*)\b"
)


_RESEARCH_COMPANY_RE = re.compile(
    r"(?:научно[- ]производственное предприятие|НПП)\s*[«\"“]([^»\"”]+)[»\"”]",
    re.IGNORECASE,
)
_PERSONAL_INSOLVENCY_RE = re.compile(
    r"[Лл]ичн[а-яё]* банкротств|банкротств[а-яё]* физическ[а-яё]* лиц|"
    r"банкротств[а-яё]* [А-ЯЁ][а-яё]+(?:ов[ау]|ев[ау]|ин[ау]|ск[а-яё]+)\b"
)


def _sports_signing(value):
    text = norm(value)
    return bool(_SPORT_SIGNING_RE.search(text) and _SPORT_CONTEXT_RE.search(text)
                and not _COMMERCIAL_CONTEXT_RE.search(text))


def supported_claim(title, event_type, quote):
    if event_type == "NEW_CONTRACT" and _sports_signing(quote):
        return False
    if event_type == "INDUSTRY_SUPPORT":
        return bool(_NEW_PROGRAM_RE.search(norm(title + " " + quote)))
    if event_type in {"TENDER_WIN", "CONSTRUCTION_TENDER_WIN"}:
        return bool(re.search(r"тендер|аукцион|закупк|госконтракт|подряд|конкурс\w* на (?:поставк|выполнен)", norm(quote)))
    if event_type == "BANKRUPTCY":
        return not _PERSONAL_INSOLVENCY_RE.search(quote)
    if event_type in {"COURT_CLAIM", "ENFORCEMENT"}:
        return len(_FORM_NAME_RE.findall(quote)) <= 1 or len(_DEFENDANT_QUOTE_RE.findall(quote)) == 1
    return True


def _article_supports_claim(doc, event_type, quote):
    if not supported_claim(doc.title, event_type, quote):
        return False
    if event_type != "NEW_CONTRACT" or doc.source not in ARTICLE_FEEDS or doc.meta.get("content_scope") != "article":
        return True
    evidence = norm(quote)
    is_headline = evidence.strip(" .") == norm(doc.title).strip(" .")
    lead = evidence + (" " + norm(doc.text[:900]) if is_headline else "")
    return not _FRAMEWORK_RE.search(lead) or bool(_PAYMENT_RE.search(lead))


def _needs_model(ctx, doc, extractor):
    if not ctx.settings["llm"].get("screen_background_news", False) or doc.source not in _BACKGROUND_FEEDS:
        return True
    text = norm(source_text(doc.title, doc.text))
    return bool(_POSSIBLE_BUSINESS_ACTION.search(text) or extractor.extract(doc))


_UNNAMED_SUBJECT_RE = re.compile(r"^(?:\w+ ){0,3}(?:производител|компани|предприяти|завод|сеть|бренд|стартап)\w*")


def development_evidence(event_type, quote, name=None):
    """В релизах отделяем действие конкретной компании от поступков фонда и его клиентов."""
    if event_type == "INDUSTRY_SUPPORT":
        return True, None
    if event_type == "EARLY_RESIDENCY":
        actor = subject_name(quote)
        return bool(actor and (not name or norm_company(name) == norm_company(actor))), actor
    if event_type == "NEW_CONTRACT" and not _SIGNED_CONTRACT_RE.search(norm(quote)):
        return False, None
    named = find_org_names(quote)
    lead = _LEAD_QUOTE_RE.match(quote)
    if lead:
        named.insert(0, lead[1])
    named = {norm_company(candidate): candidate for candidate in named}
    if name and norm_company(name) in {norm_company(actor) for actor in coordinated_subjects(quote)}:
        return True, named[norm_company(name)]
    if len(named) == 1:
        key, actor = next(iter(named.items()))
        qualified = _RESEARCH_COMPANY_RE.search(quote)
        if qualified and norm_company(qualified[1]) == key:
            actor = qualified[0]
        if not name or norm_company(name) in {key, norm_company(actor)}:
            return True, actor
    return False, None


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
    add = lambda n, r: n and plausible_company(n) and all(n != x for x, _ in out) and out.append((n.strip(), r))  # noqa: E731
    if ev.company_name:
        add(ev.company_name, "subject")
    defendants = [m.strip() for m in _DEFENDANT_QUOTE_RE.findall(text)] if polarity == "risk" else []
    for d in defendants:
        add(d, "object")
    if not defendants:
        lead = _LEAD_QUOTE_RE.match(ev.title or "")
        if lead and (polarity == "risk" or norm(lead[1]) in norm(text)):
            add(lead.group(1), "subject")
        for n in find_org_names(text) + (find_quoted(text) if polarity == "risk" else []):
            add(n, "subject")
    return out


def _location(text: str) -> str | None:
    m = _LOCATION_RE.search(text)
    return m.group(1) if m else None


def assertion(text, hedged=False, negated=False, event_type=None):
    if negated:
        return "cancelled"
    for kind, pattern in (("rumor", r"по слухам|по данным источник|якобы|неподтвержден"),
                          ("forecast", r"прогноз|ожидается"), ("plan", r"планиру|намерен|анонсир")):
        if re.search(pattern, norm(text)):
            return kind
    if event_type in {"BRANCH_OPENING", "CAPITAL_INVESTMENT", "EQUIPMENT_PURCHASE", "FLEET_EXPANSION"} and re.search(
        r"\b(?:расширит|запустит|откроет|наладит|построит)(?:ся)?\b|\bзапустят\b|для запуска нового (?:цеха|производства)",
        norm(text),
    ):
        return "plan"
    return "assumption" if hedged else "fact"


def reference(text):
    refs = set(re.findall(r"(?:контракт|договор|дело|закупк)[а-я]*\s*№\s*([а-яa-z0-9/-]+)", norm(text)))
    return next(iter(refs)) if len(refs) == 1 else None


def _row(raw: dict, ev: Event, parser: str, idx: int, **extra) -> dict:
    row = {
        "id": "ce_" + short_hash(raw["id"], ev.type, extra.get("company_name") or ev.company_name, ev.inn, idx),
        "raw_id": raw["id"], "company_name": ev.company_name, "inn": ev.inn,
        "event_type": ev.type, "event_date": (ev.date or "")[:10] or None, "amount": ev.amount, "ref": ev.ref,
        "okved_targets": ev.okved_targets or None, "quote": ev.quote, "confidence": None, "parser": parser,
        "negated": ev.negated, "hedged": ev.hedged, "source": raw["source"], "source_type": raw["source_type"],
        "url": raw["url"], "title": raw["title"], "status": "pending", "mapping_status":"pending",
        "validation_status":"pending", "assertion": assertion(ev.title + " " + ev.quote, ev.hedged, ev.negated, ev.type),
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
    text = source_text(doc.title, doc.text)
    rows = []
    for i, ev in enumerate(extractor.extract(doc)):
        if doc.meta.get("event_type"):  # структурный источник: компания и ИНН из meta
            rows.append(_row(raw, ev, "structured", i, company_name=ev.company_name,
                             assertion=assertion("", ev.hedged, ev.negated),
                             company_type=_company_type(ev.company_name or "", text), role=doc.meta.get("role", "subject"),
                             location=None, attributes=doc.meta.get("attributes", {}),
                             origin_key=doc.meta.get("origin_url")))
            continue
        if not _article_supports_claim(doc, ev.type, ev.quote):
            continue
        polarity = ctx.catalog.polarity(ev.type)
        context = ev.quote if polarity == "sales" else text
        cands = rule_candidates(ev, context, polarity)
        name, role = cands[0] if cands else (None, "subject")
        if (polarity == "sales" and ev.type != "INDUSTRY_SUPPORT" and not name
                and doc.source in ARTICLE_FEEDS and doc.meta.get("content_scope") == "article"):
            continue
        brand = ev.type == "EARLY_RESIDENCY"
        if doc.source in PRESS_FEEDS or doc.source == "tavily" or doc.meta.get("source_niche"):
            supported, name = development_evidence(ev.type, ev.quote, name if ev.company_name else None)
            if not supported:
                # пресс-релиз о безымянном субъекте («производитель … расширяет производство»): единственный
                # бренд публикации — кандидат в участники; юрлицо по бренду подтверждают маппер и Discovery
                brands = find_brands(text)
                if not (polarity == "sales" and len(brands) == 1 and _UNNAMED_SUBJECT_RE.search(norm(doc.title))):
                    continue
                name, role, brand = brands[0], "subject", True
        inns = find_inns(ev.quote)
        participants = list(dict.fromkeys(find_org_names(text) + ([name] if name else [])))
        rows.append(_row(raw, ev, "rules", i, company_name=name, role=role,
                         attributes={"participants": participants, "brand": brand,
                                     "actor_grounded": bool(name and norm_company(name) in norm_company(ev.quote))},
                         company_type=_company_type(name or "", text), location=_location(text),
                         inn=ev.inn or (inns[0] if len(set(inns)) == 1 and not name else None),
                         ref=doc.meta.get("ref") or reference(text), origin_key=doc.meta.get("origin_url"),
                         alt_names=[n for n, _ in cands[1:4]] or None))
    return rows


_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def grounded_event_date(value, evidence, published_at):
    if not value:
        return published_at
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return published_at
    day_patterns = (
        re.escape(day.isoformat()),
        rf"0?{day.day}[./]0?{day.month}[./]{day.year}",
        rf"0?{day.day}\s+{_MONTHS[day.month - 1]}\s+{day.year}",
    )
    if any(re.search(rf"(?<!\d){pattern}(?!\d)", evidence, re.IGNORECASE) for pattern in day_patterns):
        return value
    return published_at


def parse_llm(ctx: Context, raw: dict) -> list[dict]:
    doc = _doc(raw)
    provider = getattr(ctx.llm, "provider", "llm")
    key = f"llm:{PROMPT_VERSION}:{provider}:{ctx.llm.model}:{raw['id']}"
    if doc.source in ARTICLE_FEEDS and doc.meta.get("content_scope") == "article":
        key += ":" + short_hash(doc.text)
    cached = ctx.store.cache_get(key, ttl=30 * 86_400)
    if cached is None:
        catalog = {t: s.label for t, s in ctx.catalog.specs.items() if s.patterns}
        kwargs = {"raw_id": raw["id"]} if isinstance(ctx.llm, LLMRouter) else {}
        found = ctx.llm.extract(doc.title, doc.text, catalog, **kwargs)
        # маршрут мог уйти к резервному провайдеру: событие помечается тем, кто фактически ответил
        if isinstance(ctx.llm, LLMRouter) and ctx.llm.last_provider:
            provider = ctx.llm.last_provider
        ctx.store.cache_put(key, {"provider": provider, "events": found})
    else:
        provider, found = cached["provider"], cached["events"]
    full = norm(source_text(doc.title, doc.text))
    rows = []
    for i, e in enumerate(found):
        given = dict(e.get("attributes") or {})
        status = given.pop("event_status", None)
        attrs = {k: v for k, v in given.items() if isinstance(v, str) and norm(v) in full}
        supplied = e.get("inn")
        if supplied and supplied not in find_inns(full):
            supplied = None
        status = status if status in {"fact","plan","forecast","assumption","rumor","cancelled"} else None
        spec = ctx.catalog.specs.get(e["event_type"])
        etype = e["event_type"]
        if spec and spec.refine and spec.refine[0].search(norm(e["quote"])):
            etype = spec.refine[1]
        if not _article_supports_claim(doc, etype, e["quote"]):
            continue
        if etype == "CAPITAL_INVESTMENT" and not any(
            pattern.search(norm(e["quote"])) for pattern in ctx.catalog.specs[etype].patterns
        ):
            continue  # модернизация для заказчика сама по себе не доказывает инвестиции исполнителя
        name = e["company_name"]
        if not plausible_company(name):  # СМИ или обычная фраза — не участник события
            ctx.count("llm_implausible_actor_dropped")
            continue
        if doc.source in PRESS_FEEDS or doc.source == "tavily" or doc.meta.get("source_niche"):
            supported, actor = development_evidence(etype, e["quote"], name)
            if not supported:
                continue
            name = actor or name
        attrs["participants"] = list(dict.fromkeys(find_org_names(source_text(doc.title, doc.text)) + [name]))
        attrs["actor_grounded"] = norm_company(name) in norm_company(e["quote"])
        ev = Event(type=etype, doc_id=raw["id"], source=raw["source"], source_type=raw["source_type"],
                   title=doc.title, description=doc.text[:600], date=grounded_event_date(e["event_date"], doc.title + " " + e["quote"], doc.published_at),
                   url=doc.url, inn=supplied, company_name=name, amount=e["amount"],
                   negated=e["negated"], hedged=e["hedged"], quote=e["quote"])
        rows.append(_row(raw, ev, provider, i, company_type=e["company_type"], role=e["role"],
                         location=e["location"], extraction_confidence=e["confidence"], confidence=e["confidence"],
                         attributes=attrs, ref=reference(e["quote"]), origin_key=doc.meta.get("origin_url")))
        detected = assertion(e["quote"], e["hedged"], e["negated"], etype)
        rows[-1]["assertion"] = detected if detected != "fact" else (status or "fact")
    return rows


LLM_ERROR_TEXT = {
    "timeout": "тайм-аут модели", "unavailable": "модель недоступна", "http_401": "ошибка авторизации (401)",
    "http_429": "ограничение частоты (429)", "rate_limited": "пауза после 429", "http_error": "ошибка HTTP модели",
    "bad_json": "модель вернула некорректный JSON", "bad_schema": "ответ модели не по схеме",
}


def _enrich_rss(ctx, raw, extractor):
    if not ctx.online or raw["source"] not in ARTICLE_FEEDS or raw["source_type"] != "news" or len(raw["text"] or "") > 180:
        return raw
    doc = _doc(raw)
    if doc.meta.get("content_scope") == "article" or doc.meta.get("event_type") or not any(
        ctx.catalog.polarity(event.type) == "sales" and supported_claim(doc.title, event.type, event.quote)
        for event in extractor.extract(doc)
    ):
        return raw
    try:
        article = read_article(doc)
    except (OSError, ValueError) as exc:
        log.info("Полный текст %s недоступен (%s), использован RSS", raw["id"], type(exc).__name__)
        article = None
    if not article:
        ctx.count("rss_article_unavailable")
        return {**raw, "meta": json.dumps({**doc.meta, "fulltext_status": "needs_fulltext"})}
    origin, text, engine = article
    ctx.count("rss_article_enriched")
    ctx.count(f"fulltext_{engine}")
    return {**raw, "text": text, "meta": json.dumps({**doc.meta, "origin_url": origin, "content_scope": "article",
                                                    "fulltext_engine": engine,
                                                    "rss_preview": doc.text, "content_hash": short_hash(text),
                                                    "fulltext_status": "complete"})}


def parse_one(ctx: Context, raw: dict, extractor: Extractor) -> tuple[list[dict], dict]:
    """События документа и исход разбора для raw_news.

    outcome_code: events | no_events | llm_failed_rules_events | llm_failed_no_events.
    parser_used — какой парсер фактически дал результат: structured | gigachat | local | rules."""
    if raw["source"] == "sozd":
        return [], {"parser_used": "structured", "outcome_code": "legislative_context",
                    "note": "Стадия законопроекта сохранена для отраслевого мониторинга"}
    if _doc(raw).meta.get("observation"):
        return [], {"parser_used": "structured", "outcome_code": "structured_observation",
                    "note": "Наблюдение сохранено для проверки, подтверждённое событие компании пока отсутствует"}
    structured = '"event_type"' in (raw["meta"] or "")
    if structured:
        rows = parse_rules(ctx, raw, extractor)
        return rows, {"parser_used": "structured", "outcome_code": "events" if rows else "no_events"}
    if raw["source_type"] == "news" and len(raw["text"] or "") <= 180 and _sports_signing(raw["title"] or ""):
        return [], {"parser_used": "rules", "outcome_code": "no_events",
                    "note": "Спортивный контракт без признаков деловой сделки"}
    if not ctx.llm:
        rows = parse_rules(ctx, raw, extractor)
        return rows, {"parser_used": "rules", "outcome_code": "events" if rows else "no_events",
                      "note": None if rows else "Правила не нашли событий в тексте"}
    if not _needs_model(ctx, _doc(raw), extractor):
        ctx.count("background_screened")
        return [], {"parser_used": "rules", "outcome_code": "no_events",
                    "note": "Быстрый фильтр не нашёл деловых действий"}
    provider = getattr(ctx.llm, "provider", "llm")
    try:
        rows = parse_llm(ctx, raw)
        if rows:
            provider = rows[0]["parser"]
        elif isinstance(ctx.llm, LLMRouter) and ctx.llm.last_provider:
            provider = ctx.llm.last_provider
        rule_rows = parse_rules(ctx, raw, extractor) if rows or ctx.settings["llm"].get("local_empty_rules", True) else []
        # Для совпадающего события оставляем результат модели, для пропущенных тип/компания — правила.
        keys = {(item["event_type"], norm_company(item["company_name"] or ""), item.get("ref")) for item in rows}
        extra = [item for item in rule_rows
                 if (item["event_type"], norm_company(item["company_name"] or ""), item.get("ref")) not in keys
                 and not any(existing["event_type"] == item["event_type"] and
                             norm(existing["quote"]).strip(" .") == norm(item["quote"]).strip(" .") and
                             norm_company(existing["company_name"] or "") == norm_company(item["company_name"] or "")
                             for existing in rows)]
        if extra:
            ctx.count("rules_added_events", len(extra))
            if not rows:
                return extra, {"parser_used": "rules", "outcome_code": "events",
                               "note": "После ответа модели события выделили правила"}
            return rows + extra, {"parser_used": provider, "outcome_code": "events",
                                  "note": f"Модель выделила {len(rows)}, правила добавили {len(extra)} событий"}
        return rows, {"parser_used": provider, "outcome_code": "events" if rows else "no_events",
                      "note": None if rows else f"Модель {provider} и резервные правила не нашли событий"}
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
    # Старейший документ сохраняет свой слот. Большая выгрузка реестра не занимает места,
    # зарезервированные под свежие новости, в том числе публикации издателей и ведомств.
    raws = ctx.store.rows("""
        WITH oldest AS (
            SELECT rowid seq FROM raw_news WHERE status='new' ORDER BY fetched_at,rowid LIMIT 1
        ), news AS (
            SELECT rowid seq FROM raw_news
            WHERE status='new' AND rowid<>(SELECT seq FROM oldest) AND source<>'sozd'
              AND ((source_type IN ('company_press','government') AND fetched_at>=datetime('now','-7 days'))
                OR (source_type='news' AND fetched_at>=datetime('now','-24 hours')))
            ORDER BY (source_type='news'),fetched_at,rowid LIMIT ?
        )
        SELECT r.* FROM raw_news r WHERE status='new'
        ORDER BY CASE
            WHEN r.rowid=(SELECT seq FROM oldest) THEN 0
            WHEN r.rowid IN (SELECT seq FROM news) THEN 1
            WHEN r.source_type IN ('registry','procurement','vacancies') THEN 2
            WHEN r.fetched_at>=datetime('now','-7 days') AND r.source_type IN ('company_press','government') THEN 3
            WHEN r.fetched_at>=datetime('now','-24 hours') THEN 4 ELSE 5 END,
            r.fetched_at,r.rowid LIMIT ?
    """, (limit // 2, limit))
    def read(raw):
        try:
            article = _enrich_rss(ctx, raw, extractor)
            rows, outcome = parse_one(ctx, article, extractor)
            if article is not raw:
                outcome.update(text=article["text"], meta=article["meta"])
            return rows, outcome
        finally:
            ctx.store.close_reader()

    provider = getattr(ctx.llm, "provider", None)
    workers = ctx.settings["llm"].get("local_workers", 1) if provider == "local" else ctx.settings["pipeline"]["workers"]
    def results():
        fast, text = [], []
        for raw in raws:
            direct = raw["source"] == "sozd" or any(field in (raw["meta"] or "") for field in ('"event_type"', '"observation"'))
            (fast if direct else text).append(raw)
        for raw in fast:
            try:
                yield raw, read(raw)
            except Exception as exc:
                yield raw, exc
        if text:
            yield from zip(text, prepare(text, read, workers))

    for raw, result in results():
        try:
            if isinstance(result, Exception):
                raise result
            rows, outcome = result
            with ctx.store.transaction():
                company = json.loads(raw["meta"] or "{}").get("upsert_company")
                if company:
                    ctx.store.upsert_companies([company])
                    ctx.resolver().refresh()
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

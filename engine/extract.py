"""Извлечение событий из документа.

Два пути:
* структурные источники (реестры, суды, ФССП, закупки, вакансии) уже несут тип
  события в ``meta.event_type`` — коннектор знает, что означает запись;
* текстовые источники (новости, ручной ввод) разбираются правилами из
  ``config/events.yaml``: шаблоны событий, опровержений и неуверенных формулировок.
"""
from __future__ import annotations

import yaml
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .models import Document, Event
from .textutil import find_amount, find_org_names, norm, norm_company

CONFIG = Path(__file__).resolve().parent.parent / "config" / "events.yaml"
_RETROSPECTIVE = re.compile(r"\b(?:год|два года|три года|четыре года|\d+ (?:лет|год\w*)) назад\b")
_HYPOTHETICAL_COST = re.compile(r"\b(?:открыть|открытие)\b[^.!?]{0,130}\b(?:стоит|может стоить|обошл\w* бы)\b")
_MENTIONED_YEAR = re.compile(r"\bв ((?:19|20)[0-9]{2}) год\w*\b")


def current_expansion_evidence(quote: str, published_at: str) -> bool:
    text = norm(quote)
    if _RETROSPECTIVE.search(text) or _HYPOTHETICAL_COST.search(text):
        return False
    try:
        published = date.fromisoformat(published_at[:10])
    except ValueError:
        return True  # дату отдельно проверяет валидатор
    return not any(int(year) < published.year - 1 for year in _MENTIONED_YEAR.findall(text))


@dataclass
class EventSpec:
    type: str
    label: str
    polarity: str
    patterns: list[re.Pattern]
    industry: bool = False
    suppressed_by: tuple[str, ...] = ()
    refine: tuple[re.Pattern, str] | None = None
    requires: re.Pattern | None = None  # без этого шаблона в тексте событие не засчитывается
    exclude: tuple[re.Pattern, ...] = ()  # предложение с таким шаблоном не подтверждает событие


class Catalog:
    def __init__(self, path: Path = CONFIG) -> None:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        self.denial = [re.compile(p) for p in cfg["denial_patterns"]]
        self.hedge = [re.compile(p) for p in cfg["hedge_patterns"]]
        self.specs: dict[str, EventSpec] = {}
        for e in cfg["events"]:
            refine = None
            if e.get("refine"):
                refine = (re.compile(e["refine"]["pattern"]), e["refine"]["type"])
            self.specs[e["type"]] = EventSpec(
                type=e["type"],
                label=e["label"],
                polarity=e["polarity"],
                patterns=[re.compile(p) for p in e["patterns"]],
                industry=e.get("industry", False),
                suppressed_by=tuple(e.get("suppressed_by", ())),
                refine=refine,
                requires=re.compile(e["requires"]) if e.get("requires") else None,
                exclude=tuple(re.compile(x) for x in e.get("exclude", ())),
            )

    def label(self, event_type: str) -> str:
        spec = self.specs.get(event_type)
        return spec.label if spec else event_type

    def polarity(self, event_type: str) -> str:
        spec = self.specs.get(event_type)
        return spec.polarity if spec else "sales"


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(
        r"(?<=[.!?])\s+|\n+|(?:(?<=;)\s+|(?<=,)\s+а\s+)(?=(?:ООО|ПАО|АО|ИП|ЗАО)\s+[«\"“])", text
    ) if s.strip()]


_COMPANY_SUBJECT = re.compile(
    r'^\s*(?:(?:[А-ЯЁ][а-яё-]+\s+){0,2}(?:компания|предприятие|завод|сеть|холдинг|производитель|'
    r'научно-производственное предприятие)\s+|(?:ООО|АО|ПАО|ИП|ЗАО|НАО|НПП)\s+)?'
    r'[«"“]([^»"”]{2,100})[»"”]\s+[а-яё]', re.IGNORECASE,
)
_CONTINUING_SUBJECT = re.compile(
    r"^(?:она|оно|предприятие|компания)\s|^(?:лизинговое финансирование|полученные средства)\b[^.!?]{0,130}\bкомпании\b",
    re.IGNORECASE,
)
_COORDINATED_COMPANY = re.compile(
    r"[»\"”]\s+и\s+(?:ООО|АО|ПАО|ИП|ЗАО|НАО)\s+[«\"“]([^»\"”]+)[»\"”]",
    re.IGNORECASE,
)
_PLANT_OPENING = re.compile(
    r'^\s*на (?:предприятии|заводе|фабрике|площадке)\s+[«"“]([^»"”]{2,100})[»"”]'
    r'\s+(?:торжественно\s+)?(?:открыли|запустили)\b', re.IGNORECASE,
)
_RESIDENCY_ACTOR = re.compile(r'^\s*[«"“]([^»"”]{2,100})[»"”]\s*[-–—]\s*нов\w* резидент\w*', re.IGNORECASE)

_REFERENCE = re.compile(r'(?:контракт|договор|дело|закупк)[а-я]*\s*№\s*([а-яa-z0-9/-]+)')


def subject_name(quote: str) -> str | None:
    match = _COMPANY_SUBJECT.match(quote) or _PLANT_OPENING.match(quote) or _RESIDENCY_ACTOR.match(quote)
    if match:
        return match[1]
    if len(parts := _sentences(quote)) == 2 and _CONTINUING_SUBJECT.match(parts[1]):
        names = find_org_names(parts[0])
        return names[0] if len(names) == 1 else None
    return None


def coordinated_subjects(quote: str) -> list[str]:
    first = _COMPANY_SUBJECT.match(quote)
    second = _COORDINATED_COMPANY.match(quote, first.end(1)) if first else None
    if second and len(find_org_names(quote)) == 2:
        return [first[1], second[1]]
    return []


def _quotes_for_event(matches: list[str], company_level: bool) -> list[str]:
    """Одна цитата на компанию и явный номер события, с резервом для заголовков без прямого подлежащего."""
    if not matches or not company_level:
        return matches[:1]
    by_actor = {}
    for sentence in matches:
        if actor := subject_name(sentence):
            ref = _REFERENCE.search(norm(sentence))
            by_actor.setdefault((norm_company(actor), ref[1] if ref else None), sentence)
    return list(by_actor.values()) or matches[:1]


def source_text(title: str, text: str) -> str:
    """Текст документа, в котором ищутся события и цитаты (заголовок + текст)."""
    return f"{title}. {text}" if text else title


class Extractor:
    def __init__(self, catalog: Catalog | None = None) -> None:
        self.catalog = catalog or Catalog()

    def extract(self, doc: Document) -> list[Event]:
        if doc.meta.get("event_type"):
            return [self._structured(doc)]
        return self._from_text(doc)

    # --- структурные источники -------------------------------------------------
    def _structured(self, doc: Document) -> Event:
        m = doc.meta
        etype = m["event_type"]
        spec = self.catalog.specs.get(etype)
        full = norm(f"{doc.title}. {doc.text}")
        if spec and spec.refine and spec.refine[0].search(full):
            etype = spec.refine[1]
        return Event(
            type=etype,
            doc_id=doc.id,
            source=doc.source,
            source_type=doc.source_type,
            title=doc.title,
            description=doc.text or doc.title,
            date=m.get("event_date") or doc.published_at,
            url=doc.url,
            inn=m.get("inn"),
            company_name=m.get("company"),
            amount=m.get("amount") or find_amount(doc.text),
            ref=m.get("ref"),
            okved_targets=m.get("okved_targets", []),
            negated=bool(m.get("negated")),
            quote=m.get("quote") or doc.title,
        )

    # --- текст ------------------------------------------------------------------
    def _from_text(self, doc: Document) -> list[Event]:
        raw = source_text(doc.title, doc.text)
        full = norm(raw)
        originals = _sentences(raw)  # цитата берётся из исходного текста, сопоставление — по нормализованному
        events: list[Event] = []
        for spec in self.catalog.specs.values():
            if spec.requires and not spec.requires.search(full):
                continue
            matches = []
            for i, sentence in enumerate(originals):
                if not any(pattern.search(norm(sentence)) for pattern in spec.patterns):
                    continue
                if any(x.search(norm(sentence)) for x in spec.exclude):
                    continue
                if (spec.type == "NEW_SALES_CHANNEL" and norm(sentence).startswith("оператором ")
                        and not re.search(r"открыл|запуст|начал[аои]? работу", norm(doc.title))):
                    continue
                if i and not spec.industry and spec.polarity == "sales" and _CONTINUING_SUBJECT.match(sentence):
                    names = find_org_names(originals[i - 1])
                    if len(names) == 1 and not find_org_names(sentence):
                        sentence = f"{originals[i - 1]} {sentence}"
                matches.append(sentence)
            if spec.type == "BRANCH_OPENING":
                matches = [sentence for sentence in matches if current_expansion_evidence(sentence, doc.published_at)
                           and not re.search(r"исполнительн\w* производств|производств\w* (?:о взыскан|по делу)|фссп откр\w* производств", norm(sentence))]
                if doc.meta.get("content_scope") == "article" and (headline_actor := subject_name(doc.title)):
                    # Короткий бренд из заголовка уточняется названием площадки из текста.
                    brand = norm_company(headline_actor) + " "
                    plants = {norm_company(m[1]) for sentence in matches
                              if (m := _PLANT_OPENING.match(sentence)) and norm_company(m[1]).startswith(brand)}
                    if len(plants) == 1:
                        matches = [sentence for sentence in matches if sentence.rstrip(".") != doc.title.rstrip(".")]
            if doc.source in {"corpmsp", "frp"} and not spec.industry:
                matches.sort(key=lambda sentence: not bool(find_org_names(sentence)))
            company_level = not spec.industry and spec.polarity == "sales"
            for quote in _quotes_for_event(matches, company_level):
                hit = norm(quote)
                etype = spec.refine[1] if spec.refine and spec.refine[0].search(hit) else spec.type
                scope = hit if subject_name(quote) and quote != doc.title else f"{norm(doc.title)} {hit}"
                actor = doc.meta.get("company") or (subject_name(quote) if company_level else None)
                actors = [actor]
                if company_level and not doc.meta.get("company"):
                    actors = coordinated_subjects(quote) or actors
                events.extend(Event(
                    type=etype, doc_id=doc.id, source=doc.source, source_type=doc.source_type,
                    title=doc.title, description=(doc.text or doc.title)[:600], date=doc.published_at,
                    url=doc.url, inn=doc.meta.get("inn"),
                    company_name=participant,
                    amount=find_amount(hit), okved_targets=doc.meta.get("okved_targets", []),
                    negated=any(p.search(scope) for p in self.catalog.denial
                                if etype != "CONTRACT_TERMINATION" or p.pattern != "расторг"),
                    hedged=any(p.search(scope) for p in self.catalog.hedge), quote=quote,
                ) for participant in actors)
        # Подписание по итогам закупки и победа по той же цитате дают один сигнал о закупке.
        specific = {(norm_company(e.company_name or ""), norm(e.quote).strip(" ."), e.type) for e in events}
        return [e for e in events if not any(
            (norm_company(e.company_name or ""), norm(e.quote).strip(" ."), other) in specific
            for other in self.catalog.specs[e.type].suppressed_by
        )]

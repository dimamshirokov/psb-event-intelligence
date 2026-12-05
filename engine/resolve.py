"""Идентификация компании (ИНН) и обогащение события сведениями из реестра МСП."""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from difflib import SequenceMatcher
from datetime import date

from .config import industry_patterns, settings
from .models import Event
from .store import Store
from .textutil import (find_inns, find_org_names, find_quoted, inn_is_valid, norm, norm_company, plausible_company,
                       program_regions, translit_match)

log = logging.getLogger("engine.resolve")
_LEAD_QUOTE_RE = re.compile(r"^\s*[«\"“]([^»\"”]{2,60})[»\"”]\s+[а-яё]")
# ответчик/должник в рисковом событии: «иск к „М.Видео“», «против „Х“», «у „Х“», «в отношении „Х“»
_DEFENDANT_QUOTE_RE = re.compile(r"(?:\bк|\bпротив|\bу|в отношении|\bответчик\s*[:—-]?|\bдолжник\s*[:—-]?)\s+(?:[А-ЯA-Z]{2,4}\s+)?[«\"“]([^»\"”]{2,60})[»\"”]", re.I)
MAX_ONLINE_NAMES = 3
SCAN_LIMIT = 50_000  # свободный поиск названий по тексту — только для небольшого реестра (на 7 млн имён
                     # почти любое слово — чьё-то название)
FAN_OUT_LIMIT = 50   # компаний на одно отраслевое событие  # онлайн-запросов по названиям на один документ (ЕГРЮЛ медленный и с лимитами)

# у кого «к», «против», «в отношении» — тот и ответчик/должник в рисковом событии
_DEFENDANT_CUES = ("к ", "против ", "в отношении ", "у ", "с ")


_BRAND_OWNER = re.compile(
    r'(?:оператор|владелец|владельцем)\s+бренда\s+[«"]([^»"]+)[»"]\s*(?:является|[—–:-])\s*'
    r'(?:ООО|АО|ПАО|ИП)\s+[«"]([^»"]+)[»"]', re.I)
_OGRN = re.compile(r"\bОГРН(?:ИП)?\s*[:№]?\s*(\d{15}|\d{13})(?!\d)", re.I)


def registered_names(company):
    return {name for name in (company.get("norm_name"),company.get("norm_legal_name"),
                              norm_company(company.get("name") or "")) if name}


_GENERIC_ACTORS = {"индивидуальный предприниматель", "ип", "индивидуальный предприниматель глава кфх"}


def name_variants(name: str) -> set[str]:
    """Нормализованные варианты наименования из источника: полное, без скобок и сокращённое в скобках.
    ЕИС пишет «ОБЩЕСТВО … "АВТОТРАНСПОРТНОЕ ПРЕДПРИЯТИЕ "ФОБОС" (ООО "АТП "ФОБОС")», реестр — «ООО «АТП "ФОБОС"»»."""
    raw = (name or "").replace("\u00a0", " ")
    out = {norm_company(raw)}
    head, sep, tail = raw.partition("(")
    if sep:
        out.add(norm_company(head))
        out.add(norm_company(tail.rsplit(")", 1)[0]))
    return {v for v in out if v}


def _proper(word: str, text: str) -> bool:
    """Слово встречается в тексте с заглавной буквы не в начале предложения или в кавычках."""
    pat = re.compile(rf"(?<![А-Яа-яЁёA-Za-z0-9])({re.escape(word)})(?![А-Яа-яЁёA-Za-z0-9])", re.IGNORECASE)
    for m in pat.finditer(text.replace("ё", "е").replace("Ё", "Е")):
        before = text[:m.start()].rstrip()
        quoted = before.endswith(("«", '"', "“", "„"))
        sentence_start = not before or before.endswith((".", "!", "?", "\n"))
        if quoted or (m.group(1)[:1].isupper() and not sentence_start):
            return True
    return False


class Resolver:
    """Идентификация: локальная БД компаний, затем (если задан ``online``) ЕГРЮЛ и реестр МСП ФНС.

    Компании, найденные онлайн, кэшируются в таблице companies с признаком is_msp.
    Сигналы получают только компании из реестра МСП; остальные события пишутся со
    статусом ``not_msp`` («не МСП») и причиной.
    """

    def __init__(self, store: Store, online=None, discovery=None) -> None:
        self.store = store
        self.online = online
        if discovery is None and online is not None and hasattr(online, "egrul_search"):
            from .discovery import CompanyDiscovery

            discovery = CompanyDiscovery(store, online)
        self.discovery = discovery
        self.industries = industry_patterns()
        self._names: list[tuple[str, str]] | None = None
        self._registry_size: int | None = None

    def refresh(self) -> None:
        self._names = None

    @property
    def registry_size(self) -> int:
        if self._registry_size is None:
            self._registry_size = self.store.registry_size()
        return self._registry_size

    @property
    def big_registry(self) -> bool:
        return self.registry_size > SCAN_LIMIT

    @property
    def names(self) -> list[tuple[str, str]]:
        if self.big_registry:
            return []
        if self._names is None:  # имена от 4 символов, длинные сначала: «аэродеталь м» раньше «аэродеталь»
            # компании, найденные онлайн по одной новости, в свободном поиске по тексту не участвуют:
            # «Самолет» или «Вектор» без кавычек — чаще обычное слово, чем название
            self._names = sorted(
                ((n, i) for n, i in self.store.all_company_names(registry_only=True) if n and len(n) >= 4),
                key=lambda x: -len(x[0]),
            )
        return self._names

    # ------------------------------------------------------------------------
    def resolve(self, ev: Event, text: str, polarity: str) -> list[Event]:
        """Вернуть событие(я), привязанные к компаниям реестра, или одно со статусом unresolved."""
        if ev.okved_targets or ev.type == "INDUSTRY_SUPPORT":
            return self._fan_out(ev, text)

        self._code, self._lookup_failed = "company_unknown", False
        inns, reasons = self._identify(ev, text, polarity)
        if not inns:
            ev.status, ev.reasons, ev.reason_code = "unresolved", reasons, self._code
            return [ev]
        msp = []
        for inn in inns:
            c = self.store.company(inn) or {}
            historical = ev.type in {"LIQUIDATION","BANKRUPTCY"} and c.get("was_msp")
            if c.get("is_msp") or historical:
                msp.append(inn)
                if historical and not c.get("is_msp"):
                    reasons.append("Принадлежность к МСП подтверждена предыдущей записью реестра")
        if not msp:
            c = self.store.company(inns[0]) or {}
            ev.inn = inns[0]
            self.enrich(ev)
            ev.status, ev.reason_code = "not_msp", "not_msp"
            ev.reasons = reasons + [f"{c.get('name') or inns[0]} (ИНН {inns[0]}) не входит в реестр МСП — сигнал не выдаётся"]
            return [ev]
        inns = msp
        out = []
        for inn in inns:
            e = ev if len(inns) == 1 else replace(ev, id="", inn=inn, sources=[])
            e.inn = inn
            e.reasons = list(reasons)
            e.reason_code = "mapped"
            self.enrich(e)
            out.append(e)
        return out

    def _known(self, inn: str) -> dict | None:
        """Компания из локальной БД или (если включено) из ЕГРЮЛ/реестра МСП онлайн."""
        c = self.store.company(inn)
        if c or not self.online:
            return c
        try:
            c = self.online.company(inn)
        except Exception as exc:  # сбой внешней проверки — не то же самое, что «не найдено»
            log.warning("онлайн-проверка ИНН %s не удалась: %s", inn, exc)
            self._lookup_failed = True
            return None
        if c:
            self.refresh()
        return c

    def _identify(self, ev: Event, text: str, polarity: str) -> tuple[list[str], list[str]]:
        where = "в ЕГРЮЛ" if self.online else "в реестре МСП"
        defendants = _DEFENDANT_QUOTE_RE.findall(text) if polarity == "risk" else []
        if ev.type in {"COURT_CLAIM", "ENFORCEMENT"}:
            if ev.role in {"claimant", "creditor", "истец", "взыскатель"} or (
                not defendants and re.search(r"\b(истец|взыскатель|подал[аи]? иск)\b", text, re.I)
            ):
                self._code = "company_ambiguous"
                return [], ["Указан инициатор взыскания, должник требует подтверждения"]
            if defendants and ev.inn:
                named = self._known(ev.inn) or {}
                if not registered_names(named).intersection(norm_company(n) for n in defendants):
                    self._code = "company_ambiguous"
                    return [], ["ИНН не соответствует указанному в публикации ответчику"]
        reported_name = norm_company(ev.company_name or "")
        owners = {norm_company(owner) for brand,owner in _BRAND_OWNER.findall(text)
                  if norm_company(brand) == reported_name}
        if len(owners) > 1:
            self._code = "company_ambiguous"
            return [], ["Для бренда названы разные юридические лица"]
        actor = next(iter(owners),reported_name)
        ogrns = set(_OGRN.findall(text))
        if actor and len(ogrns) == 1 and not defendants:
            rows = self.store.rows("SELECT * FROM companies WHERE ogrn=?", (next(iter(ogrns)),))
            if len(rows) == 1 and (not ev.inn or ev.inn == rows[0]["inn"]):
                names = registered_names(rows[0])
                # Опечатку допускаем только при точном независимом регистрационном номере.
                near = any(SequenceMatcher(None, actor, n, autojunk=False).ratio() >= settings()["resolver"]["name_similarity"]
                           for n in names if len(n) >= 5 and len(actor) >= 5)
                orgs = {norm_company(n) for n in find_org_names(text)}
                if (actor in names or near) and orgs.issubset({actor,reported_name} | names):
                    return [rows[0]["inn"]], ["ОГРН совпал с реестром, наименование стороны подтверждено"]
        if ev.inn:
            if not inn_is_valid(ev.inn):
                self._code = "inn_invalid"
                return [], [f"ИНН {ev.inn} не проходит проверку контрольной суммы"]
            company = self._known(ev.inn)
            if not company:
                if self._lookup_failed:
                    self._code = "lookup_failed"
                    return [], [f"ИНН {ev.inn}: внешняя проверка (ЕГРЮЛ/реестр МСП) не ответила"]
                if not self.online:
                    self._code = "registry_missing"
                return [], [f"ИНН {ev.inn} не найден {where}"]
            names = registered_names(company)
            variants = {v for v in name_variants(ev.company_name or "") | {actor} if v}
            generic = not (variants - _GENERIC_ACTORS)  # «Индивидуальный предприниматель» без ФИО — имени нет
            if ev.company_name and not generic and not variants.intersection(names):
                self._code = "company_ambiguous"
                return [], ["Наименование в событии расходится с владельцем ИНН"]
            return [ev.inn], ["ИНН указан в источнике и сверен с реестром"]

        inns = set(find_inns(text))
        if not defendants and not ev.company_name and len(inns) == 1 and self._known(next(iter(inns))):
            return list(inns), ["Единственный ИНН из текста подтверждён"]
        if not defendants and not ev.company_name and len(inns) > 1:
            self._code = "company_ambiguous"
            return [], ["Несколько ИНН без установленной роли"]

        candidates: list[str] = []
        if ev.company_name:
            candidates.append(actor if owners else ev.company_name)
        org_names = find_org_names(text)
        # в рисковом событии с явным ответчиком («иск к „Х“») истец не рассматривается
        pool = [n for n in (defendants if defendants else org_names + find_quoted(text)) if plausible_company(n)]
        if defendants:
            candidates = list(dict.fromkeys(defendants))
        elif not candidates:
            candidates = list(dict.fromkeys(pool))
        if ev.type in {"COURT_CLAIM", "ENFORCEMENT"} and ev.role == "subject" and re.search(
            r"подал\w* (?:\w+ ){0,2}иск|\bистец\b|\bвзыскатель\b", norm(text)) and not defendants:
            self._code = "company_ambiguous"
            return [], ["В источнике назван истец, ИНН ответчика не установлен"]
        for cand in candidates:
            rows = self.store.companies_by_norm(norm_company(cand))
            if inns:
                identified = [r for r in rows if r["inn"] in inns]
                if len(identified) == 1:
                    return [identified[0]["inn"]], ["Название стороны и ИНН совпали с реестром"]
                if len(inns) == 1 and rows and not identified:
                    self._code = "company_ambiguous"
                    return [], ["ИНН и наименование стороны относятся к разным компаниям"]
            if self.online:
                # в реестре МСП нет крупных тёзок («Магнит» МСП ≠ ПАО «Магнит»), поэтому при доступном
                # ЕГРЮЛ по названию сопоставляем только с уже проверенными в ЕГРЮЛ компаниями
                rows = [r for r in rows if (r.get("origin") or "registry") != "registry"]  # + registry+egrul
            if len(rows) == 1:
                return [rows[0]["inn"]], [f"Компания «{cand}» сопоставлена с базой компаний по названию"]
            if len(rows) > 1:
                attrs = ev.attributes or {}
                identified = [r for r in rows if (attrs.get("ogrn") and r.get("ogrn") == attrs["ogrn"])
                              or (r.get("okved") and re.search(r"ОКВЭД\s*" + re.escape(r["okved"]) + r"(?![.\d])", text, re.I))]
                picked = identified[0]["inn"] if len(identified) == 1 else self._by_region(rows,text)
                if picked:
                    return [picked], [f"«{cand}»: несколько тёзок, выбрана по региону из текста"]
                self._code = "company_ambiguous"
                return [], [f"«{cand}»: {len(rows)} компании с таким названием, нельзя однозначно определить ИНН"]

        # свободный поиск названий по тексту — только без онлайн-ЕГРЮЛ (демо, тесты, офлайн): при доступном
        # ЕГРЮЛ он даёт ложные совпадения с топонимами («ESPO в Китае… Сибирь» → ООО «СИБИРЬ», 05.12.2026)
        found = [] if candidates or self.online else self._scan_names(text)
        if found:
            if polarity == "risk" and len(found) > 1:
                self._code = "company_ambiguous"
                return [], ["Несколько сторон без однозначного должника"]
            return found, ["Название компании найдено в тексте и сверено с базой компаний"]

        notes: list[str] = []
        codes: list[str] = []
        if self.online:
            # онлайн ищем только то, что в тексте явно названо организацией (ООО «Х», компания «Х»),
            # иначе названия фильмов и проектов в кавычках давали бы случайных тёзок из ЕГРЮЛ
            # плюс название в кавычках в начале заголовка: «Глоракс» не готов погасить облигации...
            lead = _LEAD_QUOTE_RE.match(ev.title or "")
            # (подлежащее заголовка идёт первым: «УльтимаТек» развернёт сеть для АО «Павлик» — событие УльтимаТек)
            online = [actor if owners else ev.company_name] if ev.company_name and not defendants else []
            online += [d for d in defendants if d not in online]
            if not (ev.attributes or {}).get("actor_grounded"):
                if lead and not defendants:
                    online.append(lead.group(1).strip())
                online += [c for c in org_names if c not in online and not defendants]
            attrs = ev.attributes or {}
            if attrs.get("brand") and ev.company_name:
                # бренд в публикации связан с юрлицом, названным в ней же («директор ООО „Дрэгонфлай“ …
                # Компания DRAGONFLY»): ищем юрлицо, бренд остаётся доказательством связи
                linked = [n for n in find_org_names(text) if translit_match(ev.company_name, n)]
                if len(linked) == 1:
                    notes.append(f"Бренд {ev.company_name} связан с юрлицом «{linked[0]}», названным в той же публикации")
                    online = [linked[0]] + [c for c in online if c != linked[0]]
            for cand in online[:MAX_ONLINE_NAMES]:
                try:
                    company, note = self.online.find_by_name(cand, text)
                except Exception as exc:
                    log.warning("поиск «%s» в ЕГРЮЛ не удался: %s", cand, exc)
                    notes.append(f"«{cand}»: ЕГРЮЛ недоступен ({type(exc).__name__})")
                    codes.append("lookup_failed")
                    continue
                notes.append(note)
                codes.append(getattr(self.online, "last_code", None) or "company_unknown")
                if company:
                    self.refresh()
                    return [company["inn"]], [note]
                grounded_sales = (polarity == "sales" and attrs.get("actor_grounded")
                                  and norm_company(cand) == norm_company(ev.company_name or ""))
                if self.discovery is not None and (codes[-1] == "company_ambiguous"
                                                     or codes[-1] == "company_unknown" and grounded_sales):
                    aliases = (ev.company_name,) if ev.company_name and ev.company_name != cand else ()
                    found = self.discovery.discover(cand, text, "object" if cand in defendants else "subject", aliases)
                    notes.append(found["reason"])
                    if found["status"] == "mapped":
                        company = self._known(found["inn"])
                        if company:
                            self.refresh()
                            return [found["inn"]], notes
        for code in ("company_ambiguous", "lookup_failed"):  # тёзки важнее сбоя, сбой важнее «не найдено»
            if code in codes:
                self._code = code
                break
        if self._lookup_failed and self._code == "company_unknown":
            self._code = "lookup_failed"
        return [], notes or [f"Компания не найдена {where}"]

    def _scan_names(self, text: str) -> list[str]:
        hay = " " + norm_company(text) + " "
        found: list[str] = []
        for name, inn in self.names:
            if f" {name} " in hay and inn not in found:
                # название из одного слова должно стоять в тексте как имя собственное: «рост дефолтов»
                # не означает ООО «РОСТ» (регрессия 05.12.2026 на снимке с малым справочником)
                if len(self.store.companies_by_norm(name)) == 1 and (" " in name or _proper(name, text)):
                    found.append(inn)
                hay = hay.replace(f" {name} ", " ")
        return found

    def _by_region(self, rows: list[dict], text: str) -> str | None:
        t = norm(text)
        hits = [r["inn"] for r in rows if r.get("region") and norm(r["region"]).split()[0][:6] in t]
        return hits[0] if len(hits) == 1 else None

    # ------------------------------------------------------------------------
    def _fan_out(self, ev: Event, text: str) -> list[Event]:
        targets = ev.okved_targets or [
            code for rx, codes in self.industries if rx.search(norm(text)) for code in codes
        ]
        if not targets:
            ev.status, ev.reasons = "unresolved", ["Отраслевое событие: не удалось определить ОКВЭД"]
            ev.reason_code = "industry_no_okved"
            return [ev]
        regions = program_regions(text)
        if not regions and re.search(r"(?:только|исключительно) на территории", norm(text)):
            ev.status, ev.reason_code, ev.reasons = "unresolved", "industry_no_companies", ["Уточнить территорию программы"]
            return [ev]
        companies,total = self.store.companies_by_okved(targets,limit=FAN_OUT_LIMIT,regions=regions)
        scope = ", ".join(regions) or "по России"
        out = []
        for c in companies:
            e = replace(ev, id="", inn=c["inn"], okved_targets=targets, sources=[])
            e.reasons = [f"Отраслевое событие: ОКВЭД {c['okved']} входит в {', '.join(targets)} "
                         f"(компаний МСП с такими ОКВЭД в реестре: {total}; выбраны крупнейшие, {scope})"]
            self.enrich(e)
            out.append(e)
        if not out:
            hint = "" if self.registry_size else " (реестр не загружен: python -m engine init --registry <файл ФНС>)"
            ev.status, ev.reasons = "unresolved", [
                f"В загруженном реестре МСП нет компаний с ОКВЭД {', '.join(targets)}{hint}"]
            ev.reason_code = "industry_no_companies"
            return [ev]
        return out

    def enrich(self, ev: Event) -> None:
        c = self.store.company(ev.inn) or {}
        age = None
        if c.get("reg_date"):
            try:
                age = (date.today() - date.fromisoformat(c["reg_date"])).days
            except ValueError:
                pass
        ev.company_name = c.get("name") or ev.company_name
        ev.company = {
            "name": c.get("name"),
            "okved": c.get("okved"),
            "region": c.get("region"),
            "msp_category": c.get("msp_category"),
            "employees": c.get("employees"),
            "reg_date": c.get("reg_date"),
            "age_days": age,
            "status": c.get("status"),
            "founder_inn": c.get("founder_inn"),
        }

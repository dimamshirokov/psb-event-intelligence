"""Идентификация компании (ИНН) и обогащение события сведениями из реестра МСП."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from datetime import date
from pathlib import Path

from .models import Event
from .store import Store
from .textutil import find_inns, find_org_names, find_quoted, inn_is_valid, norm, norm_company, regional_scope

log = logging.getLogger("engine.resolve")
_LEAD_QUOTE_RE = re.compile(r"^\s*[«\"“]([^»\"”]{2,60})[»\"”]\s+[а-яё]")
# ответчик/должник в рисковом событии: «иск к „М.Видео“», «против „Х“», «у „Х“», «в отношении „Х“»
_DEFENDANT_QUOTE_RE = re.compile(r"(?:\bк|\bпротив|\bу|в отношении)\s+(?:[А-ЯA-Z]{2,4}\s+)?[«\"“]([^»\"”]{2,60})[»\"”]")
MAX_ONLINE_NAMES = 3
SCAN_LIMIT = 50_000  # свободный поиск названий по тексту — только для небольшого реестра (на 7 млн имён
                     # почти любое слово — чьё-то название)
FAN_OUT_LIMIT = 50   # компаний на одно отраслевое событие  # онлайн-запросов по названиям на один документ (ЕГРЮЛ медленный и с лимитами)

INDUSTRIES = Path(__file__).resolve().parent.parent / "config" / "industries.json"


class Resolver:
    """Идентификация: локальная БД компаний, затем (если задан ``online``) ЕГРЮЛ и реестр МСП ФНС.

    Компании, найденные онлайн, кэшируются в таблице companies с признаком is_msp.
    Сигналы получают только компании из реестра МСП; остальные события пишутся со
    статусом ``not_msp`` («не МСП») и причиной.
    """

    def __init__(self, store: Store, online=None) -> None:
        self.store = store
        self.online = online
        cfg = json.loads(INDUSTRIES.read_text(encoding="utf-8"))
        self.industries = [(re.compile(k), v) for k, v in cfg.items() if not k.startswith("_")]
        self._names: list[tuple[str, str]] | None = None
        self._registry_size: int | None = None

    def refresh(self) -> None:
        self._names = None
        self._registry_size = None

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

        inns, reasons = self._identify(ev, text, polarity)
        if not inns:
            ev.status, ev.reasons = "unresolved", reasons
            return [ev]
        msp = [i for i in inns if (self.store.company(i) or {}).get("is_msp", 1)]
        if not msp:
            c = self.store.company(inns[0]) or {}
            ev.inn = inns[0]
            self.enrich(ev)
            ev.status = "not_msp"
            ev.reasons = reasons + [f"{c.get('name') or inns[0]} (ИНН {inns[0]}) не входит в реестр МСП — сигнал не выдаётся"]
            return [ev]
        inns = msp
        out = []
        for inn in inns:
            e = replace(ev, id="", inn=inn, sources=[])
            e.reasons = list(reasons)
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
        except Exception as exc:
            log.warning("онлайн-проверка ИНН %s не удалась: %s", inn, exc)
            return None
        if c:
            self.refresh()
        return c

    def _identify(self, ev: Event, text: str, polarity: str) -> tuple[list[str], list[str]]:
        where = "в ЕГРЮЛ" if self.online else "в реестре МСП"
        if ev.type in {"COURT_CLAIM", "ENFORCEMENT"} and ev.subject_role in {"claimant", "creditor"}:
            return [], ["Указанная компания выступает заявителем"]
        if ev.inn:
            if not inn_is_valid(ev.inn):
                return [], [f"ИНН {ev.inn} не проходит проверку контрольной суммы"]
            if not self._known(ev.inn):
                return [], [f"ИНН {ev.inn} не найден {where}"]
            return [ev.inn], ["ИНН указан в источнике и сверен с реестром"]

        inns = set(find_inns(text))
        org_names = find_org_names(text)
        defendants = _DEFENDANT_QUOTE_RE.findall(text) if polarity == "risk" else []
        if ev.type in {"COURT_CLAIM", "ENFORCEMENT"}:
            role_blocks = re.findall(r"\b(?:ответчик|должник)\b\s*[:—-]?\s*([^.;\n]*)", text, re.I)
            role_inns = {inn for block in role_blocks for inn in find_inns(
                re.split(r"\b(?:истец|взыскатель|кредитор)\b", block, flags=re.I)[0])}
            if role_inns:
                if len(role_inns) == 1 and self._known(next(iter(role_inns))):
                    ev.subject_role = "defendant" if ev.type == "COURT_CLAIM" else "debtor"
                    return list(role_inns), ["ИНН указан у ответчика или должника"]
                return [], ["Не удалось однозначно определить ответчика или должника"]
            defendants = [name for block in role_blocks for name in find_quoted(block)] or defendants
            if defendants:
                ev.subject_role = "defendant" if ev.type == "COURT_CLAIM" else "debtor"
            elif re.search(r"\b(?:истец|взыскатель|кредитор)\b|\bподал\w* (?:\w+ ){0,2}иск", text, re.I):
                return [], ["Источник называет заявителя, требуется проверка ответчика"]
        if not defendants and len(inns) == 1 and self._known(next(iter(inns))):
            return list(inns), ["ИНН найден в тексте и сверен с реестром"]
        if len(inns) > 1 and not defendants and not ev.company_name:
            return [], ["Несколько ИНН без однозначной привязки события"]
        candidates = [ev.company_name] if ev.company_name and not defendants else []
        # в рисковом событии с явным ответчиком («иск к „Х“») истец не рассматривается
        pool = defendants if defendants else org_names + find_quoted(text)
        candidates += [c for c in pool if c not in candidates]
        for cand in candidates:
            rows = self.store.companies_by_norm(norm_company(cand))
            if self.online:
                # в реестре МСП нет крупных тёзок («Магнит» МСП ≠ ПАО «Магнит»), поэтому при доступном
                # ЕГРЮЛ по названию сопоставляем только с уже проверенными в ЕГРЮЛ компаниями
                rows = [r for r in rows if (r.get("origin") or "registry") != "registry"]  # + registry+egrul
            if len(rows) == 1:
                return [rows[0]["inn"]], [f"Компания «{cand}» сопоставлена с базой компаний по названию"]
            if len(rows) > 1:
                picked = self._by_region(rows, text)
                if picked:
                    return [picked], [f"«{cand}»: несколько тёзок, выбрана по региону из текста"]
                return [], [f"«{cand}»: {len(rows)} компании с таким названием, нельзя однозначно определить ИНН"]

        found = [] if defendants else self._scan_names(text)
        if found:
            if polarity == "risk" and len(found) > 1:
                return [], ["В тексте несколько компаний, роль ответчика требует проверки"]
            return found, ["Название компании найдено в тексте и сверено с базой компаний"]

        notes: list[str] = []
        if self.online:
            # онлайн ищем только то, что в тексте явно названо организацией (ООО «Х», компания «Х»),
            # иначе названия фильмов и проектов в кавычках давали бы случайных тёзок из ЕГРЮЛ
            # плюс название в кавычках в начале заголовка: «Глоракс» не готов погасить облигации...
            lead = _LEAD_QUOTE_RE.match(ev.title or "")
            # (подлежащее заголовка идёт первым: «УльтимаТек» развернёт сеть для АО «Павлик» — событие УльтимаТек)
            online = [ev.company_name] if ev.company_name and not defendants else []
            online += [d for d in defendants if d not in online]
            if lead and not defendants:
                online.append(lead.group(1).strip())
            online += [c for c in org_names if c not in online and not defendants]
            for cand in online[:MAX_ONLINE_NAMES]:
                try:
                    company, note = self.online.find_by_name(cand, text)
                except Exception as exc:
                    log.warning("поиск «%s» в ЕГРЮЛ не удался: %s", cand, exc)
                    notes.append(f"«{cand}»: ЕГРЮЛ недоступен ({type(exc).__name__})")
                    continue
                notes.append(note)
                if company:
                    self.refresh()
                    return [company["inn"]], [note]
        return [], notes or [f"Компания не найдена {where}"]

    def _scan_names(self, text: str) -> list[str]:
        hay = " " + norm_company(text) + " "
        found: list[str] = []
        for name, inn in self.names:
            if f" {name} " in hay and inn not in found:
                if len(self.store.companies_by_norm(name)) == 1:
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
            return [ev]
        regions = ev.region_targets or regional_scope(text)
        if not regions and re.search(r"(?:только|исключительно) на территории|только для резидентов", norm(text)):
            ev.status = "unresolved"
            ev.reasons = ["Территория программы ограничена, требуется уточнить регион"]
            return [ev]
        companies, total = self.store.companies_by_okved(targets, regions=regions, limit=FAN_OUT_LIMIT)
        scope = ", ".join(regions) if regions else "по России"
        out = []
        for c in companies:
            e = replace(ev, id="", inn=c["inn"], okved_targets=targets, region_targets=regions, sources=[])
            e.reasons = [f"Отраслевое событие: ОКВЭД {c['okved']} входит в {', '.join(targets)} "
                         f"(компаний МСП с такими ОКВЭД в реестре: {total}; выбраны крупнейшие, {scope})"]
            self.enrich(e)
            out.append(e)
        if not out:
            hint = "" if self.registry_size else " (реестр не загружен: python -m engine init --registry <файл ФНС>)"
            ev.status, ev.reasons = "unresolved", [
                f"В загруженном реестре МСП нет компаний с ОКВЭД {', '.join(targets)} ({scope}){hint}"]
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

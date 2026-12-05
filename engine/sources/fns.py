"""Онлайн-сервисы ФНС: идентификация компании и проверка статуса МСП.

* ЕГРЮЛ (egrul.nalog.ru): поиск по ИНН/ОГРН/названию → ИНН, ОГРН, наименование, регион,
  дата прекращения деятельности. Двухшаговый протокол: POST query → {t}, GET /search-result/{t}.
* Реестр МСП (rmsp.nalog.ru/search-proc.json): категория (микро/малое/среднее), ОКВЭД,
  среднесписочная численность. Компании нет в выдаче → не МСП.
* «Прозрачный бизнес» (pb.nalog.ru): статус ЮЛ («в стадии ликвидации», «реорганизация»...).
Сервис блокировок счетов (service.nalog.ru/bi.do) не подключён: после первого запроса с IP
он требует капчу («Требуется ввести цифры с картинки»).

Все ответы кэшируются в SQLite (store.lookup_cache), между запросами к одному хосту
выдерживается пауза. Транспорт подменяется в тестах (параметр ``http``).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime

from ..store import Store
from ..textutil import inn_is_valid, norm, norm_company, region_mentioned
from .base import RateLimiter, http_request

log = logging.getLogger("engine.fns")

EGRUL = "https://egrul.nalog.ru"
RMSP = "https://rmsp.nalog.ru/search-proc.json"
PB = "https://pb.nalog.ru"
CATEGORY = {1: "микро", 2: "малое", 3: "среднее"}
DAY = 86_400.0


class CaptchaRequired(RuntimeError):
    pass


def _iso(d: str | None) -> str | None:
    if not d:
        return None
    try:
        return datetime.strptime(d[:10], "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def pretty_name(name: str) -> str:
    """ООО "ПЕКАРНЯ "НАДЕЖДА"" → ООО «ПЕКАРНЯ "НАДЕЖДА"»: внешние кавычки — ёлочки."""
    m = re.match(r'^([^"]*?)"(.*)"$', name or "")
    if not m:
        return name or ""
    inner = m.group(2)
    if inner.count('"') % 2:  # в ЕГРЮЛ вложенная закрывающая кавычка сливается с внешней
        inner += '"'
    return f"{m.group(1)}«{inner}»"


def status_from_text(text: str | None) -> str:
    t = norm(text or "")
    if not t:
        return "unknown"
    if re.search(r"деятельность прекращена|прекратил[оа]? деятельность|юридическое лицо ликвидировано|исключен[оа]? из егрюл", t):
        return "liquidated"
    if "ликвидац" in t or "ликвидир" in t:
        return "liquidating"
    if "банкрот" in t or "несостоятел" in t:
        return "bankruptcy"
    if "реорганизац" in t:
        return "reorganizing"
    if "исключ" in t:
        return "exclusion_pending"
    return "active" if re.search(r"\bдействующ",t) else "unknown"


class FnsClient:
    def __init__(self, store: Store, http=http_request, interval: float = 1.2, sleep=time.sleep) -> None:
        self.store = store
        self.http = http
        self.sleep = sleep
        self.limiter = RateLimiter(interval)
        self.calls = 0
        self.errors: list[str] = []
        self._local = threading.local()
        self.last_code = None  # машинный код последнего find_by_name: mapped | company_unknown | company_ambiguous

    # --- транспорт -------------------------------------------------------------
    @property
    def last_code(self):
        return getattr(self._local, "last_code", None)

    @last_code.setter
    def last_code(self, value):
        self._local.last_code = value

    def _json(self, url: str, data: dict | None = None) -> dict:
        self.calls += 1
        raw = self.http(url, data=data, timeout=40, limiter=self.limiter)
        return json.loads(raw.decode("utf-8"))

    def _cached(self, key: str, ttl: float, fn):
        hit = self.store.cache_get(key, ttl)
        if hit is not None:
            return hit
        value = fn()
        self.store.cache_put(key, value)
        return value

    # --- ЕГРЮЛ -----------------------------------------------------------------
    def egrul_search(self, query: str, region: str | None = None) -> dict:
        """{"rows": [...], "total": N}: строки ЕГРЮЛ в нормализованном виде. region — код субъекта ФНС
        (фильтр формы ЕГРЮЛ), чтобы среди тысяч тёзок найти юрлицо из названного в тексте региона."""

        def go() -> dict:
            form = {"query": query, "vyp3CaptchaToken": "", "page": ""}
            if region:
                form["region"] = region
            first = self._json(EGRUL + "/", form)
            if first.get("captchaRequired"):
                raise CaptchaRequired("ЕГРЮЛ требует капчу")
            for _ in range(5):
                self.sleep(1.0)
                res = self._json(f"{EGRUL}/search-result/{first['t']}?r={int(time.time() * 1000)}")
                if res.get("status") != "wait":
                    break
            rows = res.get("rows", [])
            return {"rows": [self._egrul_row(r) for r in rows], "total": int(rows[0].get("tot", len(rows))) if rows else 0}

        return self._cached(f"egrul:{norm(query)}" + (f":r{region}" if region else ""), 7 * DAY, go)

    @staticmethod
    def _egrul_row(r: dict) -> dict:
        return {
            "inn": r.get("i"), "ogrn": r.get("o"), "name": pretty_name(r.get("c") or r.get("n") or ""),
            "full_name": r.get("n"), "region": r.get("rn"), "kind": r.get("k"),
            "end_date": _iso(r.get("e")), "reg_date": None if r.get("e") else _iso(r.get("r")),
        }

    # --- реестр МСП --------------------------------------------------------------
    def msp(self, inn: str) -> dict | None:
        def go():
            res = self._json(RMSP, {"mode": "quick", "query": inn, "page": "", "sort": "ASC",
                                    "sortField": "NAME_EX", "pageSize": "10"})
            for r in res.get("data", []):
                if r.get("inn") == inn:
                    return {
                        "category": CATEGORY.get(r.get("category")), "is_active": r.get("is_active") == 1
                        and not r.get("dtregistryout"), "okved": r.get("okved1"), "okved_name": r.get("okved1name"),
                        "employees": r.get("od2_sschr"), "in_registry_since": _iso(r.get("dtregistry")),
                    }
            return {"is_active": False}

        return self._cached(f"msp:{inn}", 3 * DAY, go)

    # --- «Прозрачный бизнес»: статус ЮЛ ---------------------------------------------
    def pb_card(self, inn: str) -> dict | None:
        def go():
            first = self._json(PB + "/search-proc.json", {"mode": "search-all", "queryAll": inn,
                                                          "page": "1", "pageSize": "10"})
            if first.get("captchaRequired"):
                raise CaptchaRequired("pb.nalog.ru требует капчу")
            self.sleep(1.0)
            res = self._json(PB + "/search-proc.json", {"id": first["id"], "method": "get-response"})
            for r in (res.get("ul") or {}).get("data", []):
                if r.get("inn") == inn:
                    return {"status_text": r.get("sulst_name_ex") or "", "liquidated": r.get("pr_liq") == "1",
                            "okved": r.get("okved2main"), "region": (r.get("regionname") or "").title() or None,
                            "reg_date": _iso(r.get("dtogrn"))}
            return {}

        return self._cached(f"pb:{inn}", DAY, go)

    # --- сборка карточки компании для таблицы companies ------------------------------
    def company(self, inn: str, egrul_row: dict | None = None) -> dict | None:
        """Карточка по ИНН (ЕГРЮЛ + реестр МСП + статус), сохраняется в companies."""
        if not inn_is_valid(inn):
            return None
        row = egrul_row
        if row is None:
            rows = [r for r in self.egrul_search(inn)["rows"] if r["inn"] == inn]
            if not rows:
                return None
            row = rows[0]
        local = self.store.company(inn)
        in_registry = bool(local) and (local.get("origin") or "registry").startswith("registry")
        if row.get("end_date"):
            msp = {"is_active": False}
        elif in_registry and local["is_msp"]:  # загруженный реестр МСП ФНС — без онлайн-запроса
            msp = {"is_active": True, "category": local["msp_category"], "okved": local["okved"],
                   "employees": local["employees"]}
        else:  # реестр не загружен или компания включена в него после выгрузки — онлайн rmsp
            msp = self.msp(inn)
        status = "liquidated" if row.get("end_date") else "active"
        okved = msp.get("okved")
        reg_date = row.get("reg_date")
        region = row.get("region")
        if msp.get("is_active") and row.get("kind") != "fl":  # статус и ОКВЭД ЮЛ — только для МСП (экономим запросы)
            try:
                pb = self.pb_card(inn) or {}
            except Exception as exc:  # статус — обогащение, его отказ не мешает идентификации
                log.info("pb.nalog.ru: %s", exc)
                pb = {}
            status = status_from_text(pb.get("status_text")) if not pb.get("liquidated") else "liquidated"
            okved = okved or pb.get("okved")
            reg_date = reg_date or pb.get("reg_date")
        company = {
            "inn": inn, "ogrn": row.get("ogrn"), "name": row["name"], "norm_name": norm_company(row["name"]),
            "legal_name":row.get("full_name") or (local or {}).get("legal_name"),
            "norm_legal_name":norm_company(row.get("full_name") or (local or {}).get("legal_name") or "") or None,
            "okved": okved, "region": region,
            "msp_category": msp.get("category") if msp.get("is_active") else None,
            "reg_date": reg_date, "employees": msp.get("employees"), "status": status, "founder_inn": None,
            "is_msp": 1 if msp.get("is_active") else 0, "origin": "registry+egrul" if in_registry else "fns_online",
            "okved_extra": local.get("okved_extra") if in_registry else None,
            "checked_at": datetime.now().replace(microsecond=0).isoformat(),
        }
        self.store.upsert_companies([company])
        return company

    def find_by_name(self, name: str, text: str = "") -> tuple[dict | None, str]:
        """Компания по названию: единственное точное совпадение среди действующих ЮЛ ЕГРЮЛ.

        Возвращает (карточка | None, пояснение). Тёзки разводятся по региону из текста;
        если выдача слишком широкая или тёзок не развести — ИНН не присваивается.
        """
        key = norm_company(name)
        if len(key) < 3:
            self.last_code = "company_unknown"
            return None, f"«{name}»: слишком короткое название для поиска в ЕГРЮЛ"
        res = self.egrul_search(name)
        exact = [r for r in res["rows"] if norm_company(r["name"]) == key or norm_company(r["full_name"] or "") == key]
        explicit_ip = re.search(r"(?<!\w)ИП\s+" + r"\s+".join(re.escape(part) for part in key.split()) + r"(?!\w)",
                                norm(text).replace("ё", "е"), re.IGNORECASE) if len(key.split()) >= 3 else None
        alive = [r for r in exact if not r.get("end_date") and (r.get("kind") == "fl") == bool(explicit_ip)]
        if not alive:
            # действующей компании нет: тёзка, прекративший деятельность (ООО «СБЕР» 2018 г.), — почти
            # наверняка другое юрлицо, а новость — о живом бизнесе. ИНН не присваиваем.
            self.last_code = "company_unknown"
            if exact:
                return None, (f"«{name}»: в ЕГРЮЛ только прекратившие деятельность тёзки "
                              f"(например, ИНН {exact[0]['inn']}, {exact[0]['end_date']}), ИНН не присвоен")
            return None, f"«{name}»: в ЕГРЮЛ нет действующей компании с таким названием"
        if res["total"] > len(res["rows"]) and len(exact) >= 2:
            # выдача постраничная и на первой странице уже несколько точных тёзок — остальные могут быть
            # дальше; «единственный» кандидат первой страницы ИНН не доказывает (Дольче Вита, 05.12.2026)
            self.last_code = "company_ambiguous"
            return None, f"«{name}»: в ЕГРЮЛ {res['total']} совпадений и несколько точных тёзок, нужен поиск по признакам"
        if len(alive) > 1:
            by_region = [r for r in alive if r.get("region") and region_mentioned(r["region"], text, name)]
            if len(by_region) != 1:
                self.last_code = "company_ambiguous"
                return None, f"«{name}»: в ЕГРЮЛ {len(alive)} действующих тёзки, ИНН однозначно не определить"
            alive = by_region
        if res["total"] > len(res["rows"]) and len(exact) == len(res["rows"]):
            self.last_code = "company_ambiguous"
            return None, f"«{name}»: в ЕГРЮЛ {res['total']} совпадений, нужна уточняющая информация"
        r = alive[0]
        self.last_code = "mapped"
        registry = "ЕГРИП" if explicit_ip else "ЕГРЮЛ"
        return self.company(r["inn"], r), f"«{name}» найден(а) в {registry} онлайн: ИНН {r['inn']}, ОГРН {r['ogrn']}"

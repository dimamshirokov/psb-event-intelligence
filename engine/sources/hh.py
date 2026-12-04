"""Вакансии hh.ru: число открытых вакансий работодателя; рост → событие HIRING_GROWTH.

Watchlist — компании МСП, уже найденные движком (таблица companies, is_msp=1).
Работодатель ищется по названию компании без организационной формы; принимается только
единственное точное совпадение названия (hh не публикует ИНН работодателя).

Публичный API hh.ru (api.hh.ru) с декабря 2025 отвечает 403 на анонимные запросы, поэтому:
* если задан ``HH_TOKEN`` (токен приложения с dev.hh.ru) — используется API;
* иначе — публичная страница «Каталог компаний» hh.ru/employers_list?query=…, где у работодателя
  указано число открытых вакансий.
Первый опрос фиксирует базу, событие появляется при росте на следующих опросах.
"""
from __future__ import annotations

import html as htmllib
import json
import os
import re
import urllib.parse

from ..models import Document, now_iso
from ..store import Store
from ..textutil import norm_company
from .base import RateLimiter, Source, http_request

API = "https://api.hh.ru"
SITE = "https://hh.ru"
_EMPLOYER_RE = re.compile(r'href="/employer/(\d+)"')
_TAG_RE = re.compile(r"<[^>]+>")
_COUNT_RE = re.compile(r"(\d[\d\s  ]*)\s*ваканси")


def parse_employers_html(raw: str) -> list[dict]:
    """[{id, name, vacancies}] со страницы hh.ru/employers_list."""
    out: list[dict] = []
    marks = [(m.start(), m.group(1)) for m in _EMPLOYER_RE.finditer(raw)]
    for k, (pos, emp_id) in enumerate(marks):
        end = marks[k + 1][0] if k + 1 < len(marks) else pos + 4000
        chunk = raw[pos:end]
        text = " ".join(htmllib.unescape(_TAG_RE.sub(" | ", chunk)).split())
        parts = [p.strip() for p in text.split("|") if p.strip() and not p.strip().startswith("href")]
        name = parts[0] if parts else ""
        m = _COUNT_RE.search(text)
        count = int(re.sub(r"\D", "", m.group(1))) if m else 0
        if name and all(o["id"] != emp_id for o in out):
            out.append({"id": emp_id, "name": name, "vacancies": count})
    return out


class HhVacanciesSource(Source):
    def __init__(self, name: str = "hh", min_growth: float = 0.3, min_delta: int = 5, per_poll: int = 40,
                 http=http_request, token: str | None = None) -> None:
        self.name = name
        self.min_growth = min_growth
        self.min_delta = min_delta
        self.per_poll = per_poll
        self.http = http
        self.token = token if token is not None else os.environ.get("HH_TOKEN")
        self.limiter = RateLimiter(2.0)

    def _employers(self, query: str) -> list[dict]:
        if self.token:
            q = urllib.parse.urlencode({"text": query, "only_with_vacancies": "true", "per_page": 20})
            data = json.loads(self.http(f"{API}/employers?{q}", headers={"Authorization": f"Bearer {self.token}"},
                                        limiter=self.limiter))
            return [{"id": e["id"], "name": e["name"], "vacancies": e.get("open_vacancies", 0)} for e in data["items"]]
        q = urllib.parse.urlencode({"query": query})
        raw = self.http(f"{SITE}/employers_list?{q}", limiter=self.limiter).decode("utf-8", "ignore")
        return parse_employers_html(raw)

    def _match(self, company: dict) -> dict | None:
        key = company.get("norm_name") or norm_company(company["name"])
        if len(key) < 4:
            return None
        hits = [e for e in self._employers(key) if norm_company(e["name"]) == key]
        return hits[0] if len(hits) == 1 else None

    def fetch(self, store: Store) -> list[Document]:
        state = store.get_state(self.name)
        seen: dict = state.setdefault("companies", {})
        watch = store.msp_companies()
        if not watch:
            return []
        cursor = state.get("cursor", 0) % len(watch)
        batch = (watch[cursor:] + watch[:cursor])[: self.per_poll]
        state["cursor"] = cursor + len(batch)
        docs = []
        for company in batch:
            inn = company["inn"]
            try:
                emp = self._match(company)
            except Exception as exc:  # один сбой не останавливает обход watchlist
                state["last_error"] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            prev = seen.get(inn)
            if emp is None:
                seen[inn] = {"employer_id": None, "vacancies": None, "checked": now_iso()}
                continue
            found = emp["vacancies"]
            seen[inn] = {"employer_id": emp["id"], "vacancies": found, "checked": now_iso()}
            before = (prev or {}).get("vacancies")
            if before is not None and found - before >= self.min_delta and found >= before * (1 + self.min_growth):
                url = f"{SITE}/employer/{emp['id']}"
                docs.append(Document(
                    source="hh", source_type="vacancies", url=url, published_at=now_iso(),
                    title=f"{company['name']}: число вакансий на hh.ru выросло с {before} до {found}",
                    text=f"На hh.ru у работодателя «{emp['name']}» открыто {found} вакансий (было {before}).",
                    meta={"event_type": "HIRING_GROWTH", "inn": inn, "vacancies": found, "vacancies_prev": before,
                          "ref": f"hh:{emp['id']}:{found}"},
                ))
        store.set_state(self.name, state)
        return docs

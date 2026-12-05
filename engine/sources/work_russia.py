"""Открытые вакансии «Работы России»: прямые снимки по ИНН работодателя."""

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from ..models import Document
from ..textutil import inn_is_valid
from ..oss import drift
from .base import Source, http_request

API = "https://opendata.trudvsem.ru/api/v1/vacancies"


class WorkRussiaSource(Source):
    name = "work_russia"

    def __init__(
        self,
        per_poll=8,
        min_delta=3,
        min_growth=0.3,
        http=http_request,
        clock=lambda: datetime.now(timezone.utc),
    ):
        self.per_poll = per_poll
        self.min_delta = min_delta
        self.min_growth = min_growth
        self.http = http
        self.clock = clock

    def _vacancies(self, url, **params):
        data = json.loads(
            self.http(f"{url}?{urlencode(params)}", timeout=12, retries=1)
        )
        total = data.get("meta", {}).get("total")
        records = data.get("results", {}).get("vacancies", [])
        if (
            str(data.get("status")) != "200"
            or type(total) is not int
            or total < 0
            or not isinstance(records, list)
            or not min(total, 1) <= len(records) <= total
        ):
            raise ValueError("Работа России: неожиданный ответ API вакансий")
        return total, [record["vacancy"] for record in records]

    def _discover(self, store, since):
        _, records = self._vacancies(
            API, limit=100, modifiedFrom=since.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        candidates = {}
        for vacancy in records:
            employer = vacancy.get("company") or {}
            inn = str(employer.get("inn") or "")
            if inn in candidates or employer.get("hr-agency") or not inn_is_valid(inn):
                continue
            company = store.company(inn)
            if (
                company
                and company["is_msp"]
                and company.get("status") in (None, "active")
            ):
                candidates[inn] = company["name"]
        return candidates

    def _snapshot(self, endpoint, inn):
        page_size, max_pages = 100, 3
        total = None
        seen = {}
        for page in range(max_pages):
            reported, rows = self._vacancies(endpoint, limit=page_size, offset=page)
            if total is None:
                total = reported
            if reported != total or total > page_size * max_pages:
                return None
            for vacancy in rows:
                key = vacancy.get("id")
                employer = vacancy.get("company") or {}
                if not key or str(employer.get("inn")) != inn or employer.get("hr-agency") or key in seen:
                    return None
                seen[key] = (max(0, int(vacancy.get("work_places") or 0)), vacancy.get("vac_url"))
            if len(seen) == total:
                return seen
            if len(rows) < page_size:
                return None
        return None

    def fetch(self, store):
        now = self.clock().replace(microsecond=0)
        state = store.get_state(self.name)
        seen = {
            inn: item
            for inn, item in state.get("companies", {}).items()
            if now - datetime.fromisoformat(item["observed_at"]) <= timedelta(days=14)
        }
        candidates = self._discover(store, now - timedelta(days=1))
        due = sorted(
            (
                inn
                for inn in seen
                if now - datetime.fromisoformat(seen[inn]["observed_at"])
                >= timedelta(hours=6)
            ),
            key=lambda inn: seen[inn]["observed_at"],
        )
        new = [inn for inn in candidates if inn not in seen]
        new_slots = self.per_poll - min(len(due), max(1, self.per_poll // 2))
        added = new[:new_slots]
        batch = due[: self.per_poll - len(added)] + added
        docs = []
        incomplete = first_snapshots = 0
        for inn in batch:
            company = store.company(inn)
            if (
                not company
                or not company["is_msp"]
                or company.get("status") not in (None, "active")
            ):
                seen.pop(inn, None)
                continue
            endpoint = f"{API}/company/inn/{inn}"
            snapshot = self._snapshot(endpoint, inn)
            if snapshot is None:
                incomplete += 1
                continue
            count = len(snapshot)
            before = seen.get(inn)
            seen[inn] = {"count": count, "observed_at": now.isoformat(), "complete": True,
                         "vacancy_ids": sorted(snapshot), "work_places": sum(positions for positions, _ in snapshot.values())}
            # История полных снимков для рядов (ТЗ 2.0, 4.2): неполный снимок сюда не попадает, пропуск ≠ 0.
            drift.observe(store, inn, "active_vacancies", now.isoformat(), count, self.name, "полный снимок API по ИНН")
            drift.observe(store, inn, "work_places", now.isoformat(), seen[inn]["work_places"], self.name,
                          "сумма work_places полного снимка")
            if not before or not before.get("complete"):
                first_snapshots += 1
                continue
            if count - before["count"] < max(self.min_delta, before["count"] * self.min_growth):
                continue
            url = next((address for _, address in snapshot.values() if address), "")
            if (
                urlsplit(url).scheme != "https"
                or urlsplit(url).hostname != "trudvsem.ru"
            ):
                url = endpoint
            title = f"{company['name']}: на портале «Работа России» число вакансий выросло с {before['count']} до {count}"
            text = (
                f"По ИНН {inn} API портала показал {before['count']} вакансий {before['observed_at']} "
                f"и {count} вакансий {now.isoformat()}."
            )
            docs.append(
                Document(
                    self.name,
                    "vacancies",
                    title,
                    text,
                    url,
                    now.isoformat(),
                    {
                        "event_type": "HIRING_GROWTH",
                        "inn": inn,
                        "company": company["name"],
                        "vacancies": count,
                        "vacancies_prev": before["count"],
                        "quote": text,
                        "ref": f"{self.name}:{inn}:{now.date()}:{count}",
                        "api_url": endpoint,
                    },
                )
            )
        store.set_state(
            self.name,
            {
                "companies": seen,
                "checked": len(batch),
                "eligible_in_sample": len(candidates),
                "incomplete_snapshots": incomplete,
                "insufficient_history": first_snapshots,
            },
        )
        return docs

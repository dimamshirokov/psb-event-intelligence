"""Дополнительные поставщики данных ЕИС. Извещение не создаёт событие победы."""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from ..models import Document, short_hash
from ..textutil import inn_is_valid
from .base import Source
from .integration import SourceUnavailable, request_json

SPROS = "https://sprosradar.ru/api/tenders"
TENDERGURU = "https://www.tenderguru.ru/api2.3/export/contracts"
EIS = "https://zakupki.gov.ru/epz/contract/contractCard/common-info.html"


def _timestamp(value):
    if not value:
        return None
    for parser in (
        datetime.fromisoformat,
        lambda value: datetime.strptime(value, "%d-%m-%Y"),
    ):
        try:
            return parser(value.replace("Z", "+00:00")).isoformat()
        except (ValueError, AttributeError):
            pass
    return None


def _positive_amount(value):
    try:
        number = float(value)
        return number if 0 < number < 1e15 else None
    except (ValueError, TypeError):
        return None


def _official_link(value):
    p = urlsplit(value or "")
    return (
        value
        if p.scheme == "https" and p.hostname == "zakupki.gov.ru" and not p.username
        else None
    )


class ProcurementProvider(Source):
    def __init__(
        self,
        name,
        request=request_json,
        pages=2,
        page_size=20,
        clock=lambda: datetime.now(timezone.utc),
    ):
        self.name = name
        self.request = request
        self.pages = pages
        self.page_size = page_size
        self.clock = clock

    def fetch(self, store):
        now = self.clock()
        state = store.get_state(self.name)
        docs, totals, progress = self.poll(state, now)
        store.set_state(self.name, {**progress, **totals, "documents": len(docs)})
        return docs


class SprosRadar(ProcurementProvider):
    def __init__(self, **kwargs):
        super().__init__("sprosradar", **kwargs)

    def poll(self, state, now):
        filters = state.get("filters") if state.get("cursor") else None
        filters = filters or {
            "scope": "ru",
            "limit": self.page_size,
            "updated_since": (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "published_from": (now - timedelta(days=14)).date().isoformat(),
        }
        cursor = state.get("cursor")
        docs, received, seen = [], 0, set()
        for _ in range(self.pages):
            query = {**filters, **({"cursor": cursor} if cursor else {})}
            try:
                response = self.request(SPROS + "?" + urlencode(query))
            except SourceUnavailable as exc:
                if cursor and exc.code in {"http_400", "http_409", "http_410"}:
                    cursor = None  # снимок у поставщика мог смениться, следующий опрос начнёт окно заново
                    break
                raise
            records = response.get("results") if isinstance(response, dict) else None
            if not isinstance(records, list):
                raise SourceUnavailable("degraded", "invalid_schema")
            received += len(records)
            docs.extend(doc for item in records if (doc := self.observation(item)))
            cursor = response.get("next_cursor")
            if not cursor or cursor in seen:
                cursor = None
                break
            seen.add(cursor)
        return docs, {"received": received}, {"cursor": cursor, "filters": filters}

    def observation(self, item):
        number, law = (
            str(item.get("purchase_number") or ""),
            str(item.get("legal_regime") or ""),
        )
        url = _official_link(item.get("eis_url"))
        day = _timestamp(item.get("source_published_at"))
        if (
            not number.isdigit()
            or law not in {"44", "223", "615"}
            or not url
            or not day
        ):
            return None
        fact = {
            "purchase_number": number,
            "law": law,
            "status": item.get("status"),
            "customer_inn": item.get("customer_inn"),
            "customer": item.get("customer_name"),
            "amount": item.get("max_contract_price"),
            "currency": item.get("currency"),
            "published_at": day,
            "updated_at": _timestamp(item.get("source_updated_at")),
            "source_sha256": item.get("source_sha256"),
            "kind": item.get("kind"),
        }
        evidence = json.dumps(fact, ensure_ascii=False, sort_keys=True)
        return Document(
            self.name,
            "procurement",
            item.get("title") or f"Извещение {number}",
            evidence,
            url,
            day,
            {
                "observation": "procurement_notice",
                "record_id": short_hash(law, number, evidence),
                "origin_url": url,
                **fact,
            },
        )


class TenderGuru(ProcurementProvider):
    def __init__(self, key=None, **kwargs):
        super().__init__("tenderguru", **kwargs)
        self.key = os.getenv("TENDERGURU_API_KEY", "") if key is None else key

    def poll(self, state, now):
        if not self.key:
            raise SourceUnavailable("blocked_credentials")
        filters = state.get("filters") if state.get("page", 1) > 1 else None
        filters = filters or {
            "date_start": (now - timedelta(days=3)).date().isoformat(),
            "date_end": now.date().isoformat(),
            "dtype": "json",
        }
        page, docs, received = state.get("page", 1), [], 0
        last_page = tuple(state.get("page_signature", [])) if page > 1 else ()
        for _ in range(self.pages):
            response = self.request(
                TENDERGURU
                + "?"
                + urlencode({**filters, "page": page, "api_code": self.key})
            )
            if not isinstance(response, list):
                raise SourceUnavailable("degraded", "invalid_schema")
            rows = [
                item for item in response if isinstance(item, dict) and item.get("ID")
            ]
            if not rows:
                page = 1
                break
            received += len(rows)
            if not any(self.supplier_rows(row) for row in rows) and any(
                "платных тарифах" in str(row.get("INN")) for row in rows
            ):
                raise SourceUnavailable("blocked_plan")
            signature = tuple(str(row["ID"]) for row in rows)
            if signature == last_page:
                page = 1
                break
            last_page = signature
            docs.extend(doc for row in rows for doc in self.documents(row))
            page = page + 1 if page < 50 else 1
            if page == 1:
                break
        return (
            docs,
            {"received": received},
            {"page": page, "filters": filters, "page_signature": last_page},
        )

    @staticmethod
    def supplier_rows(row):
        raw = row.get("Suppliers")
        if not isinstance(raw, list):
            raw = [{"INN": row.get("INN"), "Org": row.get("Org")}]
        return [
            s
            for s in raw
            if isinstance(s, dict) and inn_is_valid(str(s.get("INN") or ""))
        ]

    def documents(self, row):
        law = re.sub(r"\D", "", str(row.get("Law") or ""))
        signed = _timestamp(row.get("SignDate"))
        reg = str(row.get("ContractId") or "").strip()
        if law not in {"44", "223"} or not signed or not reg.isdigit():
            return
        url = _official_link(row.get("EisContractLink")) or EIS + "?reestrNumber=" + reg
        amount = (
            _positive_amount(row.get("Price"))
            if (row.get("Currency") or "RUB") == "RUB"
            else None
        )
        title = str(row.get("ContractName") or "")
        customer = str(row.get("CustomerINN") or "")
        for supplier in self.supplier_rows(row):
            inn = str(supplier["INN"])
            if inn == customer or not supplier.get("Org"):
                continue
            fact = {
                "ID": row["ID"],
                "ContractId": reg,
                "TenderId": row.get("TenderId"),
                "Law": law,
                "SignDate": row.get("SignDate"),
                "CustomerINN": customer,
                "INN": inn,
                "Org": supplier["Org"],
                "ContractName": title,
                "Price": row.get("Price"),
            }
            evidence = json.dumps(fact, ensure_ascii=False, sort_keys=True)
            yield Document(
                self.name,
                "procurement",
                f"Заключён контракт № {reg}: {title}",
                evidence,
                url,
                signed,
                {
                    "event_type": "NEW_CONTRACT",
                    "inn": inn,
                    "role": "subject",
                    "company": supplier["Org"],
                    "ref": reg,
                    "amount": amount,
                    "quote": evidence,
                    "origin_url": url,
                    "procurement_stage": "signed",
                    "record_id": short_hash(law, reg, inn, evidence),
                    "evidence": fact,
                },
            )

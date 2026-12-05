"""Authenticated official EFRSB API for corporate bankruptcy rulings."""

import json
import os
from datetime import datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from uuid import UUID

from ..models import MOSCOW, Document
from ..textutil import inn_is_valid
from .base import ssl_context

PRODUCTION = "https://bank-publications-prod.fedresurs.ru"
DECISIONS = {
    "Observation": "Суд ввёл процедуру наблюдения",
    "Receivership": "Суд признал должника банкротом и открыл конкурсное производство",
    "ExternalManagement": "Суд ввёл внешнее управление",
}


class FedresursAPI:
    def __init__(self, base=PRODUCTION):
        self.base = base

    def request(self, path, *, auth=None, body=None):
        headers = {"Accept": "application/json"}
        data = None
        if auth:
            headers["Authorization"] = f"Bearer {auth}"
        if body:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()

        # Не пересылаем учётные данные или токены при редиректе.
        class RejectRedirect(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, response_headers, newurl):
                return None

        request = Request(self.base + path, data=data, headers=headers)
        opener = build_opener(RejectRedirect, HTTPSHandler(context=ssl_context()))
        try:
            with opener.open(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as exc:
            with exc:
                status = exc.code
            raise RuntimeError(f"ЕФРСБ вернула HTTP {status}") from None


class FedresursSource:
    name = "fedresurs"

    def __init__(self, api=None, limit=100, clock=None):
        self.api = api or FedresursAPI()
        self.limit = limit
        self.clock = clock or (
            lambda: datetime.now(MOSCOW).replace(tzinfo=None, microsecond=0)
        )

    def fetch(self, store):
        login, password = os.getenv("FEDRESURS_LOGIN"), os.getenv("FEDRESURS_PASSWORD")
        if not (login and password):
            raise ValueError("Для ЕФРСБ нужны FEDRESURS_LOGIN и FEDRESURS_PASSWORD")
        auth = self.api.request(
            "/v1/auth", body={"login": login, "password": password}
        )["jwt"]
        state = store.get_state(self.name)
        now = self.clock()
        offset = state.get("offset", 0)
        if offset:
            begin, end = map(datetime.fromisoformat, (state["begin"], state["end"]))
        else:
            through = (
                datetime.fromisoformat(state["through"])
                if state.get("through")
                else now
            )
            begin = through - timedelta(days=1)
            end = min(now, begin + timedelta(days=7))
        query = urlencode(
            {
                "DatePublishBegin": begin.isoformat(),
                "DatePublishEnd": end.isoformat(),
                "Type": "ArbitralDecree",
                "Sort": "DatePublish:asc",
                "CourtDecisionType": ",".join(DECISIONS),
                "IsLocked": "false",
                "IncludeBankruptInfo": "true",
                "IncludeContent": "false",
                "Limit": self.limit,
                "Offset": offset,
            }
        )
        result = self.api.request("/v1/messages?" + query, auth=auth)
        page = result["pageData"]
        total = result["total"]
        if (
            not isinstance(page, list)
            or not isinstance(total, int)
            or (not page and offset < total)
        ):
            raise ValueError("Неполная страница ЕФРСБ")
        docs = [doc for item in page if (doc := self.document(item))]
        if offset + len(page) < total:
            next_state = {
                "begin": begin.isoformat(),
                "end": end.isoformat(),
                "offset": offset + len(page),
            }
        else:
            next_state = {"through": end.isoformat()}
        store.set_state(self.name, next_state)
        return docs

    def document(self, row):
        party = row.get("bankruptInfo") or {}
        decision = DECISIONS.get(row.get("courtDecisionType"))
        if (
            row.get("type") != "ArbitralDecree"
            or party.get("type") != "Company"
            or not decision
            or row.get("lockReason")
        ):
            return None
        data = party.get("data") or {}
        inn = data.get("inn") or ""
        name = data.get("shortName") or data.get("fullName") or data.get("name")
        if len(inn) != 10 or not inn_is_valid(inn) or not name:
            return None
        ref = UUID(row["guid"]).hex
        cancelled = bool(row.get("annulmentMessageGuid"))
        published = datetime.fromisoformat(row["datePublish"]).isoformat()
        caption = f"Сообщение ЕФРСБ № {row.get('number') or ref}"
        status = "аннулировано" if cancelled else decision
        proof = f"{caption}: {name} (ИНН {inn}). {status}."
        return Document(
            self.name,
            "registry",
            caption,
            proof,
            f"https://fedresurs.ru/bankruptmessage/{ref}",
            published,
            {
                "event_type": "BANKRUPTCY",
                "company": name,
                "inn": inn,
                "ref": ref,
                "quote": proof,
                "negated": cancelled,
            },
        )

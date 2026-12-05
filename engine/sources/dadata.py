"""DaData дополняет список кандидатов; ЕГРЮЛ и реестр МСП подтверждают их независимо."""

import os

from ..textutil import inn_is_valid, norm_company
from .integration import SourceUnavailable, request_json

API = "https://suggestions.dadata.ru/suggestions/api/4_1/rs"


class DaData:
    def __init__(self, store, key=None, request=request_json):
        self.store = store
        self.key = os.getenv("DADATA_API_KEY", "") if key is None else key
        self.request = request

    def _query(self, method, name, limit):
        if not self.key:
            return []
        cache_key = f"dadata:v1:{method}:{norm_company(name)}:{limit}"
        cached = self.store.cache_get(cache_key, 7 * 86400)
        if cached is not None:
            return cached
        try:
            response = self.request(
                f"{API}/{method}/party",
                payload={"query": name, "count": limit},
                headers={"Authorization": f"Token {self.key}"},
            )
            if not isinstance(response, dict) or not isinstance(
                response.get("suggestions"), list
            ):
                raise SourceUnavailable("degraded", "invalid_schema")
            out = []
            for item in response["suggestions"][:limit]:
                data = item.get("data") or {}
                inn = str(data.get("inn") or "")
                if (
                    not inn_is_valid(inn)
                    or (data.get("state") or {}).get("status") != "ACTIVE"
                ):
                    continue
                names = data.get("name") or {}
                out.append(
                    {
                        "inn": inn,
                        "ogrn": data.get("ogrn"),
                        "kpp": data.get("kpp"),
                        "okved": data.get("okved"),
                        "name": names.get("short_with_opf") or item.get("value"),
                        "full_name": names.get("full_with_opf"),
                        "branch_type": data.get("branch_type"),
                        "type": data.get("type"),
                    }
                )
        except SourceUnavailable as exc:
            self.store.set_state(
                "integration:dadata", {"status": exc.status, "error": exc.code}
            )
            return []
        self.store.cache_put(cache_key, out)
        self.store.set_state("integration:dadata", {"status": "live_verified"})
        return out

    def suggest(self, name, limit=5):
        return self._query("suggest", name, limit)

    def find(self, inn):
        return self._query("findById", inn, 5) if inn_is_valid(inn) else []

"""Перекрёстные проверки гипотез радара по сценариям config/scenarios.yaml (ТЗ 2.0, раздел 5).

Каждая проверка — pass / fail / unknown с основанием и идентификаторами доказательств. Отсутствие
результата — unknown, не опровержение. Две перепечатки одного первоисточника — один источник; один
авторитетный первичный документ достаточен для отдельного факта. Проверки детерминированы при одинаковых
фактах, дате среза (as_of) и версии сценариев."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import yaml

CONFIG = Path(__file__).resolve().parents[1] / "config" / "scenarios.yaml"
_SIGNED = ("NEW_CONTRACT", "TENDER_WIN", "CONSTRUCTION_TENDER_WIN")


@lru_cache(maxsize=2)
def load(path: str = str(CONFIG)) -> tuple[dict, str]:
    raw = Path(path).read_bytes()
    return yaml.safe_load(raw), hashlib.sha256(raw).hexdigest()[:12]


def _payload(item) -> dict:
    value = item["payload"]
    return json.loads(value) if isinstance(value, str) else (value or {})


def _host(url: str | None) -> str | None:
    host = urlsplit(url or "").hostname
    return host.removeprefix("www.") if host else None


def _check(state: str, reason: str, evidence=()) -> dict:
    return {"state": state, "reason": reason, "evidence": list(evidence)}


def cross_checks(company: dict, scenario: str, facts: list, as_of: str) -> dict:
    cfg, version = load()
    spec = cfg["scenarios"].get(scenario)
    if not spec:
        return {}
    valid = [f for f in facts if f["fact_state"] == "validated"]
    ids = [f["id"] for f in valid]
    out: dict = {}

    roles = {(_payload(f).get("role") or "unknown") for f in valid}
    out["role"] = (_check("pass", "Роль участника в событии определена", ids) if valid and roles - {"unknown", None}
                   else _check("unknown", "Роль участника не определена" if valid else "Нет проверенного факта"))

    origins = {(_host(f["origin"]) or f["origin"]) for f in valid}
    authoritative = [f for f in valid if f["source"] in cfg["authoritative_sources"]]
    if authoritative:
        out["source_independence"] = _check("pass", "Первичный документ авторитетного источника", [f["id"] for f in authoritative])
    elif len(origins) >= 2:
        out["source_independence"] = _check("pass", f"Независимых первоисточников: {len(origins)}", ids)
    else:
        out["source_independence"] = _check("unknown", "Один неавторитетный источник; перепечатки не считаются", ids)

    dates = sorted(d for d in ((f["fact_date"] or f["published_at"] or "")[:10] for f in valid) if d)
    if not dates:
        out["timing"] = _check("unknown", "Нет даты факта или публикации")
    else:
        age = (date.fromisoformat(as_of) - date.fromisoformat(dates[-1])).days
        out["timing"] = (_check("fail", f"Последний факт старше {spec['max_age_days']} дн. ({age} дн.)", ids)
                         if age > spec["max_age_days"] else _check("pass", f"Последний факт {age} дн. назад", ids))

    amounts = [a for a in (_payload(f).get("amount") for f in valid) if a]
    out["materiality"] = (_check("pass", f"Сумма в доказательстве: {max(amounts):,.0f} ₽".replace(",", " "), ids)
                          if amounts else _check("unknown", "Сумма не указана — существенность не оценена"))

    okved = (company or {}).get("okved") or ""
    prefixes = spec.get("okved_prefixes") or []
    if not prefixes:
        out["okved_context"] = _check("pass", "Сценарий не ограничен отраслью")
    elif not okved:
        out["okved_context"] = _check("unknown", "ОКВЭД компании неизвестен")
    else:
        hit = any(okved.startswith(p) for p in prefixes)
        out["okved_context"] = _check("pass" if hit else "unknown",
                                      f"ОКВЭД {okved} {'соответствует' if hit else 'не типичен для'} сценарию")

    missing = []
    if "contract_signed" in spec["required"]:
        signed = [f for f in valid if f["event_type"] in _SIGNED and f["stage"] == "observed"]
        out["contract_signed"] = (_check("pass", "Подписанный контракт или победа подтверждены", [f["id"] for f in signed])
                                  if signed else _check("unknown", "Нет подтверждения подписания; извещение — не контракт"))
        out["payment_terms"] = _check("unknown", "Условия аванса и оплаты в доказательствах не найдены")
    for name in spec["required"]:
        if name in out and out[name]["state"] != "pass":
            missing.append(name)
    stages = sorted({f["stage"] for f in valid if f["stage"]})
    return {"checks": out, "missing_predicates": missing, "observed_stages": stages,
            "scenario": scenario, "scenario_version": f"{cfg['version']}:{version}",
            "product_conditions": spec["product_conditions"]}

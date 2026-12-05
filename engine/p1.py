"""P1 (ТЗ 2.0, раздел 6): календарь проекта и Domino — от фикстур к реальным контрактам. Под флагом
`event_intelligence.p1_preview`; в рабочей системе без согласования не включается.

Domino — один переход: крупный заказчик → доказанный поставщик по одному контракту. Заказчик берётся из
реестрового номера контракта ЕИС (19 цифр: уровень бюджета, ИНН заказчика из 10 цифр, год, порядковый
номер) или из карточки TenderGuru (CustomerINN); ИНН проверяется контрольной суммой. Ребро не создаёт
оффер: МСП поставщика и продуктовое основание проверяются отдельно, без распространения на отрасль и на
исторических контрагентов.

Календарь — этапы сценария с датой только при документальном основании (`date_basis`); неизвестная дата —
условие «после подтверждения …», внутренний next_check_at не является прогнозом."""
from __future__ import annotations

import json
import re

from .crosscheck import load as load_scenarios
from .textutil import inn_is_valid

SCHEMA = """CREATE TABLE IF NOT EXISTS project_edges (
    contract_id TEXT NOT NULL, customer_inn TEXT, supplier_inn TEXT NOT NULL, direction TEXT NOT NULL,
    supplier_role TEXT, event_id TEXT, evidence_url TEXT, contract_date TEXT, amount REAL, basis TEXT NOT NULL,
    status TEXT NOT NULL, reasons TEXT NOT NULL, recorded_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (contract_id, supplier_inn)
)"""
_EIS_NUMBER = re.compile(r"\d{19}")
CONTRACT_EVENTS = ("NEW_CONTRACT", "TENDER_WIN", "CONSTRUCTION_TENDER_WIN")


def customer_from_contract_number(number: str | None) -> str | None:
    """ИНН заказчика из реестрового номера контракта ЕИС; None, если номер другого формата или ИНН неверен."""
    if not number or not _EIS_NUMBER.fullmatch(number):
        return None
    inn = number[1:11]
    return inn if inn_is_valid(inn) else None


def _contracts(store) -> list[dict]:
    return store.rows(
        f"""SELECT e.id, e.inn, e.role, e.ref, e.amount, e.event_date, e.event_type, e.url, e.is_valid, r.source, r.meta
            FROM company_events e JOIN raw_news r ON r.id=e.raw_id
            WHERE e.event_type IN ({",".join("?" * len(CONTRACT_EVENTS))}) AND e.inn IS NOT NULL
              AND r.source IN ('zakupki','tenderguru') AND e.parent_id IS NULL ORDER BY e.event_date, e.id""",
        CONTRACT_EVENTS)


def domino_edges(store) -> list[dict]:
    """Рёбра заказчик → поставщик с причинами включения или исключения."""
    edges = []
    for row in _contracts(store):
        meta = json.loads(row["meta"]) if row["meta"] else {}
        customer = str((meta.get("evidence") or {}).get("CustomerINN") or "") or customer_from_contract_number(row["ref"])
        basis = ("CustomerINN карточки TenderGuru" if (meta.get("evidence") or {}).get("CustomerINN")
                 else "ИНН заказчика из реестрового номера контракта ЕИС")
        supplier = store.company(row["inn"]) or {}
        buyer = store.company(customer) or {} if customer else {}
        reasons, status = [], "included"
        if not row["is_valid"]:
            status = "excluded"
            reasons.append("контракт не прошёл валидацию")
        if not customer or not inn_is_valid(customer):
            status = "excluded"
            reasons.append("ИНН заказчика не установлен")
        elif customer == row["inn"]:
            status = "excluded"
            reasons.append("заказчик и поставщик совпадают")
        if supplier.get("is_msp") != 1:
            status = "excluded"
            reasons.append("поставщик не подтверждён как МСП" if supplier.get("is_msp") is None else "поставщик не МСП")
        if buyer.get("is_msp") == 1:
            reasons.append("заказчик — МСП: не крупный заказчик")
            status = "excluded"
        elif not buyer:
            reasons.append("статус заказчика в справочнике неизвестен")
        if status == "included":
            reasons.append("подтверждённый контракт, поставщик МСП, роль из структурной карточки")
        edges.append({"contract_id": row["ref"] or row["id"], "customer_inn": customer, "supplier_inn": row["inn"],
                      "direction": "customer_to_supplier", "supplier_role": row["role"] or "supplier",
                      "event_id": row["id"], "evidence_url": row["url"], "contract_date": row["event_date"],
                      "amount": row["amount"], "basis": basis, "status": status, "reasons": reasons})
    return edges


def persist_edges(store, edges: list[dict]) -> int:
    store._x(SCHEMA)
    for e in edges:
        store._x("""INSERT INTO project_edges(contract_id,customer_inn,supplier_inn,direction,supplier_role,event_id,
                    evidence_url,contract_date,amount,basis,status,reasons) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(contract_id,supplier_inn) DO UPDATE SET status=excluded.status,reasons=excluded.reasons,
                    customer_inn=excluded.customer_inn""",
                 (e["contract_id"], e["customer_inn"], e["supplier_inn"], e["direction"], e["supplier_role"], e["event_id"],
                  e["evidence_url"], e["contract_date"], e["amount"], e["basis"], e["status"],
                  json.dumps(e["reasons"], ensure_ascii=False)))
    return len(edges)


def domino_increment(store, edges: list[dict]) -> dict:
    """Новые пары ИНН + продукт относительно действующих триггеров. Ребро — основание проверить продукт,
    а не оффер: продукт для поставщика по подписанному контракту — гарантия исполнения или оборотное финансирование."""
    included = [e for e in edges if e["status"] == "included"]
    active = {(r["inn"], r["trigger"]) for r in store.rows("SELECT inn, trigger FROM triggers WHERE status='active' AND kind='product'")}
    with_product = {r["inn"] for r in store.rows("SELECT DISTINCT inn FROM triggers WHERE status='active' AND kind='product'")}
    suppliers = {e["supplier_inn"] for e in included}
    return {"edges_total": len(edges), "edges_included": len(included),
            "customers": len({e["customer_inn"] for e in included}), "suppliers": len(suppliers),
            "suppliers_already_with_product": len(suppliers & with_product),
            "incremental_supplier_candidates": len(suppliers - with_product),
            "baseline_active_pairs": len(active),
            "note": "кандидаты для проверки продуктового основания, не офферы"}


def project_calendar(store, limit: int = 100) -> list[dict]:
    """Этапы проектов-контрактов: дата только с документальным основанием, остальное — условие проверки."""
    stages = load_scenarios()[0]["scenarios"]["contract"]["stages"]
    out = []
    for row in _contracts(store)[-limit:]:
        if not row["is_valid"]:
            continue
        terminated = store.rows("SELECT 1 FROM company_events WHERE inn=? AND ref=? AND event_type='CONTRACT_TERMINATION' "
                                "AND is_valid=1 LIMIT 1", (row["inn"], row["ref"]))
        offer = store.rows("SELECT trigger FROM triggers WHERE event_id=? AND status='active' AND kind='product'", (row["id"],))
        timeline = []
        for stage in stages:
            if stage == "подписан":
                timeline.append({"stage": stage, "date": row["event_date"], "date_basis": f"дата контракта ({row['source']})",
                                 "condition": None})
            else:
                timeline.append({"stage": stage, "date": None, "date_basis": None,
                                 "condition": f"после подтверждения этапа «{stage}» документом"})
        out.append({"project_id": row["ref"] or row["id"], "inn": row["inn"], "scenario": "contract",
                    "status": "closed" if terminated else ("current_offer" if offer else "future_hypothesis"),
                    "products": [o["trigger"] for o in offer], "evidence": row["url"], "timeline": timeline,
                    "scenario_version": load_scenarios()[1]})
    return out

"""P1 (ТЗ 2.0, раздел 6): Domino из реестрового номера контракта и календарь с основанием дат."""
import json
import tempfile
import unittest
from pathlib import Path

from engine import p1
from engine.models import Document
from engine.store import Store

SUPPLIER, CUSTOMER = "7610132917", "1631003397"
NUMBER = "3" + CUSTOMER + "26000005"


class P1Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "p1.db")
        self.addCleanup(self.store.close)
        self.store.upsert_companies([{"inn": SUPPLIER, "name": "ООО «Рыбинскпласт»", "is_msp": 1}])

    def contract(self, id_, ref, inn=SUPPLIER, kind="TENDER_WIN", valid=1):
        doc = Document("zakupki", "procurement", f"Контракт {ref}", url=f"https://zakupki.gov.ru/{id_}",
                       published_at="2026-12-04", meta={"event_type": kind, "inn": inn, "ref": ref})
        self.store.add_raw(doc)
        self.store.insert("company_events", {"id": id_, "raw_id": doc.id, "event_type": kind, "inn": inn, "ref": ref,
                                             "event_date": "2026-12-04", "status": "validated", "is_valid": valid,
                                             "role": "subject", "url": doc.url, "amount": 2_000_000, "quote": "контракт",
                                             "source": "zakupki", "company_name": "Рыбинскпласт"})

    def test_customer_inn_from_registry_number_is_checksum_verified(self):
        self.assertEqual(p1.customer_from_contract_number(NUMBER), CUSTOMER)
        self.assertIsNone(p1.customer_from_contract_number("3" + "1631003398" + "26000005"))  # неверная контрольная сумма
        self.assertIsNone(p1.customer_from_contract_number("A1"))

    def test_edges_record_inclusion_and_exclusion_reasons(self):
        self.contract("ok", NUMBER)
        self.contract("bad", "договор A1")
        self.contract("self", "3" + SUPPLIER + "26000001")
        edges = {e["event_id"]: e for e in p1.domino_edges(self.store)}
        self.assertEqual(edges["ok"]["status"], "included")
        self.assertEqual(edges["ok"]["customer_inn"], CUSTOMER)
        self.assertIn("ИНН заказчика не установлен", edges["bad"]["reasons"])
        self.assertIn("заказчик и поставщик совпадают", edges["self"]["reasons"])
        self.assertEqual(p1.persist_edges(self.store, list(edges.values())), 3)
        self.assertEqual(p1.persist_edges(self.store, list(edges.values())), 3)
        self.assertEqual(self.store.rows("SELECT COUNT(*) n FROM project_edges")[0]["n"], 3)  # без дублей
        increment = p1.domino_increment(self.store, list(edges.values()))
        self.assertEqual(increment["incremental_supplier_candidates"], 1)  # кандидат проверки, не оффер
        self.assertEqual(self.store.rows("SELECT COUNT(*) n FROM triggers")[0]["n"], 0)

    def test_calendar_dates_only_with_documentary_basis_and_termination_closes(self):
        self.contract("ok", NUMBER)
        cal = p1.project_calendar(self.store)
        timeline = cal[0]["timeline"]
        self.assertEqual(timeline[0], {"stage": "подписан", "date": "2026-12-04", "date_basis": "дата контракта (zakupki)",
                                       "condition": None})
        self.assertTrue(all(step["date"] is None and step["condition"] for step in timeline[1:]))
        self.assertEqual(cal[0]["status"], "future_hypothesis")
        self.contract("end", NUMBER, kind="CONTRACT_TERMINATION")
        self.assertEqual(p1.project_calendar(self.store)[0]["status"], "closed")


if __name__ == "__main__":
    unittest.main()

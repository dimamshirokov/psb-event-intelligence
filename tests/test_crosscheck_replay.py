"""Перекрёстные проверки сценариев и детерминированный повтор (ТЗ 2.0, разделы 5 и 7): одинаковые факты,
дата среза, конфигурация и версия алгоритма дают одинаковые статусы, оценки и решения."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from engine import crosscheck
from engine.event_intelligence import _refresh, dashboard, process
from engine.models import Document
from engine.scoring import decisions
from engine.stages import Context
from engine.store import Store

INN = "7610132917"


def fact(id_, event_type, source="corpmsp", day="2026-12-01", stage="observed", amount=None, origin=None, role="subject"):
    return {"id": id_, "event_type": event_type, "source": source, "origin": origin or f"https://{source}.ru/{id_}",
            "fact_date": day, "published_at": day, "stage": stage, "fact_state": "validated",
            "payload": json.dumps({"amount": amount, "role": role})}


class CrossCheckTest(unittest.TestCase):
    company = {"inn": INN, "okved": "22.22", "is_msp": 1}

    def test_authoritative_primary_document_is_enough_for_a_fact(self):
        out = crosscheck.cross_checks(self.company, "production", [fact("a", "BRANCH_OPENING")], "2026-12-05")
        self.assertEqual(out["checks"]["source_independence"]["state"], "pass")
        self.assertEqual(out["checks"]["okved_context"]["state"], "pass")
        self.assertEqual(out["checks"]["timing"]["state"], "pass")
        self.assertEqual(out["checks"]["materiality"]["state"], "unknown")  # нет суммы — не ноль и не провал

    def test_two_reprints_are_not_independent_confirmation(self):
        facts = [fact("a", "BRANCH_OPENING", source="ria", origin="https://ria.ru/x"),
                 fact("b", "BRANCH_OPENING", source="tass", origin="https://ria.ru/x")]
        out = crosscheck.cross_checks(self.company, "production", facts, "2026-12-05")
        self.assertEqual(out["checks"]["source_independence"]["state"], "unknown")

    def test_stale_fact_and_unsigned_contract(self):
        old = crosscheck.cross_checks(self.company, "production", [fact("a", "BRANCH_OPENING", day="2025-01-01")], "2026-12-05")
        self.assertEqual(old["checks"]["timing"]["state"], "fail")
        notice = crosscheck.cross_checks(self.company, "contract", [fact("n", "NEW_CONTRACT", stage="planned")], "2026-12-05")
        self.assertEqual(notice["checks"]["contract_signed"]["state"], "unknown")
        self.assertIn("contract_signed", notice["missing_predicates"])
        self.assertEqual(notice["checks"]["payment_terms"]["state"], "unknown")

    def test_same_input_same_result(self):
        facts = [fact("a", "NEW_CONTRACT", amount=5_000_000)]
        first = crosscheck.cross_checks(self.company, "contract", facts, "2026-12-05")
        self.assertEqual(first, crosscheck.cross_checks(self.company, "contract", facts, "2026-12-05"))
        self.assertTrue(first["scenario_version"].startswith("sc-1:"))


class ReplayTest(unittest.TestCase):
    def build(self, root):
        store = Store(Path(root) / "r.db")
        store.upsert_companies([{"inn": INN, "name": "ООО «Рыбинскпласт»", "is_msp": 1, "okved": "22.22",
                                 "region": "Ярославская область", "msp_category": "малое"}])
        for i, (kind, quote) in enumerate([("BRANCH_OPENING", "ООО «Рыбинскпласт» открыло новый цех"),
                                           ("NEW_CONTRACT", "ООО «Рыбинскпласт» подписало договор № A1")]):
            doc = Document("corpmsp", "company_press", quote, url=f"https://corpmsp.ru/{i}", published_at="2026-12-01")
            store.add_raw(doc)
            store.insert("company_events", {"id": f"e{i}", "raw_id": doc.id, "event_type": kind, "inn": INN,
                                            "company_name": "Рыбинскпласт", "event_date": "2026-12-01", "quote": quote,
                                            "status": "validated", "assertion": "fact", "is_valid": 1, "confidence": 0.9,
                                            "source": "corpmsp", "url": doc.url, "ref": "A1" if i else None,
                                            "reason_code": "valid", "amount": 3_000_000 if i else None})
            store.insert("triggers", {"event_id": f"e{i}", "inn": INN, "trigger": "Кредит" if not i else "Гарантия",
                                      "kind": "product", "rule_id": "P-BRANCH-CREDIT" if not i else "P-TENDER-GUARANTEE",
                                      "event_date": "2026-12-01", "explanation": "основание", "status": "active",
                                      "score": 50})
        return store

    def snapshot(self, store):
        process(Context(store))
        for h in store.rows("SELECT id FROM hypotheses"):
            _refresh(store, h["id"], "2026-12-05")
        rows = store.rows("SELECT scenario,state,opportunity,next_action,checks FROM hypotheses ORDER BY scenario")
        return rows, decisions(store, today=date(2026, 12, 5))

    def test_replay_on_same_facts_is_identical(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            first, second = self.build(a), self.build(b)
            try:
                self.assertEqual(self.snapshot(first), self.snapshot(second))
                hypotheses, scored = self.snapshot(first)
                self.assertTrue(hypotheses)
                self.assertEqual(len({d["config_version"] for d in scored}), 1)
            finally:
                first.close()
                second.close()


if __name__ == "__main__":
    unittest.main()

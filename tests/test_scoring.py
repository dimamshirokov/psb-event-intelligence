"""Сценарии ТЗ (раздел 40, 23–42 и 67): отраслевой и риск-скоринг, существенность, решения."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from engine.scoring import decisions, industry_of, load, materiality, score_trigger
from engine.store import Store

TODAY = date(2026, 12, 5)
CFG, VERSION = load()


def trig(kind="product", rule="P-BRANCH-CREDIT", trigger="Кредит на развитие бизнеса", amount=None,
         confidence=0.85, event_date="2026-12-04", role="subject", event_id="e1"):
    return {"kind": kind, "rule_id": rule, "trigger": trigger, "amount": amount, "confidence": confidence,
            "event_date": event_date, "role": role, "event_id": event_id}


class ScoreTest(unittest.TestCase):
    def test_industry_hierarchy(self):
        self.assertEqual(industry_of("47.11", CFG), "retail")
        self.assertEqual(industry_of("47.91.1", CFG), "ecommerce")  # подгруппа важнее группы
        self.assertEqual(industry_of(None, CFG), "other")

    def test_same_event_different_industry_weight(self):  # сценарий 29
        acq = trig(rule="P-BRANCH-ACQ", trigger="Эквайринг")
        retail = score_trigger(acq, {"okved": "47.11", "msp_category": "малое"}, CFG, TODAY)
        it = score_trigger(acq, {"okved": "62.01", "msp_category": "малое"}, CFG, TODAY)
        self.assertGreater(retail["score"], it["score"])
        self.assertEqual((retail["components"]["industry_multiplier"], it["components"]["industry_multiplier"]),
                         (1.15, 0.6))

    def test_same_amount_micro_vs_medium(self):  # сценарий 30
        micro, _ = materiality(10_000_000, "микро", "product", CFG)
        medium, _ = materiality(10_000_000, "среднее", "product", CFG)
        self.assertGreater(micro, medium)
        unknown, note = materiality(None, "микро", "product", CFG)
        self.assertEqual(unknown, CFG["materiality"]["unknown"])  # не ноль
        self.assertIn("не определена", note)

    def test_scores_in_range_and_risk_not_decayed(self):
        old_risk = score_trigger(trig("risk", "R-TAX", "Риск", amount=5_000_000, event_date="2025-01-01"),
                                 {"msp_category": "малое"}, CFG, TODAY)
        new_risk = score_trigger(trig("risk", "R-TAX", "Риск", amount=5_000_000), {"msp_category": "малое"}, CFG, TODAY)
        self.assertEqual(old_risk["score"], new_risk["score"])  # давность не снижает действующий риск
        for s in (old_risk, new_risk):
            self.assertTrue(0 <= s["score"] <= 100)

    def test_plaintiff_is_not_debtor(self):  # сценарий 33
        plaintiff = score_trigger(trig("risk", "R-COURT", "Риск: суд", role="subject"), {}, CFG, TODAY)
        defendant = score_trigger(trig("risk", "R-COURT", "Риск: суд", role="object"), {}, CFG, TODAY)
        self.assertLess(plaintiff["score"], defendant["score"] * 0.5)


class DecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "s.db")
        self.store.upsert_companies([{"inn": "6920819673", "name": "ООО «ЭкоПак»", "norm_name": "экопак",
                                      "okved": "22.22", "msp_category": "малое", "is_msp": 1}])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add(self, eid, event_type, kind, rule, trigger, amount=None, conf=0.9, role="subject"):
        self.store.insert("company_events", {"id": eid, "inn": "6920819673", "event_type": event_type,
                                             "status": "validated", "is_valid": 1, "confidence": conf,
                                             "amount": amount, "event_date": "2026-12-04", "role": role,
                                             "quote": "цитата", "source": "test"})
        self.store.insert("triggers", {"id": "t" + eid, "event_id": eid, "inn": "6920819673", "event_type": event_type,
                                       "trigger": trigger, "kind": kind, "rule_id": rule, "event_date": "2026-12-04",
                                       "explanation": "пояснение правила", "status": "active", "score": 10})

    def test_risk_keeps_product_and_changes_action(self):  # сценарии 34, 35
        self.add("p", "CONSTRUCTION_TENDER_WIN", "product", "P-TENDER-GUARANTEE", "Банковская гарантия", 50_000_000)
        self.add("r", "TAX_PROBLEM", "risk", "R-TAX", "Риск: ФНС", 30_000_000, conf=0.98)
        d = decisions(self.store, today=TODAY)[0]
        self.assertEqual(len(d["products"]), 1)  # риск не удаляет продукт
        self.assertGreaterEqual(d["risk_score"], 70)
        self.assertEqual(d["products"][0]["action"], "request_additional_information")
        self.assertIn("Проверить финансовое состояние", d["next_best_action"])
        self.assertEqual(d["config_version"], VERSION)

    def test_critical_risk_goes_to_manual_review(self):  # сценарий 36
        self.add("p", "BRANCH_OPENING", "product", "P-BRANCH-CREDIT", "Кредит на развитие бизнеса")
        self.add("r", "BANKRUPTCY", "risk", "R-BANKRUPTCY", "Риск: банкротство")
        d = decisions(self.store, today=TODAY)[0]
        self.assertEqual(d["products"][0]["action"], "manual_risk_review")
        self.assertTrue(d["next_best_action"].startswith("Передать на приоритетную проверку"))

    def test_low_score_does_not_remove_confirmed_product(self):  # сценарий 67
        self.add("p", "NEW_SALES_CHANNEL", "product", "P-CHANNEL-ACCOUNT", "Расчётное обслуживание", conf=0.62)
        d = decisions(self.store, today=TODAY)[0]
        self.assertEqual(len(d["products"]), 1)
        self.assertLess(d["products"][0]["score"], 40)
        self.assertEqual(d["products"][0]["action"], "defer_recommendation")

    def test_independent_events_aggregate_per_product(self):  # сценарии 38, 40
        self.add("a", "BRANCH_OPENING", "product", "P-BRANCH-CREDIT", "Кредит на развитие бизнеса")
        self.add("b", "CONSTRUCTION_TENDER_WIN", "product", "P-TENDER-CREDIT", "Кредит на развитие бизнеса", 20_000_000)
        d = decisions(self.store, today=TODAY)[0]
        self.assertEqual(len(d["products"]), 1)
        self.assertEqual(len(d["products"][0]["evidence"]), 2)
        self.assertEqual(sorted(d["products"][0]["rule_ids"]), ["P-BRANCH-CREDIT", "P-TENDER-CREDIT"])

    def test_reproducible(self):  # сценарий 42
        self.add("p", "BRANCH_OPENING", "product", "P-BRANCH-CREDIT", "Кредит на развитие бизнеса")
        self.assertEqual(decisions(self.store, today=TODAY), decisions(self.store, today=TODAY))

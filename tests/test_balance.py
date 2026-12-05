import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from engine.activity import activity_report
from engine.api import list_records
from engine.models import Document
from engine.scheduler import Scheduler
from engine.stages import Context
from engine.store import Store


class OneBatch:
    def __init__(self, name, docs):
        self.name = name
        self.docs = docs

    def fetch(self, store):
        return self.docs


class BalanceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "activity.db")
        self.addCleanup(self.store.close)
        self.store.upsert_companies(
            [
                {
                    "inn": "7610132917",
                    "name": "ООО «Рыбинскпласт»",
                    "norm_name": "рыбинскпласт",
                    "okved": "13.92",
                },
                {
                    "inn": "4632233455",
                    "name": "ООО «Милко»",
                    "norm_name": "милко",
                    "okved": "10.51",
                },
            ]
        )
        self.ctx = Context(self.store)
        self.scheduler = Scheduler(self.ctx)

    def test_participants_and_events_use_evidence_local_to_each_event(self):
        self.store.add_raw(
            Document(
                "rbc",
                "news",
                "Обновление производства",
                "ООО «Рыбинскпласт» закупило новое оборудование на 15 млн рублей. "
                "ООО «Милко» приобрело новые станки. ООО «Милко» открыло новый цех. "
                "ООО «Милко» и ООО «Рыбинскпласт» подписали контракт № 12 на поставку упаковки.",
            )
        )
        self.scheduler.run_cycle(collect=False)
        fields = self.store.rows(
            "SELECT inn,event_type FROM company_events WHERE is_valid=1"
        )
        pairs = {(r["inn"], r["event_type"]) for r in fields}
        self.assertIn(("7610132917", "EQUIPMENT_PURCHASE"), pairs)
        self.assertIn(("4632233455", "EQUIPMENT_PURCHASE"), pairs)
        self.assertIn(("4632233455", "BRANCH_OPENING"), pairs)
        self.assertIn(("4632233455", "NEW_CONTRACT"), pairs)
        self.assertIn(("7610132917", "NEW_CONTRACT"), pairs)

    def test_funded_equipment_and_company_risk(self):
        evidence = "Компания «Рыбинскпласт» привлекла льготный лизинг для внедрения нового оборудования."
        article = Document(
            "corpmsp", "company_press", "Компания обновляет линии", evidence
        )
        debt = Document(
            "fns_debt",
            "registry",
            "ФНС опубликовала запись о задолженности",
            meta={"inn": "7610132917", "event_type": "TAX_PROBLEM"},
        )
        self.ctx.sources = [
            OneBatch("corpmsp", [article]),
            OneBatch("fns_debt", [debt]),
        ]
        self.scheduler.run_cycle()
        active = self.store.rows(
            "SELECT kind,rule_id FROM triggers WHERE status='active' ORDER BY kind"
        )
        self.assertEqual(
            active,
            [
                {"kind": "product", "rule_id": "P-EQUIPMENT-ACCOUNT"},
                {"kind": "risk", "rule_id": "R-TAX"},
            ],
        )
        self.assertEqual(
            list_records(self.store, self.ctx.catalog, 1, "product")[0]["inn"],
            "7610132917",
        )

    def test_cycle_and_scopes_exclude_old_ingest_and_group_fns(self):
        old = Document("rbc", "news", "Старый полученный документ")
        self.store.add_raw(old)
        self.store.update("raw_news", old.id, fetched_at="2020-01-01 01:00:00")
        debt = Document(
            "fns_debt",
            "registry",
            "ФНС опубликовала сведения о недоимке",
            meta={"inn": "7610132917", "event_type": "TAX_PROBLEM"},
        )
        self.ctx.sources = [OneBatch("fns_debt", [debt])]
        self.scheduler.run_cycle()
        for period in ("cycle", "24h"):
            report = activity_report(self.store, self.ctx.catalog, period)
            self.assertEqual(report["summary"]["documents"], 1)
            self.assertEqual(report["summary"]["risk_triggers"], 1)
            self.assertEqual(report["sources"][0]["source_group"], "fns_debt")
        self.assertEqual(
            activity_report(self.store, self.ctx.catalog, group="media")["summary"][
                "documents"
            ],
            1,
        )
        self.scheduler.run_cycle()
        self.assertEqual(
            activity_report(self.store, self.ctx.catalog, "cycle")["summary"][
                "documents"
            ],
            0,
        )

    def test_rules_fill_model_omission_in_same_article(self):
        self.ctx.llm = Mock(provider="local", model="test")
        self.ctx.llm.extract.return_value = [
            {
                "event_type": "BRANCH_OPENING",
                "quote": "ООО «Милко» открыло новый цех",
                "company_name": "Милко",
                "event_date": None,
                "amount": None,
                "company_type": "ООО",
                "role": "subject",
                "location": None,
                "confidence": 0.9,
                "negated": False,
                "hedged": False,
                "inn": None,
            }
        ]
        self.store.add_raw(
            Document(
                "rbc",
                "news",
                "ООО «Милко» открыло новый цех",
                "ООО «Милко» приобрело новые станки.",
            )
        )
        self.scheduler.run_cycle(collect=False)
        rows = self.store.rows(
            "SELECT event_type,parser FROM company_events WHERE is_valid=1 ORDER BY event_type"
        )
        self.assertEqual(
            rows,
            [
                {"event_type": "BRANCH_OPENING", "parser": "local"},
                {"event_type": "EQUIPMENT_PURCHASE", "parser": "rules"},
            ],
        )

import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from engine.scheduler import Scheduler
from engine.sources.fedresurs import FedresursSource
from engine.sources.legislation import LegislationSource
from engine.stages import Context
from engine.store import Store


class OfficialSourcesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "sources.db")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_sozd_pages_resume_and_preserve_distinct_stages(self):
        title = "О внесении изменений в Воздушный кодекс"
        html = f"""
          <div data-clickopen="/bill/123-9">
            <div class="o_txt">{title}</div>
            <span class="date_time">05.12.2026 10:20</span>
            <span class="title_last_stage">2.2 Решение Совета Думы</span>
          </div>
        """
        history = """
          <div class="oz_event" id="change1" data-eventnum="1.1" data-eventdate="2026-12-03T08:13:00">
            <span class="name"><ul><li>Зарегистрирован</li></ul></span>
          </div>
          <div class="oz_event" id="change2" data-eventnum="2.2" data-eventdate="2026-12-05T10:20:30">
            <span class="name">Включили в программу</span>
          </div>
        """
        page_link = '<a class="merge_pagination" href="/oz/b?page=2">2</a>'
        fetch = Mock(
            side_effect=[(html + page_link).encode(), history.encode(), html.encode()]
        )
        source = LegislationSource(
            http=fetch, pages_per_poll=1, history=True, clock=lambda: date(2026, 12, 5)
        )
        scheduler = Scheduler(Context(self.store, sources=[source]))
        self.assertEqual(scheduler.run_cycle()["collector"], 3)
        self.assertEqual(self.store.get_state("sozd")["page"], 2)
        self.assertEqual(scheduler.run_cycle()["collector"], 0)
        self.assertEqual(self.store.get_state("sozd"), {"through": "2026-12-05"})
        self.assertEqual(
            self.store.rows(
                "SELECT DISTINCT json_extract(meta,'$.sectors') items FROM raw_news"
            ),
            [{"items": '["Авиация"]'}],
        )
        scope = self.store.rows(
            "SELECT DISTINCT json_extract(meta,'$.okved_scope') items FROM raw_news"
        )
        self.assertEqual(
            [json.loads(r["items"]) for r in scope], [["30.30", "33.16", "51"]]
        )
        self.assertFalse(self.store.rows("SELECT * FROM triggers"))

    def test_fns_company_name_does_not_turn_structured_record_into_forecast(self):
        from engine.models import Document

        self.store.upsert_companies([{"inn": "6920819673", "name": "ООО Прогноз",
                                      "norm_name": "прогноз"}])
        doc = Document("fns_debt", "registry", "ФНС опубликовала задолженность ООО Прогноз",
                       meta={"inn": "6920819673", "company": "ООО Прогноз", "event_type": "TAX_PROBLEM"})
        self.store.add_raw(doc)
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.assertEqual(self.store.rows("SELECT assertion,is_valid FROM company_events"),
                         [{"assertion": "fact", "is_valid": 1}])

    def test_fedresurs_keeps_corporate_ruling_and_records_annulment(self):
        item = {
            "guid": "6e679c91-6a05-4736-86ee-557e2864af01",
            "type": "ArbitralDecree",
            "number": "23",
            "courtDecisionType": "Observation",
            "datePublish": "2026-12-04T15:00:00",
            "bankruptInfo": {
                "type": "Company",
                "data": {"shortName": "ООО «ЭкоПак»", "inn": "6920819673"},
            },
        }
        person = {
            **item,
            "bankruptInfo": {"type": "Person", "data": {"inn": "6920819673"}},
        }
        annulled = {
            **item,
            "annulmentMessageGuid": "7a6979be-6622-44c8-be54-fe3b5308e90c",
        }
        self.store.upsert_companies(
            [{"inn": "6920819673", "name": "ООО «ЭкоПак»", "norm_name": "экопак"}]
        )
        api = Mock()
        api.request.side_effect = [
            {"jwt": "test-only"},
            {"pageData": [item, person], "total": 2},
            {"jwt": "test-only"},
            {"pageData": [annulled], "total": 1},
        ]
        source = FedresursSource(api=api, clock=lambda: datetime(2026, 12, 5, 12, 0))
        runner = Scheduler(Context(self.store, sources=[source]))
        with patch.dict(
            os.environ, {"FEDRESURS_LOGIN": "test", "FEDRESURS_PASSWORD": "test"}
        ):
            self.assertEqual(runner.run_cycle()["collector"], 1)
            self.assertEqual(
                self.store.rows("SELECT kind,status FROM triggers"),
                [{"kind": "risk", "status": "active"}],
            )
            self.assertEqual(runner.run_cycle()["collector"], 1)
        self.assertEqual(
            self.store.rows("SELECT kind,status FROM triggers"),
            [{"kind": "risk", "status": "retracted"}],
        )

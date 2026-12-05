import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

from engine.event_intelligence import dashboard, process, trend_snapshot, verification_query
from engine.models import Document, MOSCOW
from engine.sources.niche import NicheSource
from engine.sources.tavily import Tavily, TavilySource
from engine.stages import Context
from engine.stages.collector import run as collect
from engine.stages.parser import run as parse
from engine.store import Store


INN = "7610132917"


class IntelligenceV2Test(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "test.db")
        self.addCleanup(self.store.close)
        self.day = datetime.now(MOSCOW).date().isoformat()
        self.store.upsert_companies([{"inn": INN, "name": "ООО «Рыбинскпласт»", "is_msp": 1,
                                      "okved": "22.22", "region": "Ярославская область"}])
        self.ctx = Context(self.store)

    def fact(self, id_, kind, quote, *, ref=None, assertion="fact", inn=INN, valid=True):
        doc = Document("corpmsp", "company_press", quote, url="https://corpmsp.ru/" + id_, published_at=self.day)
        self.store.add_raw(doc)
        self.store.insert("company_events", {"id": id_, "raw_id": doc.id, "event_type": kind, "inn": inn,
                                             "company_name": "Рыбинскпласт", "event_date": self.day, "quote": quote,
                                             "status": "validated" if valid else "not_found", "assertion": assertion,
                                             "is_valid": valid, "source": doc.source, "url": doc.url,
                                             "ref": ref, "reason_code": "valid" if valid else "company_unknown"})

    def test_scenarios_preserve_plan_and_require_support(self):
        self.fact("plant", "BRANCH_OPENING", "Завод «Рыбинскпласт» планирует открыть цех", assertion="plan")
        self.fact("cafe", "BRANCH_OPENING", "Компания «Рыбинскпласт» открыла новое кафе")
        self.fact("equipment", "EQUIPMENT_PURCHASE", "ООО «Рыбинскпласт» закупает станки", inn=None, valid=False)
        self.assertEqual(process(self.ctx), 3)
        rows = dashboard(self.store)["hypotheses"]
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["scenario"] for row in rows}, {"food_service", "production"})
        self.assertEqual({row["evidence"][0]["stage"] for row in rows}, {"planned", "observed"})
        self.assertEqual({row["opportunity"] for row in rows}, {"needs_clarification"})
        self.assertEqual(process(self.ctx), 0)
        self.assertEqual(dashboard(self.store)["hypotheses"], rows)

    def test_cancelled_contract_keeps_history_and_affects_only_matching_project(self):
        self.fact("a", "NEW_CONTRACT", "ООО «Рыбинскпласт» подписало договор № A1", ref="A1")
        self.fact("b", "NEW_CONTRACT", "ООО «Рыбинскпласт» подписало договор № B2", ref="B2")
        process(self.ctx)
        self.fact("cancel", "CONTRACT_TERMINATION", "Стороны расторгли договор № A1", ref="A1")
        process(self.ctx)
        states = {row["project_ref"]: row for row in dashboard(self.store)["hypotheses"]}
        self.assertEqual({key: row["state"] for key, row in states.items()}, {"A1": "refuted", "B2": "supported"})
        self.assertEqual(len(states["A1"]["evidence"]), 2)
        history = self.store.rows("SELECT state FROM hypothesis_history WHERE hypothesis_id=? ORDER BY id", (states["A1"]["id"],))
        self.assertEqual(history, [{"state": "supported"}, {"state": "refuted"}])

    def test_calendar_and_domino_preview_use_structured_roles_only(self):
        customer = "7722826409"
        self.store.upsert_companies([{"inn": customer, "name": "ООО Заказчик", "is_msp": 0}])
        self.fact("signed", "NEW_CONTRACT", "ООО «Рыбинскпласт» подписало договор № A1", ref="A1")
        saved = self.store.rows("SELECT raw_id FROM company_events WHERE id='signed'")[0]
        self.store.update("company_events", "signed", source="tenderguru")
        self.store.update("raw_news", saved["raw_id"], meta={"evidence": {"CustomerINN": customer, "INN": INN}})
        process(self.ctx)
        self.assertNotIn("calendar", dashboard(self.store))
        preview = dashboard(self.store, p1_preview=True)
        self.assertEqual(preview["calendar"][0]["recorded_date"], self.day)
        self.assertEqual((preview["domino"][0]["customer_inn"], preview["domino"][0]["supplier_inn"]), (customer, INN))

    def test_tavily_feedback_is_bounded_and_search_results_cannot_confirm_without_facts(self):
        self.fact("a", "NEW_CONTRACT", "ООО «Рыбинскпласт» подписало договор № A1", ref="A1")
        process(self.ctx)
        self.assertIsNone(verification_query(self.store, ["corpmsp.ru"], now=-1))
        http = Mock(return_value={"results": [], "usage": {"credits": 1}})
        source = TavilySource([], per_poll=1, client=Tavily(key="fixture", request=http), verification_domains=["corpmsp.ru"])
        for _ in range(3):
            self.store._x("UPDATE verification_tasks SET next_at=0")
            collect(self.ctx, sources=[source])
            process(self.ctx)
        final = dashboard(self.store)["hypotheses"][0]
        self.assertEqual(final["verification"][0]["state"], "exhausted")
        self.assertEqual(final["verification"][0]["attempts"], 3)
        self.assertEqual(final["checks"]["product_need"]["state"], "unknown")
        self.assertIsNone(verification_query(self.store, ["corpmsp.ru"]))
        self.assertEqual(http.call_count, 2)  # Повтор запроса с прежним окном берётся из кеша.

    def test_trend_with_one_window_does_not_infer_growth(self):
        self.fact("one", "BRANCH_OPENING", "ООО «Рыбинскпласт» открыло цех")
        process(self.ctx)
        rows = trend_snapshot(self.store, self.day)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["payload"]["state"], "insufficient_data")
        self.assertIsNone(rows[0]["payload"]["delta"])

    def test_registered_brand_from_niche_release_becomes_a_weak_observation(self):
        doc = Document("mb35", "company_press", "В Вологде начали производить авторское мороженое",
                       "«Валеро» — новый резидент проекта «Сделано на Вологодчине».",
                       "https://mb35.ru/novosti/test/", self.day, {"source_niche": "региональные МСП"})
        self.store.add_raw(doc)
        parse(self.ctx)
        self.assertEqual(self.store.rows("SELECT company_name,event_type FROM company_events"),
                         [{"company_name": "Валеро", "event_type": "EARLY_RESIDENCY"}])

    def test_public_html_listing_respects_robots_and_dedup(self):
        url = "https://example.org/news/"
        html = (f'<h1>Новый цех</h1><time class="article__date" datetime="{self.day}"></time>'
                '<div class="article__body">' + "Компания открыла производственный цех. " * 5 + "</div>")
        responses = {"https://example.org/robots.txt": "User-agent: *\nDisallow: /news/private/",
                     url: '<a href="item/">Цех</a><a href="private/">Закрыто</a><a href="https://internal.test/news/fake/">другой сайт</a>',
                     url + "item/": html}
        fetch = Mock(side_effect=lambda address, hosts, **_: (address, responses[address]))
        spec = {"name": "fixture", "url": url, "article_path": "/news/[^/]+/", "body": "article__body",
                "region": "Тест", "niche": "Промышленность", "expected_events": ["BRANCH_OPENING"], "per_poll": 4}
        source = NicheSource(spec, fetch=fetch)
        self.assertEqual(len(source.fetch(self.store)), 1)
        self.assertEqual(source.fetch(self.store), [])
        self.assertEqual(fetch.call_count, 4)

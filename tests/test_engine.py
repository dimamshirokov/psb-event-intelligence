"""Тесты конвейера: python -m unittest discover -s tests"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))

from engine import registry  # noqa: E402
from engine.extract import Extractor  # noqa: E402
from engine.models import Document  # noqa: E402
from engine.scheduler import Scheduler  # noqa: E402
from engine.stages import Context  # noqa: E402
from engine import api  # noqa: E402
from engine.sources import DemoSource  # noqa: E402
from engine.sources.rss import parse_rss  # noqa: E402
from engine.store import Store  # noqa: E402
from engine.textutil import find_amount, inn_is_valid, norm_company  # noqa: E402


def news(title, text="", source="rbc"):
    return Document(source=source, source_type="news", title=title, text=text)


class TextUtilTest(unittest.TestCase):
    def test_inn_checksum(self):
        self.assertTrue(inn_is_valid("7707083893"))  # контрольная сумма корректна
        self.assertFalse(inn_is_valid("7701234567"))
        self.assertTrue(inn_is_valid("500100732259"))
        self.assertFalse(inn_is_valid("12345"))

    def test_amount(self):
        self.assertEqual(find_amount("контракт на 184,5 млн руб."), 184_500_000)
        self.assertEqual(find_amount("сумма 1,2 млрд рублей"), 1_200_000_000)
        self.assertIsNone(find_amount("без суммы"))

    def test_norm_company(self):
        self.assertEqual(norm_company("ООО «АэроКомпозит-Тех»"), "аэрокомпозит тех")


class ExtractTest(unittest.TestCase):
    ex = Extractor()

    def types(self, title, text=""):
        return {e.type for e in self.ex.extract(news(title, text))}

    def test_branch(self):
        self.assertIn("BRANCH_OPENING", self.types("Сеть кофеен открыла пять новых точек"))

    def test_construction_tender_refine(self):
        t = self.types("Компания выиграла тендер на строительство школы")
        self.assertIn("CONSTRUCTION_TENDER_WIN", t)
        self.assertNotIn("NEW_CONTRACT", t)

    def test_foreign_trade_and_contract(self):
        t = self.types("Компания подписала соглашение о поставках оборудования в Индию")
        self.assertTrue({"NEW_CONTRACT", "FOREIGN_TRADE"} <= t)

    def test_industry_support_needs_state_actor(self):
        # реальный заголовок CNews 03.12.2026: частная программа, не отраслевая господдержка
        self.assertEqual(self.types("Orion soft запустил программу поддержки российских ИТ-стартапов"), set())
        self.assertIn("INDUSTRY_SUPPORT", self.types("Минпромторг запустил программу льготного кредитования"))

    def test_irrelevant(self):
        self.assertEqual(self.types("Синоптики пообещали снегопад в Москве"), set())

    def test_denial_and_hedge(self):
        e = self.ex.extract(news("Компания опровергла сообщения о заключении контракта"))[0]
        self.assertTrue(e.negated)
        e = self.ex.extract(news("По данным источников, компания может открыть новый завод"))[0]
        self.assertTrue(e.hedged)


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")
        registry.load(self.store, FIX / "msp_demo.csv")
        self.out = []
        self.ctx = Context(store=self.store, notifiers=[self.out.append])
        self.sched = Scheduler(self.ctx)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ingest(self, docs):
        n = len(self.out)
        for d in docs:
            self.store.add_raw(d)
        self.sched.run_cycle(collect=False)
        return self.out[n:]

    def run_demo(self):
        # поток приходит порциями по 2 документа, после каждой — полный цикл Scheduler
        self.ctx.sources = [DemoSource("demo", FIX / "demo_feed.jsonl", batch=2)]
        while True:
            self.sched.run_cycle()
            if not self.ctx.sources[0].remaining(self.store):
                break
        return {(r["inn"], r["event"]["type"], r["record_type"]): r for r in self.out}

    def test_full_demo_scenarios(self):
        recs = self.run_demo()
        types = {k[1] for k in recs}
        for t in ("CONSTRUCTION_TENDER_WIN", "BRANCH_OPENING", "HIRING_GROWTH", "INDUSTRY_SUPPORT",
                  "FOREIGN_TRADE", "NEW_HOLDING_COMPANY", "TAX_PROBLEM", "ENFORCEMENT", "COURT_CLAIM"):
            self.assertIn(t, types)
        # каждая запись содержит ИНН, описание события и триггер
        for r in self.out:
            self.assertTrue(inn_is_valid(r["inn"]))
            self.assertTrue(r["event"]["description"])
            if r["record_type"] == "signal":
                self.assertTrue(r["triggers"])

    def test_retraction_after_denial(self):
        self.run_demo()
        retracted = [r for r in self.out if r["record_type"] == "retraction"]
        self.assertEqual({r["company"]["name"] for r in retracted}, {"ООО «НордЭкспорт»"})

    def test_duplicates_not_reemitted(self):
        self.run_demo()
        pribor = [r for r in self.out if r["company"]["name"] == "ООО «ТехноПрибор»"]
        self.assertEqual(len(pribor), 2)  # контракт + ВЭД, а повтор в РИА только подтвердил
        self.assertLessEqual({s["source"] for s in pribor[0]["event"]["sources"]}, {"rbc", "ria"})
        self.assertEqual(self.ctx.stats["raw_duplicates"], 1)

    def test_offers_reviewed_for_risk_and_blocked_for_liquidation(self):
        self.run_demo()
        names = {r["company"]["name"] for r in self.out if r["event"]["polarity"] == "sales"}
        self.assertIn("ООО «Гермес Логистик»", names)
        self.assertNotIn("ООО «ГрандМаркет»", names)

    def test_rumor_confirmed_by_registry(self):
        self.run_demo()
        k = [r for r in self.out if r["company"]["name"] == "ООО «Пекарня Колосок»"]
        self.assertEqual(len(k), 1)
        self.assertEqual({s["source"] for s in k[0]["event"]["sources"]}, {"egrul"})

    def test_ambiguous_and_unknown_not_emitted(self):
        self.run_demo()
        unresolved = [e for e in api.list_events(self.store, self.ctx.catalog, 500) if e["status"] == "unresolved"]
        self.assertEqual(len(unresolved), 3)

    def test_new_data_manual(self):
        recs = self.ingest([news("ООО «ЭкоПак» открыло новый цех в Твери")])
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["company"]["name"], "ООО «ЭкоПак»")

    def test_hedged_single_news_pending(self):
        recs = self.ingest([news("По слухам, ООО «ЭкоПак» может открыть завод")])
        self.assertEqual(recs, [])


class RssTest(unittest.TestCase):
    def test_parse(self):
        raw = """<?xml version="1.0"?><rss><channel><item><title>Тест &amp; заголовок</title>
        <link>https://example.org/1</link><description>&lt;p&gt;Текст&lt;/p&gt;</description>
        <pubDate>Thu, 04 Dec 2026 10:00:00 +0300</pubDate></item></channel></rss>""".encode()
        docs = parse_rss(raw, "rbc")
        self.assertEqual(docs[0].title, "Тест & заголовок")
        self.assertEqual(docs[0].text, "Текст")
        self.assertTrue(docs[0].published_at.startswith("2026-12-04"))


if __name__ == "__main__":
    unittest.main()

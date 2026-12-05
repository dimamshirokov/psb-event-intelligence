"""Сквозные сценарии на изолированной БД. Сетевые сервисы заменены на тестовых границах."""

import os
import tempfile
import threading
import time
import unittest
import zipfile
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

from engine import registry
from engine.intelligence import dossier, explain, recommendations
from engine.models import Document
from engine.parallel import prepare
from engine.scheduler import Job, Scheduler
from engine.sources.debt import DebtSource
from engine.sources.company_news import CompanyNewsSource
import json
from engine.sources.fns import status_from_text
from engine.stages import Context, collector
from engine.store import Store

FIX = Path(__file__).parent / "fixtures" / "msp_demo.csv"
INN = "6920819673"
NAME = "ООО «ЭкоПак»"


class ArchitectureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.db"
        self.store = Store(self.path)
        registry.load(self.store, FIX)
        self.ctx = Context(self.store)
        self.scheduler = Scheduler(self.ctx)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def event(self, kind, fact, ref, source="fns", source_type="registry", **attrs):
        self.store.add_raw(
            Document(
                source,
                source_type,
                fact,
                url=f"https://example.test/{source}/{ref}",
                meta={
                    "event_type": kind,
                    "company": NAME,
                    "inn": INN,
                    "ref": ref,
                    **attrs,
                },
            )
        )

    def drain(self):
        return self.scheduler.run_cycle(collect=False)

    def test_debt_archive_joins_registry_restarts_and_keeps_products(self):
        day = date.today().strftime("%d.%m.%Y")
        xml = "<Файл>"
        for i, (inn, total) in enumerate([(INN, 35000), ("1111111111", 500), (INN, 0)]):
            xml += (
                f'<Документ ДатаСост="{day}" ДатаДок="{day}" ИдДок="test-{i}">'
                f'<СведНП ИННЮЛ="{inn}" НаимОрг="{NAME}"/><СведНедоим ОбщСумНедоим="{total}"/>'
                "</Документ>"
            )
        path = self.path.with_suffix(".zip")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("a.xml", (xml + "</Файл>").encode())
        self.ctx.sources = [DebtSource()]
        with patch.dict(os.environ, {"PSB_DEBT_ZIP": str(path)}):
            self.assertEqual(self.scheduler.run_cycle()["collector"], 1)
            self.store.close()
            self.store = Store(self.path)
            self.ctx.store = self.store
            self.assertEqual(self.scheduler.run_cycle()["collector"], 0)
        self.event(
            "TENDER_WIN", "Подтверждена победа компании в закупке оборудования", "t1"
        )
        self.event(
            "TENDER_WIN", "Опубликован итог другого тендера на поставку упаковки", "t2"
        )
        self.drain()
        rows = {r["kind"]: r for r in recommendations(self.store, INN)}
        self.assertEqual(set(rows), {"product", "risk"})
        self.assertEqual(recommendations(self.store, INN, kind="product"), [rows["product"]])
        self.assertEqual(recommendations(self.store, INN, kind="risk"), [rows["risk"]])
        self.assertEqual(rows["product"]["event_count"], 2)
        self.assertEqual(len(rows["product"]["evidence"]), 2)
        self.assertEqual(rows["risk"]["event_count"], 1)
        self.assertTrue(rows["product"]["review_required"])
        self.assertLess(rows["risk"]["evidence"][0]["relevance_score"], 0.5)
        self.assertIn("35000", rows["risk"]["evidence"][0]["quote"])
        self.assertEqual(len(dossier(self.store, INN)["facts"]), 3)

    def test_conflicting_amounts_invalidate_published_recommendation(self):
        self.event(
            "TENDER_WIN",
            "Опубликован протокол первой закупки",
            "ref",
            amount=10_000_000,
        )
        self.drain()
        self.assertTrue(recommendations(self.store, INN))
        self.event(
            "TENDER_WIN",
            "Объявлен другой размер по этому протоколу",
            "ref",
            source="other",
            amount=20_000_000,
        )
        self.drain()
        self.assertFalse(recommendations(self.store, INN))
        states = self.store.rows(
            "SELECT validation_status,contradictory_sources FROM company_events"
        )
        self.assertTrue(
            all(
                r["validation_status"] == "conflicting" and r["contradictory_sources"]
                for r in states
            )
        )

    def test_reprints_share_one_vote_then_independent_source_confirms(self):
        for source in ["a", "b"]:
            self.event(
                "TENDER_WIN",
                "Компания выиграла тендер на поставку упаковки",
                "12",
                source,
                "news",
            )
        self.drain()
        self.assertFalse(recommendations(self.store, INN))
        self.event(
            "TENDER_WIN",
            "Протокол о победе поставщика опубликован по итогам заседания",
            "12",
            "c",
            "news",
        )
        self.drain()
        self.assertEqual(recommendations(self.store, INN)[0]["event_count"], 1)
        self.assertEqual(
            self.store.rows("SELECT confidence FROM company_events WHERE is_valid=1")[
                0
            ]["confidence"],
            0.75,
        )

    def test_risk_is_assigned_only_to_defendant(self):
        text = (
            "Истец: ООО «АэроКомпозит-Тех» (ИНН 7715881399). "
            "Ответчик: ООО «ВолгаАвиаСервис» (ИНН 6398698790)."
        )
        for inn in ["7715881399", "6398698790"]:
            self.store.add_raw(
                Document(
                    "court",
                    "court",
                    "Иск о взыскании задолженности",
                    text,
                    url=f"https://example.test/{inn}",
                    meta={"inn": inn, "event_type": "COURT_CLAIM"},
                )
            )
        self.drain()
        self.assertEqual(
            [r["inn"] for r in recommendations(self.store)], ["6398698790"]
        )
        self.assertEqual(
            self.store.rows(
                "SELECT mapping_status FROM company_events WHERE status='not_found'"
            )[0]["mapping_status"],
            "ambiguous",
        )

    def test_status_and_registry_reimport_preserve_liquidation(self):
        self.assertNotEqual(
            status_from_text(
                "Принято решение о предстоящем исключении недействующего юридического лица"
            ),
            "active",
        )
        self.assertEqual(status_from_text(""), "unknown")
        row = self.store.company(INN)
        self.store.upsert_companies([{**row, "status": "liquidated"}])
        registry.load(self.store, FIX)
        self.assertEqual(self.store.company(INN)["status"], "liquidated")
        self.store.upsert_companies([{**self.store.company(INN), "is_msp": 0}])
        self.event(
            "LIQUIDATION",
            "ЕГРЮЛ опубликовал запись о прекращении деятельности",
            "closed",
        )
        self.drain()
        self.assertEqual(recommendations(self.store, INN)[0]["kind"], "risk")

    def test_interpretation_cannot_add_evidence(self):
        self.event("TENDER_WIN", "Поставщик признан победителем тендера", "award")
        self.drain()
        rec = recommendations(self.store, INN)[0]
        self.ctx.llm = Mock()
        self.ctx.llm.interpret.return_value = {
            "focus": "funding",
            "event_ids": ["invented"],
        }
        explain(self.ctx, INN)
        self.assertEqual(recommendations(self.store, INN)[0]["analysis"], "rules")
        ident = rec["evidence"][0]["id"]
        self.ctx.llm.interpret.return_value = {"focus": "funding", "event_ids": [ident]}
        explain(self.ctx, INN)
        updated = recommendations(self.store, INN)[0]
        self.assertEqual(
            (updated["focus_events"], updated["priority"], updated["analysis"]),
            ([ident], rec["priority"], "llm"),
        )

    def test_fns_debt_keeps_rule_explanation_without_calling_model(self):
        self.event("TAX_PROBLEM", "Задолженность по данным ФНС", "debt", source="fns_debt", amount=35000)
        self.drain()
        self.ctx.llm = Mock()
        self.assertTrue(explain(self.ctx, INN))
        self.ctx.llm.interpret.assert_not_called()
        rec = recommendations(self.store, INN)[0]
        self.assertEqual((rec["kind"], rec["analysis"]), ("risk", "rules"))
        self.assertEqual(rec["evidence"][0]["source"], "fns_debt")

    def test_four_tasks_and_scheduler_restarts(self):
        barrier = threading.Barrier(4, timeout=4)

        def task(n):
            barrier.wait()
            return n

        self.assertEqual(prepare(range(4), task, 4), list(range(4)))
        stop = threading.Event()
        runs = []

        def tick(ctx):
            runs.append(time.monotonic())
            if len(runs) == 2:
                stop.set()
            return 0

        Scheduler(self.ctx, [Job("tick", tick, 0.06, limit=0)]).run_forever(stop)
        self.assertEqual(len(runs), 2)
        self.assertEqual(self.store.get_state("scheduler")["stage"], "tick")

    def test_failed_collection_keeps_cursor_and_sets_backoff(self):
        class Broken:
            name = "test"

            def fetch(self, store):
                store.set_state(self.name, {"member": 12})
                raise TimeoutError()

        self.assertEqual(collector.run(self.ctx, sources=[Broken()]), 0)
        self.assertEqual(self.store.get_state("test"), {})
        self.assertGreater(self.store.get_state("poll:test")["next_at"], time.time())

    def test_no_negative_evidence_and_linked_hypothesis(self):
        self.event(
            "BRANCH_OPENING",
            "Подтверждено открытие новой производственной площадки",
            "open",
        )
        self.event(
            "HIRING_GROWTH",
            "Опубликовано сообщение о расширении штата компании",
            "hire",
        )
        self.drain()
        self.assertEqual(
            {r["kind"] for r in recommendations(self.store, INN)}, {"product"}
        )
        profile = dossier(self.store, INN)
        self.assertEqual(len(profile["hypotheses"][0]["event_ids"]), 2)

    def test_full_snapshot_excludes_members_and_rolls_back_broken_import(self):
        path = self.path.with_suffix(".csv")
        path.write_text("inn,name,employees\n6920819673,ООО «ЭкоПак»,12\n")
        registry.load(self.store, path, batch=1, complete_snapshot=True)
        self.assertEqual(self.store.company("7715881399")["is_msp"], 0)
        self.assertEqual(self.store.company("7715881399")["was_msp"], 1)
        path.write_text("inn,name,employees\n7715881399,Тест,2\n123,Ошибка,х\n")
        with self.assertRaises(ValueError):
            registry.load(self.store, path, batch=1, complete_snapshot=True)
        self.assertEqual(self.store.company("7715881399")["is_msp"], 0)
        self.assertEqual(self.store.company(INN)["is_msp"], 1)

    def test_archive_search_keeps_only_editorial_mentions_and_does_not_assign_inn(self):
        item = {
            "fronturl": "https://www.rbc.ru/business/abc",
            "project_nick": "rbcnews",
            "title": "ЭкоПак открыл цех",
            "body": "Информация о производстве",
            "publish_date": date.today().isoformat(),
        }
        response = {
            "items": [
                item,
                {**item, "project_nick": "rbccompanies"},
                {**item, "title": "Другой завод"},
            ]
        }
        source = CompanyNewsSource(INN, http=Mock(return_value=json.dumps(response)))
        documents = source.fetch(self.store)
        self.assertEqual(len(documents), 1)
        self.assertNotIn("inn", documents[0].meta)
        self.assertEqual(documents[0].url, item["fronturl"])

    def test_hybrid_routing_and_offline_override(self):
        from engine.__main__ import make_context

        env = {
            "LLM_PROVIDER": "local",
            "LLM_BASE_URL": "http://127.0.0.1:1234/v1",
            "LLM_MODEL": "test",
            "RANK_LLM_PROVIDER": "gigachat",
            "GIGACHAT_AUTH_KEY": "test-only",
        }
        with patch.dict(os.environ, env, clear=True):
            for choice in (True, False, "none"):
                ctx = make_context(self.path, online=False, llm=choice, console=False)
                try:
                    if choice is True:
                        self.assertEqual(
                            (ctx.llm.provider, ctx.rank_llm.provider),
                            ("local", "gigachat"),
                        )
                    else:
                        self.assertIsNone(ctx.llm)
                        self.assertIsNone(ctx.rank_llm)
                finally:
                    ctx.store.close()

    def test_oauth_credentials_and_scope(self):
        import base64
        from engine.llm import GigaChatClient

        credentials = {
            "GIGACHAT_CLIENT_ID": "client",
            "GIGACHAT_CLIENT_SECRET": "secret",
        }
        with patch.dict(os.environ, credentials, clear=True):
            client = GigaChatClient.from_env()
            client.post = Mock(
                return_value={"access_token": "test", "expires_at": 10000000000}
            )
            client._access_token()
            _, body, headers, *_ = client.post.call_args.args
            self.assertEqual(
                headers["Authorization"],
                "Basic " + base64.b64encode(b"client:secret").decode(),
            )
            self.assertEqual(body, b"scope=GIGACHAT_API_PERS")
        with patch.dict(
            os.environ,
            {"GIGACHAT_AUTH_KEY": "ready", "GIGACHAT_SCOPE": "GIGACHAT_API_CORP"},
            clear=True,
        ):
            self.assertEqual(GigaChatClient.from_env().scope, "GIGACHAT_API_CORP")

    def test_registered_brand_and_typo_with_ogrn(self):
        from engine.models import Event
        from engine.resolve import Resolver

        company = self.store.company("7715881399")
        self.store.upsert_companies([{**company, "ogrn": "1234567890123"}])
        resolver = Resolver(self.store)

        def resolve(name, text):
            event = Event(
                "BRANCH_OPENING",
                "doc",
                "rbc",
                "news",
                text,
                text,
                "2026-11-01",
                "",
                company_name=name,
            )
            return resolver.resolve(event, text, "sales")[0]

        typo = "АэроКомпазит-Тех"
        self.assertEqual(
            resolve(typo, f"ООО «{typo}» открыло склад. ОГРН 1234567890123").inn,
            company["inn"],
        )
        self.assertIsNone(resolve(typo, f"ООО «{typo}» открыло склад").inn)
        self.assertEqual(
            resolve(
                "Бренд-Х", "Оператор бренда «Бренд-Х» — ООО «АэроКомпозит-Тех»"
            ).inn,
            company["inn"],
        )

    def test_migration_preserves_archive_and_remembers_completion(self):
        self.store._x(
            "CREATE TABLE documents (id TEXT,source TEXT,source_type TEXT,url TEXT,title TEXT,text TEXT,"
            " published_at TEXT,meta TEXT,ingested_at TEXT)"
        )
        self.store._x(
            "INSERT INTO documents VALUES ('old','rbc','news','','Пресса','','2025-01-01','{}','2025-01-01')"
        )
        self.assertEqual(self.store.migrate_legacy(), 1)
        self.store._x("DELETE FROM raw_news WHERE id='old'")
        self.assertEqual(self.store.migrate_legacy(), 0)
        self.assertTrue(self.store.rows("SELECT id FROM documents WHERE id='old'"))

    def test_failed_interpretation_retries_after_restart_without_changing_score(self):
        from engine.intelligence import interpret_pending

        self.event("TENDER_WIN", "Поставщик признан победителем тендера", "award")
        self.drain()
        rec = recommendations(self.store, INN)[0]
        self.ctx.llm = Mock()
        self.ctx.llm.provider = "gigachat"
        self.ctx.llm.interpret.side_effect = TimeoutError()
        interpret_pending(self.ctx)
        self.assertGreater(
            self.store.rows("SELECT next_at FROM interpretation_queue")[0]["next_at"],
            time.time(),
        )
        self.store.close()
        self.store = Store(self.path)
        self.ctx.store = self.store
        self.store._x("UPDATE interpretation_queue SET next_at=0")
        self.ctx.llm.interpret.side_effect = None
        self.ctx.llm.interpret.return_value = {
            "focus": "operations",
            "event_ids": [rec["evidence"][0]["id"]],
        }
        interpret_pending(self.ctx)
        self.assertFalse(self.store.rows("SELECT inn FROM interpretation_queue"))
        updated = recommendations(self.store, INN)[0]
        self.assertEqual(
            (updated["priority"], updated["analysis_provider"]),
            (rec["priority"], "gigachat"),
        )

    def test_extracted_date_requires_source_evidence(self):
        from engine.stages.parser import grounded_event_date

        published = "2026-12-05T05:30:00+03:00"
        self.assertEqual(
            grounded_event_date("2024-06-15", "Завод открыли", published), published
        )
        self.assertEqual(
            grounded_event_date(
                "2026-12-04", "Цех открыли 4 декабря 2026 года", published
            ),
            "2026-12-04",
        )
        self.assertEqual(
            grounded_event_date("2026-02-31", "31.02.2026", published), published
        )

    def test_legislation_captures_official_stage_without_company_trigger(self):
        from engine.sources.legislation import LegislationSource

        page = """
        <div data-clickopen="/bill/123-9">
          <span class="o_date">Зарегистрирован 04.12.2026</span>
          <div class="o_txt"><p>О внесении изменений в Налоговый кодекс</p></div>
          <span class="date_time">05.12.2026 <span>13:38</span></span>
          <span class="title_last_stage">1.2 Прохождение у Председателя Думы</span>
        </div>
        <div data-clickopen="https://elsewhere.test/bill/123-9"></div>
        """
        self.ctx.sources = [LegislationSource(http=Mock(return_value=page.encode()),
                                              clock=lambda: date(2026, 12, 5))]
        self.assertEqual(self.scheduler.run_cycle()["collector"], 1)
        self.assertEqual(self.scheduler.run_cycle()["collector"], 0)
        row = self.store.rows(
            "SELECT url,text,published_at,meta,outcome_code FROM raw_news"
        )[0]
        self.assertEqual(row["url"], "https://sozd.duma.gov.ru/bill/123-9")
        self.assertEqual(row["published_at"], "2026-12-05T13:38:00")
        self.assertEqual(row["outcome_code"], "legislative_context")
        self.assertTrue(json.loads(row["meta"])["business_relevant"])
        self.assertFalse(recommendations(self.store))

    def test_expired_evidence_leaves_active_recommendations(self):
        self.event("BRANCH_OPENING", "Открытие новой производственной площадки", "open")
        self.drain()
        self.assertTrue(recommendations(self.store, INN))
        self.store._x("UPDATE triggers SET event_date='2000-01-01',scored_on=NULL")
        self.drain()
        self.assertEqual(recommendations(self.store, INN), [])

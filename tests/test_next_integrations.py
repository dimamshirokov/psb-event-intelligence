import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from engine.llm import LLMError, OpenAICompatibleClient
from engine.models import Document, Event
from engine.resolve import Resolver
from engine.scheduler import Scheduler
from engine.sources.dadata import DaData
from engine.sources.procurement import SprosRadar, TenderGuru
from engine.sources.support import SupportSource
from engine.sources.tavily import Tavily, TavilySource, canonical_url
from engine.stages import Context
from engine.stages.parser import run as parse
from engine.store import Store

NOW = datetime.now(timezone.utc)
INN = "7610132917"


class NextIntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "tests.db")
        self.addCleanup(self.store.close)
        self.store.upsert_companies(
            [{"inn": INN, "name": "ООО «Рыбинскпласт»", "norm_name": "рыбинскпласт"}]
        )

    def test_tavily_ingests_publisher_body_and_dedups(self):
        link = "https://corpmsp.ru/news/new-workshop/"
        request = Mock(
            return_value={
                "results": [
                    {"url": link + "?utm_source=tavily", "content": "выдуманный текст"}
                ],
                "usage": {"credits": 1},
            }
        )
        client = Tavily(key="test-only", request=request)
        body = "Компания «Рыбинскпласт» открыла новый производственный цех. " * 3
        html = (
            f'<html><head><meta property="article:published_time" content="{NOW.isoformat()}"></head>'
            f'<body><h1>Новый производственный цех</h1><div class="text-news">{body}</div></body></html>'
        )
        fetch = Mock(return_value=(link, html))
        source = TavilySource(
            [
                {
                    "kind": "event_discovery",
                    "query": "производственный цех",
                    "domains": ["corpmsp.ru"],
                }
            ],
            per_poll=1,
            daily_limit=2,
            client=client,
            fetch_page=fetch,
        )
        scheduler = Scheduler(Context(self.store, sources=[source]))
        self.assertEqual(scheduler.run_cycle()["collector"], 1)
        self.assertEqual(scheduler.run_cycle()["collector"], 0)
        self.assertEqual(scheduler.run_cycle()["collector"], 0)
        self.assertEqual(request.call_count, 2)
        fetch.assert_called_once()
        row = self.store.rows("SELECT text,meta FROM raw_news")[0]
        self.assertIn("Рыбинскпласт", row["text"])
        self.assertNotIn("выдуманный", row["text"])
        self.assertEqual(json.loads(row["meta"])["origin_url"], link)
        with self.assertRaises(ValueError):
            canonical_url("https://corpmsp.ru@127.0.0.1/secret", {"corpmsp.ru"})

    def test_public_notice_has_no_supplier_event_and_records_cursor(self):
        request = Mock(
            side_effect=[
                {
                    "results": [
                        {
                            "purchase_number": "12345",
                            "legal_regime": 44,
                            "eis_url": "https://zakupki.gov.ru/epz/order/notice/view.html?regNumber=12345",
                            "source_published_at": NOW.isoformat(),
                            "customer_inn": INN,
                        }
                    ],
                    "next_cursor": "next",
                },
                {"results": [], "next_cursor": None},
            ]
        )
        src = SprosRadar(request=request, pages=2)
        self.assertEqual(
            Scheduler(Context(self.store, sources=[src])).run_cycle()["collector"], 1
        )
        self.assertIn("cursor=next", request.call_args.args[0])
        self.assertEqual(
            self.store.rows("SELECT outcome_code FROM raw_news"),
            [{"outcome_code": "structured_observation"}],
        )
        self.assertFalse(self.store.rows("SELECT id FROM triggers"))

    def test_fns_support_keeps_only_recent_recipient_and_no_deposit(self):
        archive = Path(self.store.path).with_suffix(".zip")
        day = NOW.strftime("%d.%m.%Y")
        xml = f'<Файл><Документ ИдДок="source-identifier"><СвЮЛ ИННЮЛ="{INN}" ОГРН="1207600017756"/><СвПредПод НомерПод="123" ДатаПрин="{day}" ИННЮЛ="9701083410"><ВидПод НаимВид="Грант"/></СвПредПод></Документ></Файл>'
        with zipfile.ZipFile(archive, "w") as f:
            f.writestr("001.xml", xml)
        with patch.dict("os.environ", {"PSB_SUPPORT_ZIP": str(archive)}):
            source = SupportSource()
            scheduler = Scheduler(Context(self.store, sources=[source]))
            self.assertEqual(scheduler.run_cycle()["collector"], 1)
            self.assertEqual(scheduler.run_cycle()["collector"], 0)
        meta = json.loads(self.store.rows("SELECT meta FROM raw_news")[0]["meta"])
        self.assertEqual(meta["inn"], INN)
        self.assertTrue(meta["backfill"])
        self.assertFalse(self.store.rows("SELECT id FROM triggers"))

    def test_tenderguru_signed_contract_uses_supplier_and_official_reference(self):
        src = TenderGuru(key="test-only")
        row = {
            "ID": "123",
            "ContractId": "3456",
            "Law": "ФЗ-44",
            "SignDate": NOW.strftime("%d-%m-%Y"),
            "CustomerINN": "9701083410",
            "INN": INN,
            "Org": "ООО «Рыбинскпласт»",
            "Price": "15000000",
            "ContractName": "Поставка упаковки",
        }
        (doc,) = src.documents(row)
        self.assertEqual(doc.meta["inn"], INN)
        self.assertEqual(doc.meta["event_type"], "NEW_CONTRACT")
        self.assertNotIn("test-only", doc.url)
        eis = Document(
            "zakupki",
            "procurement",
            "Данные ЕИС о заключении контракта",
            url=doc.url,
            published_at=doc.published_at,
            meta={**doc.meta, "event_type": "TENDER_WIN"},
        )
        self.store.add_raw(eis)
        self.store.add_raw(doc)
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.assertEqual(
            self.store.rows("SELECT count(*) n FROM company_events WHERE is_valid=1")[
                0
            ]["n"],
            1,
        )

    def test_dadata_filters_candidates_and_uses_cache(self):
        request = Mock(
            return_value={
                "suggestions": [
                    {
                        "data": {
                            "inn": INN,
                            "name": {"short_with_opf": "Рыбинскпласт"},
                            "state": {"status": "ACTIVE"},
                        }
                    },
                    {"data": {"inn": "000", "state": {"status": "ACTIVE"}}},
                ]
            }
        )
        client = DaData(self.store, key="test-only", request=request)
        self.assertEqual([x["inn"] for x in client.suggest("Рыбинскпласт")], [INN])
        client.suggest("Рыбинскпласт")
        request.assert_called_once()
        self.assertEqual(
            request.call_args.kwargs["headers"]["Authorization"], "Token test-only"
        )

    def test_grounded_sales_actor_uses_discovery_after_name_lookup_miss(self):
        online = Mock(last_code="company_unknown")
        online.find_by_name.return_value = (None, "Точное название не найдено")
        discovery = Mock()
        discovery.discover.return_value = {"status": "mapped", "inn": INN, "reason": "Подтверждена связь с брендом"}
        text = "Производитель «Рыбинская упаковка» открыл новый цех."
        event = Event("BRANCH_OPENING", "news-item", "corpmsp", "company_press", text, text,
                      NOW.date().isoformat(), company_name="Рыбинская упаковка", quote=text,
                      attributes={"actor_grounded": True})
        result = Resolver(self.store, online, discovery=discovery).resolve(event, text, "sales")
        discovery.discover.assert_called_once_with("Рыбинская упаковка", text, "subject", ())
        self.assertEqual(result[0].inn, INN)

    def test_429_blocks_repeat_request_until_retry_after(self):
        error = LLMError("quota", "http_429")
        error.retry_after = 10
        request = Mock(side_effect=[error, {"choices": []}])
        clock = Mock(return_value=100)
        client = OpenAICompatibleClient(
            "qwen", "https://example.test/v1", "test", post=request, clock=clock
        )
        with self.assertRaises(LLMError) as first:
            client._send({})
        self.assertEqual(first.exception.code, "http_429")
        with self.assertRaises(LLMError) as second:
            client._send({})
        self.assertEqual(second.exception.code, "rate_limited")
        self.assertEqual(request.call_count, 1)
        clock.return_value = 112
        self.assertEqual(client._send({}), {"choices": []})

    def test_backfill_suppresses_external_delivery_on_restart(self):
        from engine.notify import WebhookNotifier

        doc = Document(
            "fns",
            "registry",
            "ФНС опубликовала сведения о недоимке",
            meta={"event_type": "TAX_PROBLEM", "inn": INN},
        )
        self.store.add_raw(doc)
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.store.reprocess()
        path = self.store.path
        reopened = Store(path)
        self.addCleanup(reopened.close)
        local = Mock()
        context = Context(
            reopened, notifiers=[WebhookNotifier("https://example.test/"), local]
        )
        with patch.object(WebhookNotifier, "__call__") as delivery:
            Scheduler(context).run_cycle(collect=False)
            delivery.assert_not_called()
        self.assertTrue(local.called)
        self.assertEqual(
            len(reopened.rows("SELECT id FROM triggers WHERE status='active'")), 1
        )

    def test_structured_entries_overtake_archived_text(self):
        old = [Document("ria", "news", f"Старая статья {i}") for i in range(3)]
        for doc in old:
            self.store.add_raw(doc)
            self.store.update("raw_news", doc.id, fetched_at="2025-01-01 00:00:00")
        registry = Document(
            "fns",
            "registry",
            "Задолженность компании",
            meta={"event_type": "TAX_PROBLEM", "inn": INN},
        )
        self.store.add_raw(registry)
        self.assertEqual(parse(Context(self.store), limit=2), 2)
        self.assertEqual(
            self.store.rows("SELECT status FROM raw_news WHERE id=?", (registry.id,))[
                0
            ]["status"],
            "processed",
        )
        self.assertEqual(
            self.store.rows(
                "SELECT COUNT(*) n FROM raw_news WHERE source='ria' AND status='processed'"
            )[0]["n"],
            1,
        )

    def test_registry_backlog_keeps_slots_for_recent_news(self):
        archived = Document("ria", "news", "Старая статья из очереди")
        self.store.add_raw(archived)
        self.store.update("raw_news", archived.id, fetched_at="2025-01-01 00:00:00")
        for i in range(10):
            self.store.add_raw(Document("fns_debt", "registry", f"Запись ФНС {i}"))
        for i in range(5):
            self.store.add_raw(Document("corpmsp", "company_press", f"Публикация {i}"))
        self.assertEqual(parse(Context(self.store), limit=8), 8)
        self.assertEqual(self.store.rows(
            "SELECT source,COUNT(*) n FROM raw_news WHERE status='processed' GROUP BY source ORDER BY source"
        ), [{"source": "corpmsp", "n": 4}, {"source": "fns_debt", "n": 3}, {"source": "ria", "n": 1}])

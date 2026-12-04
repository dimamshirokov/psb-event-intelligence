"""Регрессии обработки документов, идентификации риска и маршрутизации моделей."""
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from engine import registry
from engine.llm import Chat, Models, OAUTH_URL
from engine.models import Document
from engine.pipeline import Engine
from engine.store import Store

FIX = Path(__file__).parent / "fixtures"


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "db"
        self.store = Store(self.db)
        self.addCleanup(self.store.close)
        registry.load(self.store, FIX / "msp_demo.csv")
        self.sent = []
        self.engine = Engine(self.store, [self.sent.append])

    def test_four_preparations_but_ordered_commit(self):
        gate = threading.Barrier(4, timeout=3)
        extract = self.engine.extractor.extract

        def together(doc):
            gate.wait()
            return extract(doc)

        docs = [Document("rbc", "news", f"ООО «ЭкоПак» открыло новый цех № {i}") for i in range(8)]
        with patch.object(self.engine.extractor, "extract", side_effect=together):
            self.engine.ingest(docs + docs[:1])
        self.assertEqual([r["event"]["title"] for r in self.sent], [d.title for d in docs])
        self.assertEqual(self.store.processing_counts(), {"done": 8})
        self.assertEqual(self.engine.stats["duplicate_documents"], 1)

    def test_transaction_retry_with_new_engine(self):
        doc = Document("rbc", "news", "ООО «ЭкоПак» открыло новый цех")
        with patch.object(self.store, "save_event", side_effect=RuntimeError):
            self.engine.ingest([doc])
        self.assertEqual(self.store.list_records(), [])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.document_status(doc.id), "failed")
        reopened = Store(self.db)
        self.addCleanup(reopened.close)
        engine = Engine(reopened, [self.sent.append])
        self.assertEqual(len(engine.retry_pending()), 1)
        self.assertEqual(engine.ingest([doc]), [])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(reopened.processing_counts(), {"done": 1})

    def test_court_does_not_assign_first_inn_to_defendant(self):
        doc = Document("rbc", "news", "Компания подала иск о взыскании задолженности",
                       "Истец ООО «АэроКомпозит-Тех» ИНН 7715881399. Ответчик ООО «ВолгаАвиаСервис» ИНН 6398698790.")
        rec, = self.engine.ingest([doc])
        self.assertEqual((rec["inn"], rec["event"]["subject_role"]), ("6398698790", "defendant"))
        self.assertEqual(self.engine.ingest([Document("rbc", "news", doc.title, "Истец ИНН 7715881399.")]), [])

    def test_two_rumors_cannot_generate_sales(self):
        docs = [Document(s, "news", "По слухам ООО «ЭкоПак» открыло новый цех") for s in ("rbc", "ria")]
        self.assertEqual(self.engine.ingest(docs), [])
        self.assertEqual(self.store.event_status_counts(), {"pending": 2})

    def test_regional_scope_without_and_with_a_match(self):
        def program(region):
            return Document("ria", "news", "Льготная программа", f"Только на территории {region}.",
                            meta={"event_type": "INDUSTRY_SUPPORT", "okved_targets": ["41", "42"]})
        self.assertEqual(self.engine.ingest([program("Камчатского края")]), [])
        rec, = self.engine.ingest([program("Нижегородской области")])
        self.assertEqual(rec["company"]["region"], "Нижегородская область")

    def test_hybrid_model_path_and_bad_citation_retry(self):
        quote = "ООО «ЭкоПак» ввело в строй второй цех."
        doc = Document("rbc", "news", "Сообщение компании", quote)
        local, cloud = Mock(), Mock()
        self.engine.models = Models(local, cloud)
        local.ask.side_effect = [{"events": [{"type": "BRANCH_OPENING", "quote": "Вымышленная цитата"}]},
                                 {"events": [{"type": "BRANCH_OPENING", "quote": quote}]}]
        cloud.ask.return_value = {"question": "Требуется ли финансирование нового цеха?"}
        self.assertEqual(self.engine.ingest([doc]), [])
        cloud.ask.assert_not_called()
        rec, = self.engine.retry_pending()
        self.assertEqual(rec["event"]["evidence"], [quote])
        self.assertEqual(self.store.list_records()[0]["manager_question"], cloud.ask.return_value["question"])
        self.assertEqual(len(self.sent), 1)

    def test_cloud_failure_keeps_rule_signal(self):
        cloud = Mock()
        cloud.ask.side_effect = TimeoutError()
        self.engine.models = Models(local=Mock(), cloud=cloud)
        self.engine.ingest([Document("egrul", "registry", "Регистрация филиала",
                                     meta={"event_type": "BRANCH_OPENING", "inn": "7715881399"})])
        self.engine.models.local.ask.assert_not_called()
        self.assertEqual(self.engine.stats["brief_errors"], 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.store.list_records(), self.sent)


class ProviderTests(unittest.TestCase):
    def test_oauth_cache_and_parallel_limit(self):
        active = peak = tokens = 0

        def transport(url, body, headers, ctx):
            nonlocal active, peak, tokens
            if url == OAUTH_URL:
                tokens += 1
                self.assertEqual(body, b"scope=GIGACHAT_API_PERS")
                self.assertEqual(headers["Authorization"], "Basic test")
                return {"access_token": "fixture", "expires_at": int((time.time() + 1800) * 1000)}
            self.assertEqual(headers["Authorization"], "Bearer fixture")
            self.assertEqual(len(json.loads(body)["messages"]), 2)
            active += 1
            peak = max(peak, active)
            time.sleep(.01)
            active -= 1
            return {"choices": [{"message": {"content": '{"ok":true}'}}]}

        chat = Chat("https://example.test", "model", auth_key="test", transport=transport)
        with patch("engine.llm.ssl_context"), ThreadPoolExecutor(max_workers=4) as pool:
            got = list(pool.map(lambda i: chat.ask("system", i), range(4)))
        self.assertEqual(got, [{"ok": True}] * 4)
        self.assertEqual((tokens, peak), (1, 1))

    def test_429_cooldown(self):
        transport = Mock(side_effect=HTTPError("test", 429, "busy", {"Retry-After": "9"}, None))
        chat = Chat("http://localhost", "model", transport=transport)
        with self.assertRaises(HTTPError):
            chat.ask("system", {})
        with self.assertRaises(RuntimeError):
            chat.ask("system", {})
        self.assertEqual(transport.call_count, 1)

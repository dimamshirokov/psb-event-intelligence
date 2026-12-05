"""GigaChat (тестовый OAuth + chat сервер) и диагностика «Почему нет сигнала»: сквозные примеры.

Тесты не требуют ключа GigaChat: тестовый HTTP-сервер повторяет протокол Сбера
(POST /api/v2/oauth → access_token, POST /api/v1/chat/completions с Bearer-токеном).
"""
import json
import logging
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))

from engine import api, registry  # noqa: E402
from engine.diagnostics import DOC_FLAGS, DOC_REASONS, EVENT_REASONS, Diagnostics, Filters, active_signal_counts  # noqa: E402
from engine.llm import GigaChatClient, LLMError, from_env  # noqa: E402
from engine.models import Document  # noqa: E402
from engine.scheduler import Scheduler  # noqa: E402
from engine.sources import DemoSource  # noqa: E402
from engine.stages import Context  # noqa: E402
from engine.store import Store  # noqa: E402

AUTH_KEY = "dGVzdC1jbGllbnQ6dGVzdC1zZWNyZXQ="  # фиктивный ключ (base64 «test-client:test-secret»)
ECOPACK_TAX = "ФНС заблокировала счета ООО „ЭкоПак“"


class FakeGigaChat:
    """Тестовый сервер: OAuth Сбера и /chat/completions. mode: ok | down | 401once | 429 | slow."""

    def __init__(self):
        self.mode = "ok"
        self.content = json.dumps({"relevant": False, "events": []})
        self.oauth_calls = 0
        self.chat_calls = 0
        self.tokens_seen: list[str] = []
        self.active = 0
        self.max_active = 0
        self.issued = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj, headers=None):
                data = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/api/v2/oauth":
                    fake.oauth_calls += 1
                    ok = (self.headers.get("Authorization") == f"Basic {AUTH_KEY}" and self.headers.get("RqUID")
                          and b"scope=GIGACHAT_API_PERS" in body)
                    if not ok:
                        return self._send(401, {"message": "bad auth"})
                    fake.issued += 1
                    return self._send(200, {"access_token": f"tok-{fake.issued}",
                                            "expires_at": int((time.time() + 1800) * 1000)})
                fake.chat_calls += 1
                fake.active += 1
                fake.max_active = max(fake.max_active, fake.active)
                try:
                    token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                    fake.tokens_seen.append(token)
                    if fake.mode == "down":
                        return self._send(503, {"message": "unavailable"})
                    if fake.mode == "401once" and token == "tok-1":
                        return self._send(401, {"message": "token expired"})
                    if fake.mode == "429":
                        return self._send(429, {"message": "too many"}, {"Retry-After": "120"})
                    if fake.mode == "slow":
                        time.sleep(0.6)
                    elif fake.mode == "concurrency":
                        time.sleep(0.15)
                    return self._send(200, {"choices": [{"message": {"role": "assistant", "content": fake.content}}]})
                finally:
                    fake.active -= 1

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.oauth_url, self.api_url = base + "/api/v2/oauth", base + "/api/v1"

    def client(self, timeout=5) -> GigaChatClient:
        return GigaChatClient(AUTH_KEY, "GigaChat", api_url=self.api_url, oauth_url=self.oauth_url,
                              timeout=timeout, cafile=None)

    def stop(self):
        self.srv.shutdown()


def llm_event(name, etype, quote, **kw):
    return {"company_name": name, "company_type": "ООО", "role": "subject", "location": None, "inn": None,
            "event_type": etype, "event_date": None, "amount": None, "quote": quote, "confidence": 0.9,
            "negated": False, "hedged": False, **kw}


class GigaChatClientTest(unittest.TestCase):
    def setUp(self):
        self.g = FakeGigaChat()
        self.addCleanup(self.g.stop)
        self.cat = {"BRANCH_OPENING": "Открытие"}

    def test_token_cached_and_bearer_used(self):
        c = self.g.client()
        self.assertEqual(c.extract("t", "", self.cat), [])
        self.assertEqual(c.extract("t2", "", self.cat), [])
        self.assertEqual((self.g.oauth_calls, self.g.chat_calls, self.g.tokens_seen), (1, 2, ["tok-1", "tok-1"]))

    def test_401_refreshes_token_once(self):
        self.g.mode = "401once"
        self.assertEqual(self.g.client().extract("t", "", self.cat), [])
        self.assertEqual((self.g.oauth_calls, self.g.tokens_seen), (2, ["tok-1", "tok-2"]))

    def test_429_sets_cooldown(self):
        self.g.mode = "429"
        c = self.g.client()
        with self.assertRaises(LLMError) as e:
            c.extract("t", "", self.cat)
        self.assertEqual(e.exception.code, "http_429")
        with self.assertRaises(LLMError) as e:  # пауза по Retry-After: на сервер не ходим
            c.extract("t", "", self.cat)
        self.assertEqual((e.exception.code, self.g.chat_calls), ("rate_limited", 1))

    def test_timeout_and_unavailable_codes(self):
        self.g.mode = "slow"
        with self.assertRaises(LLMError) as e:
            self.g.client(timeout=0.2).extract("t", "", self.cat)
        self.assertEqual(e.exception.code, "timeout")
        self.g.mode = "down"
        with self.assertRaises(LLMError) as e:
            self.g.client().extract("t", "", self.cat)
        self.assertEqual(e.exception.code, "http_error")

    def test_bad_json_retried_once(self):
        self.g.content = "не JSON"
        with self.assertRaises(LLMError) as e:
            self.g.client().extract("t", "", self.cat)
        self.assertEqual((e.exception.code, self.g.chat_calls), ("bad_json", 2))

    def test_one_concurrent_cloud_request(self):
        self.g.mode = "concurrency"
        c = self.g.client()
        threads = [threading.Thread(target=c.extract, args=(f"t{i}", "", self.cat)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((self.g.chat_calls, self.g.max_active), (4, 1))

    def test_provider_selection(self):
        import os
        env = {k: os.environ.pop(k) for k in ("LLM_BASE_URL", "LLM_MODEL", "GIGACHAT_AUTH_KEY", "LLM_PROVIDER")
               if k in os.environ}
        self.addCleanup(os.environ.update, env)
        self.assertIsNone(from_env("auto"))
        os.environ["GIGACHAT_AUTH_KEY"] = AUTH_KEY
        self.addCleanup(os.environ.pop, "GIGACHAT_AUTH_KEY", None)
        self.assertEqual(from_env("auto").provider, "gigachat")
        os.environ.update(LLM_BASE_URL="http://localhost:11434/v1", LLM_MODEL="qwen")
        self.addCleanup(os.environ.pop, "LLM_BASE_URL", None)
        self.addCleanup(os.environ.pop, "LLM_MODEL", None)
        self.assertEqual(from_env("auto").provider, "local")  # совместимость: LLM_BASE_URL важнее
        self.assertEqual(from_env("gigachat").provider, "gigachat")
        self.assertIsNone(from_env("none"))
        self.assertNotIn(AUTH_KEY, repr(from_env("gigachat")))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "d.db"
        self.store = Store(self.db)
        registry.load(self.store, FIX / "msp_demo.csv")
        self.out = []
        self.ctx = Context(store=self.store, notifiers=[self.out.append])
        self.diag = Diagnostics(self.store, self.ctx.catalog)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ingest(self, title, text="", source="manual", source_type="news"):
        doc = Document(source=source, source_type=source_type, title=title, text=text)
        self.store.add_raw(doc)
        Scheduler(self.ctx).run_cycle(collect=False)
        return doc

    def counts(self, f=None):
        c = self.diag.counts(f or Filters())
        return ({x["reason"]: x["count"] for x in c["document"]["reasons"]},
                {x["reason"]: x["count"] for x in c["event"]["reasons"]}, c)

    def assert_counts_match_lists(self, f: Filters):
        """Число у каждой причины = число записей в постраничном списке по клику (те же фильтры)."""
        c = self.diag.counts(f)
        for level in ("document", "event"):
            for x in c[level]["reasons"]:
                got, page = [], 1
                while True:
                    lst = self.diag.list(level, f, x["reason"], page, 7)
                    got += lst["items"]
                    if page >= lst["pages"]:
                        break
                    page += 1
                self.assertEqual((x["reason"], len(got), lst["total"]), (x["reason"], x["count"], x["count"]))
                self.assertEqual(len({g["id"] for g in got}), x["count"])


class EndToEndTest(Base):
    def test_manual_tax_news_awaits_confirmation(self):
        doc = self.ingest(ECOPACK_TAX)  # ручной ввод: доверие 0,50 < порога 0,60
        docs, events, _ = self.counts()
        self.assertEqual(events, {"awaiting_confirmation": 1})
        self.assertEqual(docs, {"doc_no_signal": 1})
        item = self.diag.list("event", Filters(), "awaiting_confirmation")["items"][0]
        card = self.diag.event_card(item["id"])
        self.assertEqual((card["reason_label"], card["stage"], card["company"]["name"], card["raw_id"]),
                         ("Ждёт подтверждения", "validator", "ООО «ЭкоПак»", doc.id))
        self.assertIn("0,50 при пороге 0,60", card["explanation"])
        self.assertTrue(card["quote_found"])
        self.assertEqual(self.out, [])  # сигнала нет

    def test_two_events_one_document(self):
        g = FakeGigaChat()
        self.addCleanup(g.stop)
        title = "ООО «ЭкоПак» открыло новый цех в Твери и подписало соглашение о поставках"
        g.content = json.dumps({"relevant": True, "events": [
            llm_event("ЭкоПак", "BRANCH_OPENING", "ООО «ЭкоПак» открыло новый цех в Твери"),
            llm_event("ЭкоПак", "NEW_CONTRACT", "ЭкоПак подписал контракт на 5 млрд рублей с Китаем"),  # нет в тексте
        ]}, ensure_ascii=False)
        self.ctx.llm = g.client()
        doc = self.ingest(title, source="interfax")
        docs, events, c = self.counts()
        self.assertEqual(docs, {"doc_signal": 1})  # документ один, не удваивается
        self.assertEqual(c["document"]["total"], 1)
        self.assertEqual(events, {"signal": 1, "quote_not_found": 1})
        card = self.diag.document_card(doc.id)
        self.assertEqual((card["parser_used"], card["outcome_code"]), ("gigachat", "events"))
        self.assertEqual(sorted(e["reason"] for e in card["events"]), ["quote_not_found", "signal"])
        self.assertEqual({e["parser_label"] for e in card["events"]}, {"GigaChat"})

    def test_gigachat_down_rules_find_risk(self):
        g = FakeGigaChat()
        self.addCleanup(g.stop)
        g.mode = "down"
        self.ctx.llm = g.client()
        doc = self.ingest("ФНС заблокировала расчётные счета ООО «ЭкоПак» из-за недоимки", source="interfax")
        self.assertEqual([r["event"]["polarity"] for r in self.out], ["risk"])  # риск в ленте
        self.assertEqual(active_signal_counts(self.store)["risk"], 1)
        docs, events, _ = self.counts()
        self.assertEqual((docs.get("doc_signal"), docs.get("llm_fallback"), events), (1, 1, {"signal": 1}))
        card = self.diag.document_card(doc.id)
        self.assertEqual((card["parser_used"], card["llm_error"], card["warning"]),
                         ("rules", "http_error", "Модель упала, спасли правила"))
        self.assertEqual(card["events"][0]["parser_label"], "правила")
        self.assertEqual(self.diag.list("document", Filters(), "llm_fallback")["items"][0]["id"], doc.id)

    def test_three_parser_outcomes(self):
        g = FakeGigaChat()
        self.addCleanup(g.stop)
        self.ctx.llm = g.client()
        self.ctx.settings["llm"]["screen_background_news"] = False
        empty = self.ingest("Синоптики пообещали снегопад", source="tass")  # модель: пустой список
        g.mode = "down"
        rescued = self.ingest("ООО «ЭкоПак» открыло новый цех в Твери", source="tass")
        nothing = self.ingest("Курс рубля к юаню почти не изменился", source="tass")
        got = {r["id"]: (r["outcome_code"], r["parser_used"]) for r in self.store.rows("SELECT * FROM raw_news")}
        self.assertEqual(got[empty.id], ("no_events", "gigachat"))
        self.assertEqual(got[rescued.id], ("llm_failed_rules_events", "rules"))
        self.assertEqual(got[nothing.id], ("llm_failed_no_events", "rules"))
        docs, _, _ = self.counts()
        self.assertEqual((docs["no_events"], docs["llm_failed_no_events"], docs["llm_fallback"]), (1, 1, 1))

    def test_old_risk_counted_beyond_300_records(self):
        ins = self.store.insert
        ins("company_events", {"id": "ce_old_risk", "inn": "6950123457", "event_type": "TAX_PROBLEM",
                                "status": "validated", "is_valid": 1, "source": "fns", "created_at": "2026-01-01"})
        ins("triggers", {"id": "tr_old", "event_id": "ce_old_risk", "inn": "6950123457", "event_type": "TAX_PROBLEM",
                         "trigger": "Риск", "kind": "risk", "created_at": "2026-01-01T00:00:00"})
        for i in range(305):
            ins("company_events", {"id": f"ce_{i}", "inn": "6950123457", "event_type": "NEW_CONTRACT",
                                   "status": "validated", "is_valid": 1, "source": "zakupki"})
            ins("triggers", {"id": f"tr_{i}", "event_id": f"ce_{i}", "inn": "6950123457", "event_type": "NEW_CONTRACT",
                             "trigger": "Депозит", "kind": "product", "created_at": f"2026-12-04T{i // 60:02d}:{i % 60:02d}:00"})
        recent = api.list_records(self.store, self.ctx.catalog, 300)
        self.assertNotIn("ce_old_risk", {r["event"]["id"] for r in recent})  # старше последних 300 записей
        self.assertEqual(active_signal_counts(self.store), {"risk": 1, "sales": 305})
        self.assertEqual(api.stats(self.store, self.ctx.catalog, {})["active_signals"]["risk"], 1)

    def test_counts_equal_lists_with_filters(self):
        self.ctx.sources = [DemoSource("demo", FIX / "demo_feed.jsonl", batch=3)]
        sched = Scheduler(self.ctx)
        while True:
            sched.run_cycle()
            if not self.ctx.sources[0].remaining(self.store):
                break
        self.ingest(ECOPACK_TAX)
        self.ingest("Синоптики пообещали снегопад")
        _, events, c = self.counts()
        for code in ("signal", "awaiting_confirmation", "duplicate", "retracted", "company_unknown"):
            self.assertIn(code, events)
        self.assertTrue(set(events) <= set(EVENT_REASONS))
        self.assertTrue(set(self.counts()[0]) <= set(DOC_REASONS) | set(DOC_FLAGS))
        for f in (Filters(), Filters(risk_only=True), Filters(source="rbc"), Filters(stage="validator"),
                  Filters(stage="parser"), Filters(event_type="BRANCH_OPENING"),
                  Filters(date_from="2026-12-01", date_to="2026-12-02"), Filters(source="egrul", risk_only=True)):
            self.assert_counts_match_lists(f)
        risk = self.counts(Filters(risk_only=True))[1]
        self.assertTrue(risk and all(self.ctx.catalog.polarity(r["event_type"]) == "risk"
                                     for x in risk for r in self.diag.list("event", Filters(risk_only=True), x, 1, 100)["items"]))

    def test_duplicate_and_retraction_link_to_origin(self):
        self.ingest("ООО «ЭкоПак» подписало контракт № 125 о поставках упаковки", source="rbc")
        self.ingest("ООО «ЭкоПак» подписало контракт № 125 о поставках упаковки для сетей", source="ria")
        dup = self.diag.list("event", Filters(), "duplicate")["items"][0]
        card = self.diag.event_card(dup["id"])
        self.assertEqual(card["related"]["source"], "rbc")
        self.ingest("ООО «ЭкоПак» опровергло сообщения о подписании контракта № 125", source="tass")
        _, events, _ = self.counts()
        self.assertEqual((events.get("retracted"), events.get("denied")), (1, 1))
        ret = self.diag.event_card(self.diag.list("event", Filters(), "retracted")["items"][0]["id"])
        self.assertEqual(ret["related"]["source"], "tass")  # переход к опровержению

    def test_rule_not_matched_and_blocked_show_rule_and_condition(self):
        self.ingest("ООО «ЭкоПак» в стадии ликвидации", source="fns", source_type="registry")
        self.ingest("ООО «ЭкоПак» открыло новый цех в Твери", source="egrul", source_type="registry")
        item = self.diag.list("event", Filters(), "offers_blocked")["items"][0]
        text = self.diag.event_card(item["id"])["explanation"]
        self.assertIn("P-BRANCH-CREDIT", text)
        self.assertIn("ликвидации", text)

    def test_reprocess_restores_reason_codes(self):
        self.ingest(ECOPACK_TAX)
        self.store._x("UPDATE company_events SET reason_code=NULL, reason_detail=NULL")  # как у старой версии
        self.assertEqual(self.counts()[1], {"legacy_unknown": 1})
        self.assertEqual(self.store.reprocess(), 1)
        Scheduler(self.ctx).run_cycle(collect=False)
        self.assertEqual(self.counts()[1], {"awaiting_confirmation": 1})

    def test_secrets_not_in_db_logs_or_api(self):
        g = FakeGigaChat()
        self.addCleanup(g.stop)
        g.mode = "401once"
        self.ctx.llm = g.client()
        with self.assertLogs("engine", level="DEBUG") as logs:
            logging.getLogger("engine").debug("старт")
            self.ingest("Синоптики пообещали снегопад", source="tass")
            g.mode = "down"
            self.ingest("Курс рубля почти не изменился", source="tass")
        dump = "\n".join(self.store.db.iterdump())
        payload = json.dumps([self.counts()[2], api.stats(self.store, self.ctx.catalog, {}),
                              [self.diag.document_card(r["id"]) for r in self.store.rows("SELECT id FROM raw_news")]],
                             ensure_ascii=False)
        for secret in (AUTH_KEY, "tok-1", "tok-2"):
            for where, text in (("БД", dump), ("логи", "\n".join(logs.output)), ("API", payload)):
                self.assertNotIn(secret, text, f"{secret} попал в {where}")


class LegacyMigrationTest(unittest.TestCase):
    def test_old_db_upgraded_without_reset(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "old.db"
        con = sqlite3.connect(path)  # схема предыдущей версии: без кодов причин
        con.executescript("""
            CREATE TABLE raw_news (id TEXT PRIMARY KEY, source TEXT, source_type TEXT, url TEXT, title TEXT, text TEXT,
                published_at TEXT, meta TEXT, status TEXT DEFAULT 'new', n_events INTEGER, note TEXT,
                fetched_at TEXT DEFAULT CURRENT_TIMESTAMP, processed_at TEXT);
            CREATE TABLE company_events (id TEXT PRIMARY KEY, raw_id TEXT, parent_id TEXT, company_name TEXT,
                company_type TEXT, role TEXT, location TEXT, inn TEXT, alt_names TEXT, event_type TEXT, event_date TEXT,
                amount REAL, ref TEXT, okved_targets TEXT, quote TEXT, confidence REAL, parser TEXT,
                negated INTEGER DEFAULT 0, hedged INTEGER DEFAULT 0, source TEXT, source_type TEXT, url TEXT, title TEXT,
                status TEXT DEFAULT 'pending', map_reason TEXT, is_valid INTEGER, validation_reason TEXT,
                awaiting INTEGER DEFAULT 0, sources TEXT, ruled_at TEXT, rules_note TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
            INSERT INTO raw_news (id, source, title, status, n_events, note) VALUES
                ('r1','rbc','Старая новость без событий','processed',0,'нерелевантно'),
                ('r2','rbc','Старая новость с событием','processed',1,NULL);
            INSERT INTO company_events (id, raw_id, event_type, status, map_reason) VALUES
                ('e1','r2','BRANCH_OPENING','not_found','«Х»: в ЕГРЮЛ нет действующей компании');
        """)
        con.commit()
        con.close()
        store = Store(path)
        self.addCleanup(store.close)
        cols = {r["name"] for r in store.rows("PRAGMA table_info(company_events)")}
        self.assertTrue({"reason_code", "reason_detail", "related_event_id"} <= cols)
        diag = Diagnostics(store)
        c = diag.counts(Filters())
        self.assertEqual({x["reason"]: x["count"] for x in c["document"]["reasons"]},
                         {"no_events_legacy": 1, "doc_no_signal": 1})
        self.assertEqual({x["reason"]: x["count"] for x in c["event"]["reasons"]}, {"legacy_unknown": 1})
        self.assertEqual(diag.event_card("e1")["explanation"], "Причина не сохранена (запись старой версии)")


if __name__ == "__main__":
    unittest.main()

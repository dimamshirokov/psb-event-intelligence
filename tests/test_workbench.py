"""Regression coverage for workbench persistence, role boundaries and evidence-based urgency."""
import json
import os
import socket
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from engine.__main__ import make_context
from engine.models import Document
from engine.notify import Broker
from engine.scheduler import Scheduler
from engine.server import serve
from engine.sources.workbench import PublicReader, feed_docs, public_addresses
from engine.workbench_admin import active_search_tasks, normalize_strategy, strategy_progress
from engine.workbench_manager import priority_key, urgency


class Workbench(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"PSB_ADMIN_TOKEN": "unit-admin", "PSB_MANAGER_TOKEN": "unit-manager",
                                          "TAVILY_API_KEY": "", "SEARCH_PROVIDER": "tavily"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.ctx = make_context(Path(self.temp.name) / "test.db", console=False, online=False, llm=False)
        self.addCleanup(self.ctx.store.close)
        self.scheduler = Scheduler(self.ctx)
        self.httpd = serve(self.scheduler, Broker(), "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)

    def api(self, route, body=None, admin=False, manager=False):
        headers = {"Connection": "close"}
        if admin:
            headers["X-PSB-Admin-Token"] = "unit-admin"
        if manager:
            headers["X-PSB-Manager-Token"] = "unit-manager"
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(f"http://127.0.0.1:{self.httpd.server_port}/api/{route}",
                          data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def source(self):
        return {"name": "new_feed", "label": "Новая лента", "kind": "rss", "url": "https://example.com/feed"}

    def test_source_persistence_idempotency_and_preview_does_not_ingest(self):
        cfg = self.source()
        endpoint = "admin/sources/save"
        self.assertEqual(self.api(endpoint, cfg, manager=True)[0], 403)
        self.assertEqual(self.api(endpoint, cfg | {"state": "active"}, admin=True)[0], 409)
        self.assertEqual(self.api(endpoint, cfg, admin=True)[1]["state"], "draft")
        doc = Document(cfg["name"], "news", "Новый завод", "Открытие цеха", "https://example.com/a", "2026-12-01")
        with patch("engine.workbench_admin.PublicSource.inspect", return_value=("rss", 200, [doc])):
            self.assertTrue(self.api("admin/sources/test", cfg, admin=True)[1]["verified"])
        self.assertEqual(self.ctx.store.rows("SELECT id FROM raw_news"), [])
        active = self.api(endpoint, cfg | {"state": "active", "version": 1}, admin=True)[1]
        self.assertEqual(active["version"], 2)
        first = self.api("admin/sources/run", {"name": cfg["name"]}, admin=True)[1]
        again = self.api("admin/sources/run", {"name": cfg["name"]}, admin=True)[1]
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(self.api(endpoint, active | {"state": "paused"}, admin=True)[0], 200)
        source = self.api("admin/sources/new_feed", admin=True)[1]
        self.assertEqual(source["state"], "paused")
        self.assertEqual(source["jobs"][0]["state"], "cancelled")
        self.assertEqual(self.api(endpoint, active | {"state": "archived"}, admin=True)[0], 409)

    def test_private_feed_and_strategy_validation(self):
        cfg = self.source()
        self.assertEqual(self.api("admin/sources/test", cfg | {"url": "http://127.0.0.1/feed"}, admin=True)[0], 400)
        self.assertEqual(self.api("admin/sources/save", cfg | {"url": "https://example.com/feed?token=redacted"}, admin=True)[0], 400)
        self.assertEqual(self.api("admin/strategies/save", {"name":"some_query", "query":"{company.__class__}",
                              "domains": ["example.com"]}, admin=True)[0], 400)
        placement = {"name":"test_query", "query":"{region} новый завод", "parameters":{"region":"Татарстан"},
                     "domains":["example.com","example.org"],"exclude_domains":["example.org"],"quota":1}
        self.assertEqual(normalize_strategy(placement)["include_domains"],["example.com"])
        self.assertEqual(self.api("admin/strategies/preview",placement,admin=True)[0],422)
        self.assertEqual(self.api("admin/strategies/save",placement | {"state":"active"},admin=True)[0],200)
        tasks = active_search_tasks(self.ctx.store,"2026-12-05")
        self.assertEqual(tasks[0]["query"],"Татарстан новый завод")
        strategy_progress(self.ctx.store,tasks[0],"2026-12-05",requested=True,credits=1)
        self.assertFalse(active_search_tasks(self.ctx.store,"2026-12-05"))

    def test_manager_task_idempotency(self):
        self.ctx.store.insert("triggers", {"id":"trigger-example","inn":"9701083410","kind":"product","trigger":"Лизинг"})
        body = {"recommendation_id":"9701083410:product:Лизинг","state":"in_progress","note":"Перезвонить"}
        self.assertEqual(self.api("manager/tasks",body,admin=True)[0],403)
        code, first = self.api("manager/tasks",body,manager=True)
        self.assertEqual(code,200)
        self.assertEqual(self.api("manager/tasks",body,manager=True)[1]["version"],first["version"])
        self.assertEqual(self.api("manager/tasks",body|{"state":"closed","note":""},manager=True)[0],400)
        self.assertEqual(self.api("manager/tasks",body|{"state":"contacted"},manager=True)[0],409)
        self.assertEqual(self.ctx.store.rows("SELECT COUNT(*) n FROM workbench_audit WHERE action='task'")[0]["n"],1)
        self.assertEqual(self.ctx.store.rows("SELECT status FROM triggers")[0]["status"],"active")

    def test_existing_stage_telemetry_and_rule_preview(self):
        self.ctx.store.insert("workbench_stage_runs", {"stage":"parser", "processed":2, "latency_ms":73})
        status, snap = self.api("admin/snapshot", admin=True)
        self.assertEqual(status, 200)
        self.assertEqual(snap["stages"]["parser"]["p50"], 73)
        rules = (Path(__file__).resolve().parents[1] / "config/rules.yaml").read_text()
        status, data = self.api("admin/rules/validate", {"yaml":rules}, admin=True)
        self.assertEqual(status, 200)
        self.assertEqual(data["affected"], 0)

    def test_read_only_default_for_manager(self):
        with patch.dict(os.environ, {"PSB_MANAGER_TOKEN": ""}):
            code, data = self.api("manager/opportunities")
            self.assertEqual(code,200)
            self.assertTrue(data["read_only"])
            self.assertEqual(self.api("manager/tasks", {"state":"in_progress"})[0],403)
        self.assertEqual(self.api("admin/snapshot")[0],403)


class ContactUrgency(unittest.TestCase):
    def setUp(self):
        self.policy = {"now_days":14,"recent_days":30,"version":"test"}
        self.today = date(2026,12,5)
        self.fact = {"is_valid":1,"is_msp":1,"company_status":"active","trigger_status":"active","kind":"product",
                     "assertion":"fact","url":"https://example.com/a","quote":"Проект подтверждён; срок оплаты: до 19.12.2026",
                     "event_date":"2026-12-01","trigger":"Кредит на развитие бизнеса","event_id":"ev1"}

    def decide(self, **fields):
        return urgency(self.fact|fields,self.today,self.policy)["contact_priority"]

    def test_contact_boundaries(self):
        self.assertEqual(self.decide(), "NOW")
        self.assertEqual(self.decide(quote="срок оплаты до 20.12.2026"), "FUTURE")
        self.assertEqual(self.decide(quote="срок оплаты до 04.12.2026"), "CLARIFY")
        self.assertEqual(self.decide(quote="Завод открыл цех", attributes='{"deadline":"2026-12-19"}'), "CLARIFY")
        self.assertEqual(self.decide(quote="Завод открыл цех", is_msp=0), "WATCH")
        self.assertEqual(self.decide(assertion="cancelled"), "RETRACTED")
        self.assertEqual(self.decide(task_state="closed"), "CLOSED")
        self.assertEqual(self.decide(kind="risk"), "REVIEW_RISK")
        self.assertEqual(urgency(self.fact,self.today,self.policy,critical_risk=True)["contact_priority"],"REVIEW_RISK")
        self.assertEqual(urgency(self.fact,date(2027,1,1),self.policy)["contact_priority"],"CLARIFY")

    def test_same_score_uses_stable_id(self):
        decision = urgency(self.fact, self.today, self.policy)
        one = decision | {"id":"a","priority_score":40,"updated_at":"2026-12-04"}
        two = one | {"id":"b"}
        self.assertLess(priority_key(one),priority_key(two))


class PublicNetwork(unittest.TestCase):
    def test_dns_rejects_mixed_public_and_private(self):
        records = [(socket.AF_INET,socket.SOCK_STREAM,6,"",(ip,443)) for ip in ("93.184.216.34","10.1.2.3")]
        with patch("engine.sources.workbench.socket.getaddrinfo",return_value=records):
            with self.assertRaisesRegex(ValueError,"запрещённый"):
                public_addresses("example.com",443)

    def test_redirect_is_rechecked_before_network_request(self):
        class Redirect:
            status = 302

            def getheader(self, name):
                return "https://other.example.org/feed" if name == "Location" else None

        class Connection:
            def close(self):
                pass

        reader = PublicReader({"example.com"})
        with patch("engine.sources.workbench.public_addresses",return_value=["93.184.216.34"]), \
             patch.object(reader,"request",return_value=(Connection(),Redirect())) as request:
            with self.assertRaisesRegex(ValueError,"пределы"):
                reader.read("https://example.com/feed",robots=False)
            request.assert_called_once()

    def test_atom_and_entity_limits(self):
        xml = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Test</title><link href="https://example.com/a"/><updated>2026-12-05T00:00:00Z</updated><summary>Test text</summary></entry></feed>'
        self.assertEqual(feed_docs(xml,"test")[0].text,"Test text")
        with self.assertRaisesRegex(ValueError,"DTD"):
            feed_docs(b'<!DOCTYPE rss><rss/>',"test")


if __name__ == "__main__":
    unittest.main()

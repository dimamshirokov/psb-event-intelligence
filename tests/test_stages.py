"""Тесты стадий Scheduler: переходы статусов, цитата, противоречия, YAML-правила, ранжировщик, LLM-клиент."""
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))

from engine import registry  # noqa: E402
from engine.llm import LLMClient, LLMError, validate  # noqa: E402
from engine.models import Document  # noqa: E402
from engine.scheduler import Scheduler  # noqa: E402
from engine.sources import DemoSource  # noqa: E402
from engine.stages import Context, collector, mapper, parser, ranker, rules, validator  # noqa: E402
from engine.stages.rules import Rules  # noqa: E402
from engine.stages.validator import quote_found  # noqa: E402
from engine.store import Store  # noqa: E402

ECOPACK = "ООО «ЭкоПак» открыло новый цех в Твери"


class FakeSource:
    name = "fake"

    def __init__(self, docs):
        self.docs = docs

    def fetch(self, store):
        return self.docs


class StageBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "s.db")
        registry.load(self.store, FIX / "msp_demo.csv")
        self.out = []
        self.ctx = Context(store=self.store, notifiers=[self.out.append])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add(self, title, text="", source="rbc", source_type="news", **meta):
        doc = Document(source=source, source_type=source_type, title=title, text=text, meta=meta)
        self.store.add_raw(doc)
        return doc

    def status(self, table, **where):
        cond = " AND ".join(f"{k}=?" for k in where) or "1=1"
        return self.store.rows(f"SELECT * FROM {table} WHERE {cond}", tuple(where.values()))

    def run_all(self):
        return Scheduler(self.ctx).run_cycle(collect=False)


class CollectorParserTest(StageBase):
    def test_collector_writes_raw_new_once(self):
        src = FakeSource([Document(source="rbc", source_type="news", title=ECOPACK)])
        self.assertEqual(collector.run(self.ctx, sources=[src]), 1)
        self.assertEqual(collector.run(self.ctx, sources=[src]), 0)  # тот же документ — дубль
        self.assertEqual([r["status"] for r in self.status("raw_news")], ["new"])

    def test_parser_rules_status_transition(self):
        self.add(ECOPACK)
        self.add("Синоптики пообещали снегопад в Москве")
        self.assertEqual(parser.run(self.ctx), 2)
        raw = {r["title"]: r for r in self.status("raw_news")}
        self.assertEqual({r["status"] for r in raw.values()}, {"processed"})
        irrelevant = raw["Синоптики пообещали снегопад в Москве"]
        self.assertEqual((irrelevant["outcome_code"], irrelevant["parser_used"]), ("no_events", "rules"))
        ev = self.status("company_events")[0]
        self.assertEqual((ev["status"], ev["event_type"], ev["company_name"], ev["company_type"], ev["parser"]),
                         ("pending", "BRANCH_OPENING", "ЭкоПак", "ООО", "rules"))
        self.assertTrue(quote_found(ev["quote"], ECOPACK))

    def test_parser_role_object_for_defendant(self):
        self.add("«Бытовая электроника» подала иск к «М.Видео» на 887 млн рублей")
        parser.run(self.ctx)
        ev = [e for e in self.status("company_events") if e["event_type"] == "COURT_CLAIM"][0]
        self.assertEqual((ev["company_name"], ev["role"]), ("М.Видео", "object"))

    def test_structured_source_without_llm(self):
        self.add("Победа в закупке: ООО «ЭкоПак»", "Поставщик ООО «ЭкоПак», ИНН 6950123457.", source="zakupki",
                 source_type="procurement", event_type="TENDER_WIN", inn="6950123457", company="ООО «ЭкоПак»", ref="1")
        self.ctx.llm = BrokenLLM()  # структурный источник не должен идти в LLM
        parser.run(self.ctx)
        ev = self.status("company_events")[0]
        self.assertEqual((ev["parser"], ev["inn"], ev["event_type"]), ("structured", "6950123457", "TENDER_WIN"))

    def test_llm_path_and_cache(self):
        llm = FakeLLM([{"company_name": "ЭкоПак", "company_type": "ООО", "role": "subject", "location": "Тверь",
                        "inn": None, "event_type": "BRANCH_OPENING", "event_date": "2026-12-04", "amount": None,
                        "quote": "ООО «ЭкоПак» открыло новый цех в Твери", "confidence": 0.9,
                        "negated": False, "hedged": False}])
        self.ctx.llm = llm
        self.add(ECOPACK)
        parser.run(self.ctx)
        ev = self.status("company_events")[0]
        self.assertEqual((ev["parser"], ev["location"], ev["confidence"]), ("llm", "Тверь", 0.9))
        self.store.update("raw_news", ev["raw_id"], status="new")  # повторный разбор — из кэша
        parser.run(self.ctx)
        self.assertEqual(llm.calls, 1)

    def test_llm_failure_falls_back_to_rules(self):
        self.ctx.llm = BrokenLLM()
        self.add(ECOPACK)
        parser.run(self.ctx)
        ev = self.status("company_events")[0]
        self.assertEqual(ev["parser"], "rules")
        raw = self.status("raw_news")[0]
        self.assertEqual((raw["outcome_code"], raw["parser_used"]), ("llm_failed_rules_events", "rules"))


class MapperValidatorTest(StageBase):
    def test_mapper_mapped_and_not_found(self):
        self.add(ECOPACK)
        self.add("ООО «Неизвестная Компания» открыло магазин")
        parser.run(self.ctx)
        mapper.run(self.ctx)
        st = {e["company_name"]: (e["status"], e["inn"]) for e in self.status("company_events")}
        self.assertEqual(st["ЭкоПак"][0], "mapped")
        self.assertTrue(st["ЭкоПак"][1])
        self.assertEqual(st["Неизвестная Компания"], ("not_found", None))

    def test_validator_ok(self):
        self.add(ECOPACK)
        for stage in (parser, mapper, validator):
            stage.run(self.ctx)
        ev = self.status("company_events")[0]
        self.assertEqual((ev["status"], ev["is_valid"]), ("validated", 1))
        for part in ("Компания существует", "Компания действующая", "Цитата найдена"):
            self.assertIn(part, ev["validation_reason"])

    def test_quote_must_be_in_source(self):
        self.add(ECOPACK)
        parser.run(self.ctx)
        ev = self.status("company_events")[0]
        self.store.update("company_events", ev["id"], quote="ЭкоПак получил кредит на 1 млрд рублей")
        mapper.run(self.ctx)
        validator.run(self.ctx)
        ev = self.status("company_events")[0]
        self.assertEqual((ev["status"], ev["is_valid"]), ("validated", 0))
        self.assertIn("Цитата не найдена", ev["validation_reason"])

    def test_liquidated_company_invalid(self):
        c = self.store.companies_by_norm("экопак")[0]
        c["status"] = "liquidated"
        self.store.upsert_companies([c])
        self.add(ECOPACK)
        self.run_all()
        ev = self.status("company_events")[0]
        self.assertEqual(ev["is_valid"], 0)
        self.assertIn("прекращена", ev["validation_reason"])

    def test_contradiction_retracts_triggers(self):
        self.add("ООО «ЭкоПак» подписало контракт о поставках упаковки", source="rbc")
        self.run_all()
        self.assertEqual([r["record_type"] for r in self.out], ["signal"])
        self.add("ООО «ЭкоПак» опровергло сообщения о подписании контракта", source="ria")
        self.run_all()
        self.assertEqual([r["record_type"] for r in self.out], ["signal", "retraction"])
        self.assertEqual({t["status"] for t in self.status("triggers")}, {"retracted"})

    def test_duplicate_from_second_source(self):
        self.add(ECOPACK, source="rbc")
        self.add("ЭкоПак: ООО «ЭкоПак» открыло новый цех в Твери", source="ria")
        self.run_all()
        evs = self.status("company_events")
        self.assertEqual(sorted(e["is_valid"] for e in evs), [0, 1])
        dup = [e for e in evs if not e["is_valid"]][0]
        self.assertIn("Дубль", dup["validation_reason"])
        base = [e for e in evs if e["is_valid"]][0]
        self.assertEqual({s["source"] for s in json.loads(base["sources"])}, {"rbc", "ria"})


class RulesRankerTest(StageBase):
    def test_yaml_simple_mapping(self):
        r = Rules()
        self.assertEqual(r.triggers["TENDER_WIN"], ["Банковская гарантия исполнения контракта"])
        self.assertIn("Риск: ликвидация компании", r.risk)

    def test_rules_write_triggers_with_conditions(self):
        self.add(ECOPACK)  # ОКВЭД ЭкоПак — производство, эквайринг (розница/общепит) не положен
        self.run_all()
        trs = self.status("triggers")
        self.assertEqual([t["trigger"] for t in trs], ["Кредит на развитие бизнеса"])
        t = trs[0]
        self.assertEqual((t["event_type"], t["rule_source"], t["kind"]), ("BRANCH_OPENING", "rules.yaml", "product"))
        self.assertTrue(t["inn"] and t["event_date"] and t["explanation"])

    def test_risk_blocks_products(self):
        self.add("ФНС заблокировала расчётные счета ООО «ЭкоПак» из-за недоимки", source="fns", source_type="registry")
        self.run_all()
        self.add(ECOPACK, source="egrul", source_type="registry")
        self.run_all()
        kinds = [t["kind"] for t in self.status("triggers")]
        self.assertEqual(kinds, ["risk"])
        ev = [e for e in self.status("company_events") if e["event_type"] == "BRANCH_OPENING"][0]
        self.assertIn("Офферы не выданы", ev["rules_note"])

    def test_ranker_scores_and_ranks(self):
        self.assertGreater(ranker.score(0.97, 50e6, "2026-12-04", "среднее"),
                           ranker.score(0.6, None, "2026-01-01", "микро"))
        self.add(ECOPACK, source="egrul", source_type="registry")
        self.add("По сообщению РБК, ООО «Пекарня Колосок» открыла пекарню", source="rbc")
        self.run_all()
        trs = sorted(self.status("triggers"), key=lambda t: t["rank"])
        self.assertTrue(all(t["score"] is not None for t in trs))
        self.assertEqual([t["rank"] for t in trs], list(range(1, len(trs) + 1)))
        self.assertGreaterEqual(trs[0]["score"], trs[-1]["score"])
        self.assertIsNotNone(self.out[0]["triggers"][0]["rank"])  # запись уходит в поток уже с рангом


class SchedulerTest(StageBase):
    def test_full_cycle_on_fixtures(self):
        self.ctx.sources = [DemoSource("demo", FIX / "demo_feed.jsonl", batch=100)]
        counts = Scheduler(self.ctx).run_cycle()
        self.assertEqual(counts["collector"], 27)  # 28 документов, один — повтор
        self.assertEqual(self.store.status_counts("raw_news"), {"processed": 27})
        ce = self.store.status_counts("company_events")
        self.assertEqual(set(ce), {"validated", "not_found"})  # ничего не застряло в pending/mapped
        self.assertGreater(len(self.status("triggers")), 10)
        self.assertEqual(self.store.rows("SELECT COUNT(*) n FROM triggers WHERE rank IS NULL AND status='active'")[0]["n"], 0)

    def test_stage_failure_does_not_stop_others(self):
        sched = Scheduler(self.ctx)
        sched.jobs[1].run = lambda ctx, limit: 1 / 0  # parser падает
        self.add(ECOPACK)
        sched.run_cycle(collect=False)
        self.assertEqual(self.ctx.stats.get("parser_job_errors"), 1)


class FakeLLM:
    model = "fake"

    def __init__(self, events):
        self.events = events
        self.calls = 0

    def extract(self, title, text, catalog):
        self.calls += 1
        return self.events


class BrokenLLM:
    model = "broken"

    def extract(self, *a):
        raise LLMError("недоступна")


class LLMClientTest(unittest.TestCase):
    """OpenAI-совместимый /chat/completions на настоящем HTTP-сервере (локальном)."""

    def serve(self, replies):
        calls = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers.get("Authorization"), body))
                content = replies[min(len(calls), len(replies)) - 1]
                data = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}/v1", calls

    good = json.dumps({"relevant": True, "events": [{
        "company_name": "ЭкоПак", "company_type": "ООО", "role": "subject", "location": None, "inn": None,
        "event_type": "BRANCH_OPENING", "event_date": None, "amount": None, "quote": ECOPACK, "confidence": 0.8,
        "negated": False, "hedged": False}]}, ensure_ascii=False)

    def test_request_and_strict_schema(self):
        url, calls = self.serve([self.good])
        ev = LLMClient(url, "qwen", "secret").extract(ECOPACK, "", {"BRANCH_OPENING": "Открытие"})
        self.assertEqual(ev[0]["company_name"], "ЭкоПак")
        path, auth, body = calls[0]
        self.assertEqual((path, auth, body["model"], body["temperature"]), ("/v1/chat/completions", "Bearer secret", "qwen", 0))

    def test_retry_once_then_ok(self):
        url, calls = self.serve(["не JSON", "```json\n" + self.good + "\n```"])
        ev = LLMClient(url, "m").extract(ECOPACK, "", {"BRANCH_OPENING": "Открытие"})
        self.assertEqual((len(calls), ev[0]["event_type"]), (2, "BRANCH_OPENING"))

    def test_two_bad_answers_raise(self):
        url, calls = self.serve([json.dumps({"relevant": True, "events": [{"company_name": "X"}]})])
        with self.assertRaises(LLMError):
            LLMClient(url, "m").extract(ECOPACK, "", {"BRANCH_OPENING": "Открытие"})
        self.assertEqual(len(calls), 2)

    def test_validate_rejects_unknown_type_and_fixes_inn(self):
        e = json.loads(self.good)
        e["events"][0]["inn"] = "12ab"
        self.assertIsNone(validate(e, {"BRANCH_OPENING"})[0]["inn"])
        e["events"][0]["event_type"] = "MOON_LANDING"
        with self.assertRaises(LLMError):
            validate(e, {"BRANCH_OPENING"})


if __name__ == "__main__":
    unittest.main()

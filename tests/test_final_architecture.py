"""Регрессии и сценарии ТЗ PSB_Final_Architecture (раздел 40): маппинг структурных записей ЕИС,
маршрутизация LLM по провайдерам и телеметрия. Сеть заменена тестовыми серверами."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from engine import registry
from engine.llm import LLMError, LLMRouter, OpenAICompatibleClient, router_from_env
from engine.models import Document
from engine.resolve import name_variants
from engine.scheduler import Scheduler
from engine.stages import Context
from engine.store import Store

FIX = Path(__file__).parent / "fixtures"
ECOPACK_INN = "6920819673"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "f.db")
        registry.load(self.store, FIX / "msp_demo.csv")
        self.out = []
        self.ctx = Context(self.store, notifiers=[self.out.append])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def tender(self, supplier: str, inn: str = ECOPACK_INN, ref: str = "1") -> None:
        title = f"Победа в закупке: {supplier} — «Поставка упаковки»"
        text = f"Контракт № {ref}. Поставщик: {supplier}, ИНН {inn}. Цена контракта 2 000 000 руб."
        self.store.add_raw(Document(source="zakupki", source_type="procurement", title=title, text=text,
                                    meta={"event_type": "TENDER_WIN", "inn": inn, "company": supplier,
                                          "amount": 2_000_000, "ref": ref}))
        Scheduler(self.ctx).run_cycle(collect=False)

    def event(self):
        return self.store.rows("SELECT * FROM company_events ORDER BY rowid DESC LIMIT 1")[0]


class StructuredMappingTest(Base):
    """Регрессия 05.12.2026: 340 карточек ЕИС стали «тёзками», потому что полное наименование
    с сокращённым в скобках не совпадало с названием в реестре."""

    def test_full_name_with_short_form_in_parentheses(self):
        self.tender('ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ЭКОПАК" (ООО "ЭКОПАК")')
        e = self.event()
        self.assertEqual((e["status"], e["inn"]), ("validated", ECOPACK_INN))
        self.assertTrue(self.out)

    def test_generic_ip_label_does_not_block_official_inn(self):
        self.tender("Индивидуальный предприниматель", ref="2")
        self.assertEqual(self.event()["status"], "validated")

    def test_other_company_name_still_rejected(self):
        self.tender('ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ВЕКТОР" (ООО "ВЕКТОР")', ref="3")
        e = self.event()
        self.assertEqual((e["status"], e["reason_code"]), ("not_found", "company_ambiguous"))

    def test_name_variants(self):
        self.assertEqual(name_variants('ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "А" (ООО "АТП")'), {"а", "атп", "а атп"})


class FakeOpenAI:
    """OpenAI-совместимый сервер: mode ok | down | bad."""

    def __init__(self, content: str):
        self.content, self.mode, self.calls, self.auth = content, "ok", 0, []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.calls += 1
                fake.auth.append(self.headers.get("Authorization"))
                if fake.mode == "down":
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                content = "{не json" if fake.mode == "bad" else fake.content
                data = json.dumps({"choices": [{"message": {"content": content}}],
                                   "usage": {"prompt_tokens": 120, "completion_tokens": 30}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"

    def stop(self):
        self.srv.shutdown()


EMPTY = json.dumps({"relevant": False, "events": []})
CAT = {"BRANCH_OPENING": "Открытие"}


class RouterTest(unittest.TestCase):
    def server(self, content=EMPTY):
        s = FakeOpenAI(content)
        self.addCleanup(s.stop)
        return s

    def test_providers_only_from_env_no_invented_defaults(self):
        self.assertIsNone(router_from_env(env={}))
        env = {"QWEN_BASE_URL": "http://q/v1", "QWEN_MODEL": "qwen-id", "DEEPSEEK_BASE_URL": "http://d/v1",
               "DEEPSEEK_MODEL": "ds-id", "LLM_BASE_URL": "http://l/v1", "LLM_MODEL": "local"}
        r = router_from_env("extraction", env=env)
        self.assertEqual([c.provider for c in r.clients], ["qwen", "local"])
        r = router_from_env("identification", env=env)
        self.assertEqual(r.clients[0].provider, "deepseek")
        self.assertEqual([c.provider for c in router_from_env(provider="deepseek", env=env).clients], ["deepseek"])
        with self.assertRaises(ValueError):
            router_from_env(provider="qwen", env={})

    def test_fallback_to_next_provider_with_telemetry(self):
        qwen, local = self.server(), self.server()
        qwen.mode = "down"
        calls = []
        router = LLMRouter([OpenAICompatibleClient("qwen", qwen.url, "qwen-id", "secret-q"),
                            OpenAICompatibleClient("local", local.url, "local-id")], sink=calls.append)
        self.assertEqual(router.extract("t", "", CAT, raw_id="r1"), [])
        self.assertEqual(router.last_provider, "local")
        self.assertEqual([(c["provider"], c["outcome"], c["error_code"]) for c in calls],
                         [("qwen", "error", "http_error"), ("local", "ok", None)])
        self.assertEqual((calls[1]["prompt_tokens"], calls[1]["completion_tokens"], calls[1]["raw_id"]), (120, 30, "r1"))
        self.assertNotIn("secret-q", json.dumps(calls))
        self.assertEqual(qwen.auth[0], "Bearer secret-q")

    def test_all_providers_fail_raises_for_rules_fallback(self):
        a, b = self.server(), self.server()
        a.mode, b.mode = "bad", "down"
        router = LLMRouter([OpenAICompatibleClient("qwen", a.url, "q"), OpenAICompatibleClient("deepseek", b.url, "d")])
        with self.assertRaises(LLMError):
            router.extract("t", "", CAT)
        self.assertEqual(a.calls, 2)  # одна повторная попытка при некорректном JSON

    def test_parser_uses_router_and_records_calls(self):
        quote = "ООО «ЭкоПак» открыло новый цех в Твери"
        srv = self.server(json.dumps({"relevant": True, "events": [{
            "company_name": "ЭкоПак", "company_type": "ООО", "role": "subject", "location": "Тверь", "inn": None,
            "event_type": "BRANCH_OPENING", "event_date": None, "amount": None, "quote": quote,
            "confidence": 0.9, "negated": False, "hedged": False}]}, ensure_ascii=False))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "r.db")
        self.addCleanup(store.close)
        registry.load(store, FIX / "msp_demo.csv")
        router = LLMRouter([OpenAICompatibleClient("qwen", srv.url, "qwen-id")])
        ctx = Context(store, llm=router)
        router.sink = lambda rec: store.insert("llm_calls", rec)
        store.add_raw(Document(source="interfax", source_type="news", title=quote))
        Scheduler(ctx).run_cycle(collect=False)
        raw = store.rows("SELECT parser_used, outcome_code FROM raw_news")[0]
        self.assertEqual((raw["parser_used"], raw["outcome_code"]), ("qwen", "events"))
        ev = store.rows("SELECT parser, status FROM company_events")[0]
        self.assertEqual(ev["parser"], "qwen")
        calls = store.rows("SELECT provider, model, outcome, prompt_version FROM llm_calls WHERE task='extraction'")
        self.assertEqual([(c["provider"], c["model"], c["outcome"]) for c in calls], [("qwen", "qwen-id", "ok")])
        self.assertTrue(calls[0]["prompt_version"])


if __name__ == "__main__":
    unittest.main()


class NameScanTest(Base):
    def test_common_word_is_not_company(self):
        """Регрессия: «рост числа дефолтов» сопоставлялся с ООО «РОСТ» в малом справочнике."""
        self.store.upsert_companies([{"inn": "4707058997", "name": "ООО «РОСТ»", "norm_name": "рост", "is_msp": 1}])
        self.store.add_raw(Document(source="vedomosti", source_type="news",
                                    title="Банк России объяснил рост числа дефолтов на рынке облигаций и ЦФА"))
        Scheduler(self.ctx).run_cycle(collect=False)
        self.assertEqual(self.store.rows("SELECT COUNT(*) n FROM triggers")[0]["n"], 0)
        self.assertNotIn("4707058997", {e["inn"] for e in self.store.rows("SELECT inn FROM company_events")})


class FakeFns:
    """Ответы ЕГРЮЛ/реестра МСП для Company Discovery без сети."""

    def __init__(self, rows, profiles):
        self.rows, self.profiles, self.searches = rows, profiles, 0
        self.last_code = None

    def egrul_search(self, name, region=None):
        self.searches += 1
        return {"rows": self.rows, "total": len(self.rows)}

    def msp(self, inn):
        return self.profiles[inn]

    def pb_card(self, inn):
        return {}

    def find_by_name(self, name, text=""):
        alive = [r for r in self.rows if not r.get("end_date")]
        if len(alive) > 1:
            self.last_code = "company_ambiguous"
            return None, f"«{name}»: в ЕГРЮЛ {len(alive)} действующих тёзки, ИНН однозначно не определить"
        self.last_code = "company_unknown"
        return None, f"«{name}»: нет"

    def company(self, inn, row=None):
        return None


TWINS = [{"inn": "6670413597", "ogrn": "1136670026790", "name": "ООО «ДРЭГОНФЛАЙ»", "full_name": None,
          "region": "Свердловская область", "kind": "ul", "end_date": None},
         {"inn": "7806089141", "ogrn": "1157847055365", "name": "ООО «ДРЭГОНФЛАЙ»", "full_name": None,
          "region": "Г.Санкт-Петербург", "kind": "ul", "end_date": None}]
PROFILES = {"6670413597": {"is_active": True, "okved": "14.13", "category": "малое"},
            "7806089141": {"is_active": True, "okved": "10.89.2", "category": "микро"}}
RELEASE = ("Производитель спортивной экипировки из Екатеринбурга DRAGONFLY расширяет производство. "
           "Генеральный директор ООО «Дрэгонфлай» рассказал о планах.")


class DiscoveryTest(Base):
    def make(self, rows=TWINS, profiles=PROFILES, llm=None):
        from engine.discovery import CompanyDiscovery
        self.fns = FakeFns(rows, profiles)
        return CompanyDiscovery(self.store, self.fns, llm=llm)

    def test_region_and_activity_pick_one_with_evidence_and_cache(self):
        d = self.make()
        r = d.discover("Дрэгонфлай", RELEASE, aliases=("DRAGONFLY",))
        self.assertEqual((r["status"], r["inn"]), ("mapped", "6670413597"))
        self.assertIn("Свердловская", r["reason"])
        self.assertEqual([a["inn"] for a in r["alternatives"]], ["7806089141"])
        self.assertEqual(r["evidence"]["web_search"], "unavailable")
        again = d.discover("Дрэгонфлай", RELEASE, aliases=("DRAGONFLY",))
        self.assertTrue(again.get("cached"))
        self.assertEqual(self.fns.searches, 1)

    def test_no_distinguishing_evidence_stays_ambiguous(self):
        r = self.make().discover("Дрэгонфлай", "ООО «Дрэгонфлай» открыло новый офис.")
        self.assertEqual((r["status"], r["inn"]), ("ambiguous", None))
        self.assertEqual(len(r["alternatives"]), 2)

    def test_llm_tiebreak_only_from_candidates(self):
        class LLM:
            def __init__(self, answer):
                self.answer = answer

            def interpret(self, facts):
                return self.answer

        text = "ООО «Дрэгонфлай» открыло новый офис."
        bad = self.make(llm=LLM({"inn": "7707083893", "reason": "придуманный ИНН вне списка кандидатов"}))
        self.assertEqual(bad.discover("Дрэгонфлай", text)["status"], "ambiguous")
        self.store._x("DELETE FROM brand_cache")
        good = self.make(llm=LLM({"inn": "7806089141", "reason": "кандидат из списка выбран по признакам"}))
        r = good.discover("Дрэгонфлай", text)
        self.assertEqual((r["status"], r["inn"]), ("mapped", "7806089141"))

    def test_brand_linked_to_legal_name_in_same_release(self):
        from engine.resolve import Resolver
        from engine.models import Event
        fns = FakeFns(TWINS, PROFILES)
        fns.company = lambda inn, row=None: (self.store.upsert_companies([{
            "inn": inn, "name": "ООО «ДРЭГОНФЛАЙ»", "norm_name": "дрэгонфлай", "is_msp": 1, "origin": "fns_online"}])
            or self.store.company(inn))
        res = Resolver(self.store, fns)
        ev = Event(type="BRANCH_OPENING", doc_id="d", source="corpmsp", source_type="company_press", title="x",
                   description="", date="2026-12-04", company_name="DRAGONFLY", attributes={"brand": True})
        out = res.resolve(ev, RELEASE, "sales")
        self.assertEqual(out[0].inn, "6670413597")
        self.assertTrue(any("Бренд DRAGONFLY связан" in r for r in out[0].reasons))


class ExtractionQualityTest(Base):
    def types(self, title, text=""):
        from engine.extract import Extractor
        return [e.type for e in Extractor().extract(Document(source="tass", source_type="news", title=title, text=text))]

    def test_fire_is_not_opening(self):
        self.assertEqual(self.types("Под Симферополем потушили открытый огонь на двух складах"), [])

    def test_media_and_phrases_are_not_participants(self):
        from engine.textutil import plausible_company
        self.assertFalse(plausible_company("БИЗНЕС Online"))
        self.assertFalse(plausible_company("пытаются быть милыми"))
        self.assertFalse(plausible_company("мозг"))
        self.assertTrue(plausible_company("ЭкоПак"))
        self.assertTrue(plausible_company("1С-Битрикс"))

    def test_brand_from_unnamed_subject_release(self):
        from engine.textutil import find_brands
        self.assertEqual(find_brands(RELEASE), ["DRAGONFLY"])


class RoundupRegionTest(Base):
    """Обзор с перечнем регионов: юрлицо ищется в ЕГРЮЛ по региону из предложения с компанией."""

    def test_region_from_local_sentence_scopes_egrul_search(self):
        from engine.discovery import CompanyDiscovery
        text = ("Рост объёмов отмечен в Самарской области и Кировской области. В Тюменской области ресторанная "
                "компания «ДОЛЬЧЕ ВИТА» привлекла 5 млн рублей на закупку оборудования.")
        tyumen = {"inn": "7206035240", "ogrn": "1", "name": "ООО «ДОЛЬЧЕ ВИТА»", "full_name": None,
                  "region": "Тюменская область", "kind": "ul", "end_date": None}
        other = dict(tyumen, inn="6312156068", region="Самарская область")

        class Fns(FakeFns):
            def egrul_search(self, name, region=None):
                self.searches += 1
                self.regions = getattr(self, "regions", []) + [region]
                return {"rows": [tyumen] if region == "72" else [other, other], "total": 9711}

        fns = Fns([], {"7206035240": {"is_active": True, "okved": "56.10.21"}})
        r = CompanyDiscovery(self.store, fns).discover("ДОЛЬЧЕ ВИТА", text)
        self.assertEqual((r["status"], r["inn"]), ("mapped", "7206035240"))
        self.assertEqual(fns.regions, ["72"])
        self.assertIn("ОКВЭД 56.10.21", r["reason"])


class EquipmentFinancingTest(unittest.TestCase):
    def test_obtained_loan_means_financed(self):
        from engine.stages.rules import _EQUIPMENT_FINANCING
        from engine.textutil import norm
        quote = ("В Тюменской области ресторанная компания «ДОЛЬЧЕ ВИТА» привлекла в Фонде финансирования "
                 "предпринимательства региона 5 млн рублей по ставке 7,9 % годовых на 3 года для обновления "
                 "интерьеров, закупки современного оборудования")
        self.assertTrue(_EQUIPMENT_FINANCING.search(norm(quote)))
        self.assertFalse(_EQUIPMENT_FINANCING.search(norm("Компания закупит новое оборудование для цеха")))


class DiscoveryGuardTest(Base):
    def test_activity_from_name_alone_does_not_identify(self):
        """Регрессия: «Русагро» в тексте дала сельхоз-ОКВЭД и выбрала малого тёзку крупного холдинга."""
        from engine.discovery import CompanyDiscovery
        rows = [dict(TWINS[0], inn="3622000643", name="ООО «РУСАГРО»", region="Воронежская область"),
                dict(TWINS[1], inn="7707083893", name="ООО «РУСАГРО»", region="Г.Москва")]
        fns = FakeFns(rows, {"3622000643": {"is_active": True, "okved": "01.11"},
                             "7707083893": {"is_active": False, "okved": "70.10"}})
        text = "Суд не удовлетворил жалобы основателя «Русагро» на решение об изъятии акций компаний."
        r = CompanyDiscovery(self.store, fns).discover("Русагро", text)
        self.assertEqual((r["status"], r["inn"]), ("ambiguous", None))

    def test_group_of_companies_stays_ambiguous(self):
        from engine.discovery import CompanyDiscovery
        r = CompanyDiscovery(self.store, FakeFns(TWINS, PROFILES)).discover(
            "Дрэгонфлай", "Группа компаний «Дрэгонфлай» из Екатеринбурга открыла швейный цех.")
        self.assertEqual(r["status"], "ambiguous")


class ActorGroundingTest(Base):
    def test_sales_event_requires_company_in_quote(self):
        """Регрессия свежего цикла: «Тирзепатид вышел на рынок» дал новый канал сбыта аптечной сети."""
        self.store.add_raw(Document(source="new_retail", source_type="news",
                                    title="DSM Group: продажи лекарств в аптеках выросли",
                                    text="Лидер рынка — сеть ООО «ЭкоПак». Тирзепатид вышел на российский рынок в 2025 году."))
        Scheduler(self.ctx).run_cycle(collect=False)
        self.assertEqual(self.store.rows("SELECT COUNT(*) n FROM triggers WHERE kind='product'")[0]["n"], 0)

"""Тесты живого контура на сохранённых реальных ответах (без сети).

Фикстуры записаны 04.12.2026 с реальных сервисов: ЕГРЮЛ, реестр МСП, pb.nalog.ru,
лента CNews, каталог компаний hh.ru (tests/fixtures/*).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.error import URLError

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
sys.path.insert(0, str(ROOT))

from engine.models import Document, Event  # noqa: E402
from engine import api  # noqa: E402
from engine.scheduler import Scheduler  # noqa: E402
from engine.stages import Context  # noqa: E402
from engine.sources.fns import FnsClient, pretty_name, status_from_text  # noqa: E402
from engine.sources.fns_watch import FnsStatusSource  # noqa: E402
from engine.sources.hh import HhVacanciesSource, parse_employers_html  # noqa: E402
from engine.sources.rss import parse_rss  # noqa: E402
from engine.store import Store  # noqa: E402
from engine.sources.zakupki import ZakupkiContractsSource, parse_contract_card, parse_contracts_rss  # noqa: E402
from engine import registry  # noqa: E402
from engine.textutil import norm_company, find_org_names, region_mentioned  # noqa: E402


class ReplayHttp:
    """Отдаёт записанные ответы ФНС; запроса нет в записи — ведёт себя как «нет сети»."""

    def __init__(self):
        self.rec = json.loads((FIX / "fns_responses.json").read_text(encoding="utf-8"))
        self.pending = None  # индекс ответа для второго шага (ЕГРЮЛ search-result, pb get-response)

    def __call__(self, url, data=None, **kw):
        data = data or {}
        if "search-result/" in url or data.get("method") == "get-response":
            i, self.pending = self.pending, None
            if i is None:
                raise URLError("второй шаг без первого")
            return self._body(i)
        q = data.get("query") or data.get("queryAll")
        for i, r in enumerate(self.rec):
            rq = r["data"] or {}
            if r["url"] == url and (rq.get("query") or rq.get("queryAll")) == q:
                if url.startswith(("https://egrul", "https://pb")):
                    self.pending = i + 1
                return self._body(i)
        raise URLError(f"нет записанного ответа для {url} {q}")

    def _body(self, i):
        return json.dumps(self.rec[i]["body"], ensure_ascii=False).encode()


def watch(store, inn):
    """Watchlist hh/ФНС — компании МСП, по которым уже было событие."""
    store.insert("company_events", {"id": "ce_watch_" + inn, "inn": inn, "event_type": "NEW_CONTRACT",
                                    "status": "validated", "is_valid": 1, "source": "cnews"})


def ingest(store, docs, out=None, online=None) -> list[dict]:
    """Документы → raw_news → полный цикл стадий Scheduler; вернуть выданные записи потока."""
    out = out if out is not None else []
    for d in docs:
        store.add_raw(d)
    Scheduler(Context(store=store, notifiers=[out.append], online=online)).run_cycle(collect=False)
    return out


def events(store):
    from engine.extract import Catalog

    return api.list_events(store, Catalog())


def client(store):
    return FnsClient(store, http=ReplayHttp(), interval=0, sleep=lambda s: None)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class FnsClientTest(Base):
    def test_msp_company_by_name(self):
        c, note = client(self.store).find_by_name("УльтимаТек", "")
        self.assertEqual(c["inn"], "9701083410")
        self.assertEqual(c["ogrn"], "1177746829545")
        self.assertEqual((c["is_msp"], c["msp_category"], c["okved"], c["status"]), (1, "среднее", "62.01", "active"))
        self.assertEqual(self.store.company("9701083410")["origin"], "fns_online")  # закэширована в companies
        self.assertIn("ИНН 9701083410", note)

    def test_large_company_is_not_msp(self):
        c, _ = client(self.store).find_by_name("Газпром нефть", "")
        self.assertEqual((c["inn"], c["is_msp"], c["msp_category"]), ("5504036333", 0, None))

    def test_cache_avoids_repeat_calls(self):
        fns = client(self.store)
        fns.find_by_name("УльтимаТек", "")
        calls = fns.calls
        fns.find_by_name("УльтимаТек", "")
        self.assertEqual(fns.calls, calls)

    def test_helpers(self):
        self.assertEqual(pretty_name('ООО "ПЕКАРНЯ "НАДЕЖДА"'), 'ООО «ПЕКАРНЯ "НАДЕЖДА"»')
        self.assertEqual(status_from_text("Находится в стадии ликвидации"), "liquidating")
        self.assertEqual(status_from_text("Процесс реорганизации"), "reorganizing")
        self.assertEqual(status_from_text(""), "unknown")
        self.assertTrue(region_mentioned("Тульская область", "завод в Тульской области"))
        self.assertFalse(region_mentioned("Московская область", "торги на Московской бирже"))
        self.assertFalse(region_mentioned("Г.Москва", "офис в Москве"))
        self.assertEqual(find_org_names("ГК «Самолет» и ООО \"Вектор\"; «Сила Сибири»"), ["Самолет", "Вектор"])


class LivePipelineTest(Base):
    def test_real_rss_item_to_signal(self):
        docs = parse_rss((FIX / "rss_cnews.xml").read_bytes(), "cnews")
        out = ingest(self.store, docs, online=client(self.store))
        self.assertEqual(len(out), 1)
        rec = out[0]
        self.assertEqual(rec["inn"], "9701083410")
        self.assertEqual(rec["event"]["type"], "NEW_CONTRACT")
        self.assertEqual(rec["company"]["msp_category"], "среднее")
        self.assertTrue(rec["event"]["sources"][0]["url"].startswith("https://www.cnews.ru/news/line/2026-12-04_ultimatek"))
        # «Ситроникс КТ» нет в записанных ответах → ЕГРЮЛ «недоступен» → событие без ИНН, без сигнала
        st = {e["title"][:12]: e["status"] for e in events(self.store)}
        self.assertEqual(st["«Ситроникс К"], "unresolved")

    def test_not_msp_logged(self):
        recs = ingest(self.store, [Document(source="kommersant", source_type="news",
                                            title="ПАО «Газпром нефть» подписало соглашение о поставках")],
                      online=client(self.store))
        self.assertEqual(recs, [])
        ev = events(self.store)[0]
        self.assertEqual((ev["status"], ev["inn"]), ("not_msp", "5504036333"))
        self.assertIn("не входит в реестр МСП", ev["reasons"][-1])


    def test_risk_event_goes_to_defendant(self):
        asked = []

        class Stub:
            def company(self, inn):
                return None

            def find_by_name(self, name, text):
                asked.append(name)
                return None, f"«{name}»: нет"

        ingest(self.store, [Document(source="retail_ru", source_type="news",
                                     title="«Бытовая электроника» подала иск к «М.Видео» на 887 млн рублей")],
               online=Stub())
        self.assertEqual(asked, ["М.Видео"])  # истца в рисковом событии не ищем

    def test_terminated_namesake_not_assigned(self):
        body = {"rows": [{"c": 'ООО "СБЕР"', "n": 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "СБЕР"', "i": "2222859559",
                          "o": "1172225000000", "k": "ul", "e": "03.12.2018", "r": "03.12.2018", "rn": "Алтайский край",
                          "tot": "1"}]}
        answers = iter([{"t": "X", "captchaRequired": False}, body])
        fns = FnsClient(self.store, http=lambda url, **kw: json.dumps(next(answers)).encode(),
                        interval=0, sleep=lambda s: None)
        c, note = fns.find_by_name("Сбер", "")
        self.assertIsNone(c)
        self.assertIn("прекратившие деятельность", note)
        self.assertIsNone(self.store.company("2222859559"))


class HhTest(Base):
    def test_parse_real_fragment(self):
        emp = parse_employers_html((FIX / "hh_employers_list.html").read_text(encoding="utf-8"))
        self.assertEqual(emp, [{"id": "4574774", "name": "Ультиматек", "vacancies": 4}])

    def test_growth_event(self):
        client(self.store).find_by_name("УльтимаТек", "")
        watch(self.store, "9701083410")
        counts = iter([4, 12])
        page = ('<a data-qa="employer-name" href="/employer/4574774"><span>Ультиматек</span></a>'
                '<span>{}&nbsp;вакансий</span>')
        src = HhVacanciesSource(http=lambda url, **kw: page.format(next(counts)).encode(), token="")
        self.assertEqual(src.fetch(self.store), [])  # первый опрос фиксирует базу
        docs = src.fetch(self.store)
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].meta["inn"], "9701083410")
        self.assertEqual((docs[0].meta["vacancies_prev"], docs[0].meta["vacancies"]), (4, 12))


class FnsStatusTest(Base):
    def test_liquidation_detected(self):
        self.store.upsert_companies([{"inn": "9701083410", "name": "ООО «УЛЬТИМАТЕК»", "norm_name": "ультиматек",
                                      "is_msp": 1, "origin": "fns_online"}])
        watch(self.store, "9701083410")

        class Fake:
            def pb_card(self, inn):
                return {"status_text": "Находится в стадии ликвидации", "liquidated": False}

        src = FnsStatusSource(client=Fake())
        docs = src.fetch(self.store)
        self.assertEqual([d.meta["event_type"] for d in docs], ["LIQUIDATION"])
        self.assertEqual(src.fetch(self.store), [])  # статус не изменился — повторного события нет


class ZakupkiTest(Base):
    rss = (FIX / "zakupki_contracts_rss.xml").read_bytes()
    card = (FIX / "zakupki_contract_card.html").read_bytes()

    def test_parse_rss_skips_search_params(self):
        items = parse_contracts_rss(self.rss)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["reg"], "2212901858326000112")
        self.assertEqual(items[0]["price"], 2768443.2)  # не «от 1 000 000» из параметров поиска
        self.assertTrue(items[0]["url"].startswith("https://zakupki.gov.ru/epz/contract/contractCard/"))

    def test_parse_card(self):
        c = parse_contract_card(self.card.decode())
        self.assertEqual(c["inn"], "7719555477")
        self.assertTrue(c["supplier"].startswith("ФИЛИАЛ ФЕДЕРАЛЬНОГО ГОСУДАРСТВЕННОГО УНИТАРНОГО ПРЕДПРИЯТИЯ"))
        self.assertEqual((c["method"], c["price"], c["concluded"]), ("Электронный аукцион", 2768443.2, "04.12.2026"))

    def test_source_to_signal(self):
        # поставщик в реестре МСП (условно) → победа в аукционе даёт сигнал «банковская гарантия»
        company = parse_contract_card(self.card.decode())["supplier"]
        self.store.upsert_companies([{"inn": "7719555477", "name": company, "norm_name": norm_company(company),
                                      "msp_category": "малое", "okved": "80.20", "is_msp": 1}])
        http = lambda url, **kw: self.rss if "rss.html" in url else self.card  # noqa: E731
        src = ZakupkiContractsSource(http=http, cafile=None, per_poll=1)
        docs = src.fetch(self.store)
        self.assertEqual([(d.meta["event_type"], d.meta["inn"], d.meta["ref"]) for d in docs],
                         [("TENDER_WIN", "7719555477", "2212901858326000112")])
        out = ingest(self.store, docs)
        self.assertEqual(out[0]["event"]["amount"], 2768443.2)
        self.assertIn("P-TENDER-GUARANTEE", [t["rule_id"] for t in out[0]["triggers"]])
        # следующий опрос берёт следующую запись RSS, уже обработанная повторно не запрашивается
        self.assertNotIn("2212901858326000112", [d.meta["ref"] for d in src.fetch(self.store)])


class RegistryTest(Base):
    def test_real_xml_structure(self):
        n = registry.load(self.store, FIX / "rsmp_sample.xml")
        self.assertEqual(n, 2)
        c = self.store.company("7804144573")
        self.assertEqual((c["name"], c["okved"], c["region"], c["msp_category"], c["employees"], c["ogrn"]),
                         ("ООО «ЕВРОБАЛТ»", "46.75", "Г.Санкт-Петербург", "микро", 4, "1037808005113"))
        rows, total = self.store.companies_by_okved(["46"])
        self.assertEqual((total, rows[0]["inn"]), (1, "7804144573"))

    def test_registry_used_before_online_msp(self):
        registry.load(self.store, FIX / "rsmp_sample.xml")
        calls = []
        fns = FnsClient(self.store, http=lambda url, **kw: calls.append(url) or b"{}", interval=0, sleep=lambda s: None)
        c = fns.company("7804144573", {"inn": "7804144573", "ogrn": "1037808005113", "name": "ООО «ЕВРОБАЛТ»",
                                       "full_name": None, "region": "Г.Санкт-Петербург", "kind": "ul",
                                       "end_date": None, "reg_date": "2003-01-01"})
        self.assertEqual((c["is_msp"], c["msp_category"], c["origin"]), (1, "микро", "registry+egrul"))
        self.assertFalse(any("rmsp" in u for u in calls))  # реестр МСП не запрашивался онлайн

    def test_reset_keeps_registry(self):
        registry.load(self.store, FIX / "rsmp_sample.xml")
        self.store.upsert_companies([{"inn": "9701083410", "name": "X", "norm_name": "x", "origin": "fns_online"}])
        self.store.reset_runtime()
        self.assertEqual(self.store.registry_size(), 2)
        self.assertIsNone(self.store.company("9701083410"))


if __name__ == "__main__":
    unittest.main()

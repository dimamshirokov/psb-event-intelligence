import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from engine.models import Document
from engine.scheduler import Scheduler
from engine.sources.fns import FnsClient
from engine.sources.press import MSP, DevelopmentNewsSource
from engine.sources.work_russia import WorkRussiaSource
from engine.stages import Context
from engine.store import Store


class ProductSourcesTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / "test.db")
        self.addCleanup(self.store.close)
        self.inn = "7610132917"
        self.name = "ООО «Рыбинскпласт»"
        self.store.upsert_companies(
            [
                {
                    "inn": self.inn,
                    "name": self.name,
                    "norm_name": "рыбинскпласт",
                    "okved": "13.92",
                }
            ]
        )

    def test_press_uses_article_body_and_does_not_turn_project_funding_into_public_program(
        self,
    ):
        day = datetime.now(timezone.utc).strftime("%d.%m.%Y")
        article_url = MSP + "new-workshop/"
        body = (
            "Компания «Рыбинскпласт» привлекла льготный кредит при участии Корпорации МСП "
            "для запуска нового цеха по выпуску упаковки."
        )
        listing = f"""
        <article class="post-block">
          <a class="post-block__title" href="{article_url}">В Рыбинске запустят новый цех</a>
          <time class="post-block__date">{day}</time>
          <p class="post-block__description">Краткий анонс.</p>
        </article>
        """
        http = Mock(
            side_effect=[
                listing.encode(),
                f'<article class="text-news"><p>{body}</p></article>'.encode(),
                listing.encode(),
            ]
        )
        source = DevelopmentNewsSource("corpmsp", http=http)
        scheduler = Scheduler(Context(self.store, sources=[source]))
        self.assertEqual(scheduler.run_cycle()["collector"], 1)
        self.assertEqual(scheduler.run_cycle()["collector"], 0)
        self.assertEqual(http.call_count, 3)
        self.assertEqual(
            self.store.rows("SELECT url,text FROM raw_news"),
            [{"url": article_url, "text": body}],
        )
        events = self.store.rows(
            "SELECT inn,event_type,assertion,is_valid FROM company_events"
        )
        self.assertEqual(
            events,
            [
                {
                    "inn": self.inn,
                    "event_type": "BRANCH_OPENING",
                    "assertion": "plan",
                    "is_valid": 1,
                }
            ],
        )
        self.assertEqual(
            self.store.rows("SELECT kind FROM triggers"), [{"kind": "product"}]
        )

    def test_ties_use_city_only_when_linked_to_full_company_name(self):
        name = "Научно-производственное предприятие «Полихим»"
        petersburg = {
            "name": name,
            "full_name": "",
            "inn": "7805590161",
            "ogrn": "test2",
            "region": "Г.Санкт-Петербург",
        }
        perm = {
            **petersburg,
            "inn": "5906144804",
            "ogrn": "test1",
            "region": "Пермский край",
        }
        client = FnsClient(self.store)
        client.egrul_search = Mock(
            return_value={"rows": [perm, petersburg], "total": 2}
        )
        client.company = Mock(return_value={"inn": petersburg["inn"]})
        found, _ = client.find_by_name(
            name, f"{name} из Санкт-Петербурга расширит производство"
        )
        self.assertEqual(found, {"inn": petersburg["inn"]})
        found, _ = client.find_by_name(
            name, f"{name} расширит производство. В Санкт-Петербурге прошло совещание."
        )
        self.assertIsNone(found)

    def test_frp_news_requires_actor_of_event(self):
        self.store.add_raw(
            Document(
                "frp",
                "company_press",
                "В Татарстане наладили выпуск деталей для трансмиссии КАМАЗ",
                "Предприятие приступило к выпуску осей сателлита. Продукцию поставляют компании «Рыбинскпласт».",
            )
        )
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.assertFalse(self.store.rows("SELECT * FROM company_events"))

    def test_retrospective_venue_review_does_not_create_new_sales_event(self):
        self.store.add_raw(
            Document(
                "business_online",
                "news",
                "«Рыбинскпласт»: обзор кафе",
                "«Открыть новый ресторан на 150 посадочных мест стоит примерно 1 миллион долларов», — говорил ресторатор. "
                "Год назад компания «Рыбинскпласт» открыла новый ресторан.",
            )
        )
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.assertFalse(self.store.rows("SELECT * FROM company_events"))

    def test_market_review_is_not_an_open_industry_support_program(self):
        self.store.add_raw(
            Document(
                "business_online",
                "news",
                "Рынок грузовиков России",
                "Ноябрь был без льготного кредитования. Обзор подготовлен фондом развития промышленности.",
            )
        )
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.assertFalse(self.store.rows("SELECT * FROM company_events"))

    def test_news_does_not_assign_collective_claim_or_personal_bankruptcy_to_company(
        self,
    ):
        self.store.add_raw(
            Document(
                "business_online",
                "news",
                "С ООО «Рыбинскпласт» взыщут долг на фоне иска о банкротстве Зиганшина",
                "Арбитражный суд удовлетворил заявление о принудительном взыскании с ООО «Рыбинскпласт» и АО «Кварт».",
            )
        )
        Scheduler(Context(self.store)).run_cycle(collect=False)
        self.assertFalse(self.store.rows("SELECT * FROM company_events"))

    def test_work_russia_requires_two_snapshots_per_verified_employer(self):
        start = datetime.now(timezone.utc)
        points = iter([start - timedelta(hours=12), start - timedelta(hours=6), start])
        vacancy = {
            "company": {
                "inn": self.inn,
                "hr-agency": False,
                "email": "contact@example.test",
            },
            "vac_url": "https://trudvsem.ru/vacancy/test",
        }
        wrong_employer = {**vacancy, "company": {"inn": "9701083410"}}

        def result(total, record=vacancy):
            return json.dumps(
                {
                    "status": "200",
                    "meta": {"total": total},
                    "results": {
                        "vacancies": [{"vacancy": record}],
                    },
                }
            ).encode()

        http = Mock(
            side_effect=[
                result(8),
                result(5),
                result(9),
                result(9, wrong_employer),
                result(10),
                result(9),
            ]
        )
        source = WorkRussiaSource(http=http, clock=lambda: next(points))
        scheduler = Scheduler(Context(self.store, sources=[source]))
        self.assertEqual(scheduler.run_cycle()["collector"], 0)
        self.assertEqual(scheduler.run_cycle()["collector"], 0)
        self.assertEqual(scheduler.run_cycle()["collector"], 1)
        self.assertIn(f"/company/inn/{self.inn}?limit=1", http.call_args.args[0])
        row = self.store.rows("SELECT text,parser_used FROM raw_news")[0]
        self.assertIn("показал 5 вакансий", row["text"])
        self.assertNotIn("example.test", row["text"])
        self.assertEqual(row["parser_used"], "structured")
        self.assertEqual(
            self.store.rows("SELECT DISTINCT kind FROM triggers"), [{"kind": "product"}]
        )

"""Интеграции newsworker и Trafilatura (ТЗ 2.0, 3.1–3.2): реальные вызовы библиотек на фикстурах и
fallback на прежний код без них. Тесты с библиотекой пропускаются, если она не установлена
(ядро обязано работать без необязательных зависимостей)."""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

from engine.models import Document
from engine.oss import fulltext, newsworker_listing
from engine.sources import niche, rss
from engine.sources.niche import NicheSource
from engine.store import Store

TODAY = date.today()
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]


def ru(day: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def listing_html(rows):
    cards = "".join(
        f'<div class="card"><span class="date">{ru(day)}</span><a href="/news/{slug}/">{title}</a>'
        f'<p>Краткое описание новости номер {i} о работе предприятий региона.</p></div>'
        for i, (slug, title, day) in enumerate(rows))
    return f'<html><body><h1>Новости</h1><div class="list">{cards}</div></body></html>'


def article_html(title, day, body, meta=True):
    head = f'<meta property="article:published_time" content="{day.isoformat()}">' if meta else ""
    return (f"<html><head><title>{title}</title>{head}</head><body><header><a href='/'>Главная</a></header>"
            f"<article><h1>{title}</h1>{''.join(f'<p>{p}</p>' for p in body)}</article>"
            f"<footer>Все права защищены</footer></body></html>")


BODY = ["ООО «Северный цех» открыло новый производственный цех в Вологде и закупило оборудование.",
        "Компания планирует нанять 40 сотрудников и увеличить выпуск продукции вдвое в следующем году.",
        "Проект реализован при поддержке регионального центра «Мой бизнес»."]


@unittest.skipUnless(newsworker_listing.available(), "newsworker не установлен")
class NewsworkerListingTest(unittest.TestCase):
    def test_dated_listing_from_html_without_rss(self):
        rows = [("a", "Открыт новый цех", TODAY), ("b", "Запущена линия", TODAY - timedelta(days=1)),
                ("c", "Старое событие", TODAY - timedelta(days=400)), ("d", "Ещё новость", TODAY - timedelta(days=2))]
        items, info = newsworker_listing.listing("https://example.org/news/", listing_html(rows))
        self.assertEqual(info["engine"], "newsworker")
        self.assertEqual(info["strategy"], "dated")
        self.assertTrue(info["patterns"])
        by_url = {i["url"]: i for i in items}
        self.assertEqual(by_url["https://example.org/news/a/"]["published_at"], TODAY.isoformat())
        self.assertEqual(by_url["https://example.org/news/c/"]["published_at"], (TODAY - timedelta(days=400)).isoformat())
        self.assertEqual(len(by_url), 4)  # одна запись на ссылку

    def test_saved_patterns_are_reused_and_drift_relearns(self):
        rows = [(s, f"Новость {s}", TODAY - timedelta(days=i)) for i, s in enumerate("abcd")]
        html = listing_html(rows)
        _, first = newsworker_listing.listing("https://example.org/news/", html)
        items, second = newsworker_listing.listing("https://example.org/news/", html, first["patterns"])
        self.assertFalse(second["drift"])
        self.assertEqual(len(items), 4)
        stale, third = newsworker_listing.listing("https://example.org/news/", html, ["dt:date:no_such_pattern"])
        self.assertTrue(third["drift"])  # шаблон не подошёл — страница разобрана заново
        self.assertEqual(len(stale), 4)

    def test_feed_autodiscovery_on_loaded_page(self):
        html = listing_html([("a", "Новость", TODAY)]).replace(
            "<html>", '<html><head><link rel="alternate" type="application/rss+xml" href="/rss.xml"></head>')
        _, info = newsworker_listing.listing("https://example.org/news/", html)
        self.assertIn("https://example.org/rss.xml", info["feeds"])


@unittest.skipUnless(fulltext.available(), "trafilatura не установлена")
class TrafilaturaTest(unittest.TestCase):
    def test_text_title_and_page_date(self):
        found = fulltext.extract(article_html("Открыт цех в Вологде", TODAY, BODY), "https://example.org/news/a/")
        self.assertEqual(found["engine"], "trafilatura")
        self.assertEqual(found["title"], "Открыт цех в Вологде")
        self.assertEqual(found["published_at"], TODAY.isoformat())
        self.assertIn("Северный цех", found["text"])
        self.assertNotIn("Все права защищены", found["text"])
        self.assertFalse(found["text"].startswith("Открыт цех в Вологде"))  # заголовок не дублируется

    def test_no_page_date_is_not_replaced_by_download_date(self):
        found = fulltext.extract(article_html("Открыт цех", TODAY, BODY, meta=False), "https://example.org/news/a/")
        self.assertIsNone(found["published_at"])

    def test_short_page_has_no_fulltext(self):
        self.assertIsNone(fulltext.extract(article_html("Анонс", TODAY, ["Коротко."]), "https://example.org/a/"))


class NicheSourceIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")
        self.url = "https://example.org/news/"
        self.spec = {"name": "fixture", "url": self.url, "article_path": "/news/[^/]+/", "body": "body",
                     "region": "Тест", "niche": "Промышленность", "expected_events": ["BRANCH_OPENING"], "per_poll": 2}

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def source(self, responses, spec=None):
        fetch = Mock(side_effect=lambda address, hosts, **_: (address, responses[address]))
        return NicheSource({**self.spec, **(spec or {})}, fetch=fetch), fetch

    @unittest.skipUnless(newsworker_listing.available() and fulltext.available(), "нужны newsworker и trafilatura")
    def test_old_cards_from_dated_listing_are_not_downloaded(self):
        old = TODAY - timedelta(days=400)
        rows = [("old1", "Старая закреплённая новость", old), ("old2", "Ещё одна старая", old),
                ("new", "Открыт новый цех", TODAY), ("new2", "Запущена линия", TODAY)]
        responses = {self.url + "../robots.txt": "", "https://example.org/robots.txt": "",
                     self.url: listing_html(rows),
                     self.url + "new/": article_html("Открыт новый цех", TODAY, BODY),
                     self.url + "new2/": article_html("Запущена линия", TODAY, BODY)}
        source, fetch = self.source(responses)
        docs = source.fetch(self.store)
        self.assertEqual({d.url for d in docs}, {self.url + "new/", self.url + "new2/"})
        fetched = [call.args[0] for call in fetch.call_args_list]
        self.assertNotIn(self.url + "old1/", fetched)
        state = self.store.get_state("fixture")
        self.assertEqual(state["skipped_by_listing_date"], 2)
        self.assertEqual(state["newsworker"]["strategy"], "dated")
        self.assertEqual(docs[0].meta["listing_engine"], "newsworker")
        self.assertEqual(docs[0].meta["fulltext_engine"], "trafilatura")
        self.assertEqual(docs[0].meta["date_basis"], "article_page")

    @unittest.skipUnless(fulltext.available(), "trafilatura не установлена")
    def test_generic_page_title_is_replaced_by_listing_title(self):
        page = article_html("Новости", TODAY, BODY).replace("<h1>Новости</h1>", "")
        source, _ = self.source({})
        doc = source._article(self.url + "a/", page, {"title": "Северный цех открыл производство",
                                                     "published_at": TODAY.isoformat()})
        self.assertEqual(doc.title, "Северный цех открыл производство")

    def test_without_libraries_links_and_selectors_are_used(self):
        page = (f'<h1>Новый цех</h1><time class="article__date" datetime="{TODAY}"></time>'
                '<div class="body">' + "Компания открыла производственный цех. " * 5 + "</div>")
        responses = {"https://example.org/robots.txt": "", self.url: '<a href="item/">Цех</a>', self.url + "item/": page}
        source, _ = self.source(responses)
        with mock.patch.object(niche.newsworker_listing, "available", return_value=False), \
                mock.patch.object(niche.fulltext, "available", return_value=False):
            docs = source.fetch(self.store)
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0].meta["listing_engine"], "links")
        self.assertEqual(docs[0].meta["fulltext_engine"], "selectors")

    def test_article_without_any_publication_date_is_rejected(self):
        page = "<h1>Новый цех</h1><div class='body'>" + "Компания открыла цех. " * 10 + "</div>"
        source, _ = self.source({})
        with mock.patch.object(niche.fulltext, "available", return_value=False):
            with self.assertRaises(ValueError):
                source._article(self.url + "a/", page, {})

    def test_query_id_is_kept_only_when_configured(self):
        from engine.sources.tavily import canonical_url

        hosts = {"himgrad.ru"}
        self.assertEqual(canonical_url("https://himgrad.ru/press/news-detail.php?id=12&utm=x", hosts, ("id",)),
                         "https://himgrad.ru/press/news-detail.php?id=12")
        self.assertEqual(canonical_url("https://himgrad.ru/press/news-detail.php?id=12", hosts),
                         "https://himgrad.ru/press/news-detail.php")


class RssArticleTest(unittest.TestCase):
    def test_selector_fallback_when_trafilatura_title_differs(self):
        doc = Document("cnews", "news", "Открыт цех", "Коротко", "https://cnews.ru/news/a", "2026-12-01", {})
        page = "<h1>Открыт цех</h1><div class='news_container'>" + "Компания запустила цех и линию. " * 10 + "</div>"
        with mock.patch.object(rss, "read_publisher", return_value=("https://cnews.ru/news/a", page)), \
                mock.patch.object(rss.fulltext, "extract", return_value={"title": "Другой материал", "text": "x" * 500}):
            origin, text, engine = rss.read_article(doc)
        self.assertEqual(engine, "selectors")
        self.assertIn("запустила цех", text)


if __name__ == "__main__":
    unittest.main()


class SourceRegistryTest(unittest.TestCase):
    def test_registry_reports_mode_state_and_na_yield(self):
        from engine.source_registry import registry

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "r.db")
            store.set_state("poll:mb35", {"status": "live_verified", "last_success": 1.0})
            store.set_state("mb35", {"listing_urls": ["https://mb35.ru/novosti/a/"],
                                     "newsworker": {"strategy": "dated", "patterns": ["dt:date:date_2"], "drift_count": 0}})
            rows = {r["name"]: r for r in registry(store)}
            store.db.close()
        self.assertEqual(rows["mb35"]["status"], "live_verified")
        self.assertEqual(rows["mb35"]["cursor"]["listing_strategy"], "dated")
        self.assertEqual(rows["mb35"]["region"], "Вологодская область")
        self.assertIsNone(rows["mb35"]["yield_per_100_docs"])  # нет документов — N/A, не 0 %
        self.assertEqual(rows["fns_debt"]["source_kind"], "structured")


class SharedLimiterTest(unittest.TestCase):
    def test_models_behind_one_key_share_one_concurrency_gate(self):
        from engine.llm import provider_from_config

        env = {"A_URL": "https://ai.example/v1", "A_MODEL": "qwen", "B_MODEL": "deepseek", "KEY": "k1", "KEY2": "k2"}
        qwen = provider_from_config("qwen", {"base_url_env": "A_URL", "model_env": "A_MODEL", "api_key_env": "KEY",
                                             "max_concurrency": 1}, env)
        deepseek = provider_from_config("deepseek", {"base_url_env": "A_URL", "model_env": "B_MODEL", "api_key_env": "KEY",
                                                     "max_concurrency": 1}, env)
        other = provider_from_config("deepseek", {"base_url_env": "A_URL", "model_env": "B_MODEL", "api_key_env": "KEY2",
                                                  "max_concurrency": 1}, env)
        self.assertIs(qwen._gate, deepseek._gate)
        self.assertIsNot(qwen._gate, other._gate)

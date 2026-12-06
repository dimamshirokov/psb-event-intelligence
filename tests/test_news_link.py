import unittest
from unittest.mock import patch

from engine.extract import Extractor
from engine.sources.news_link import NewsLinkError, read_news_link


RBC = "https://perm.rbc.ru/perm/freenews/6aa9199a9a79476db763f8f2"
MSP = "https://corpmsp.ru/about/press/news/novosti-korporatsii/novyy-tseh/"


class NewsLinkTest(unittest.TestCase):
    @patch("engine.sources.news_link.read_publisher")
    def test_rbc_uses_publication_date_and_exact_body_quote(self, read):
        paragraph = (
            "Предприятие «ПермНефтеГаз» открыло в Перми новый цех по выпуску электронасосных "
            "агрегатов для нефтедобычи. Производство запущено на новой площадке."
        )
        read.return_value = RBC, (
            '<meta property="article:published_time" content="2026-09-15T13:14:03+03:00">'
            '<article><h1>Пермское предприятие открыло новый цех</h1>'
            f"<div>В этой статье</div><p>{paragraph}</p></article>"
        )
        doc = read_news_link(RBC + "?from=newsfeed")
        self.assertEqual((doc.source, doc.source_type, doc.published_at), ("rbc", "news", "2026-09-15T13:14:03+03:00"))
        self.assertEqual(doc.url, RBC)
        event = next(e for e in Extractor().extract(doc) if e.type == "BRANCH_OPENING")
        self.assertEqual(event.company_name, "ПермНефтеГаз")
        self.assertIn(event.quote, paragraph)

    @patch("engine.sources.news_link.read_publisher")
    def test_msp_uses_visible_date_and_press_source_type(self, read):
        read.return_value = MSP, (
            '<div class="page-head__text"><h1>В Рыбинске запустят новый цех</h1>\n<p>30.11.2026</p></div>'
            '<div class="text-news"><p>Компания «Рыбинскпласт» привлекла льготное финансирование '
            'для запуска нового цеха по производству промышленной упаковки. Цех разместится в Рыбинске.</p></div>'
        )
        doc = read_news_link(MSP)
        self.assertEqual((doc.source, doc.source_type, doc.published_at),
                         ("corpmsp", "company_press", "2026-11-30"))

    @patch("engine.sources.news_link.read_publisher")
    def test_unsupported_addresses_are_rejected_before_fetch(self, read):
        for bad in ("http:" + RBC[6:], "https://example.com/", "https://127.0.0.1/",
                    "https://perm.rbc.ru:4430/perm/freenews/6aa9199a9a79476db763f8f2",
                    "https://perm.rbc.ru@other.example/", "https://corpmsp.ru/about/press/news/"):
            with self.subTest(bad=bad), self.assertRaises(NewsLinkError) as failure:
                read_news_link(bad)
            self.assertEqual(failure.exception.status, 400)
        read.assert_not_called()

    @patch("engine.sources.news_link.read_publisher")
    def test_article_without_date_does_not_get_today(self, read):
        body = "Опубликован подробный материал о запуске нового производственного цеха. " * 3
        read.return_value = RBC, f"<article><h1>Новый цех</h1><p>{body}</p></article>"
        with patch("engine.sources.news_link.publication", return_value=None):
            with self.assertRaises(NewsLinkError) as failure:
                read_news_link(RBC)
        self.assertEqual(failure.exception.status, 422)

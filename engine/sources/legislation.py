"""Public legislation cards published on the SOZD homepage."""

import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin

from ..models import Document
from .base import http_get

HOMEPAGE = "https://sozd.duma.gov.ru/"
FIELDS = {
    "o_txt": "title",
    "o_date": "registered",
    "date_time": "updated",
    "title_last_stage": "stage",
}
BUSINESS = re.compile(
    r"налогов\w* кодекс|предпринимател|субъект\w* мсп|государственн\w* закупк|"
    r"субсиди|страхов\w* взнос|банкротств|кредитовани|промышленн\w* политик|"
    r"экспорт|импорт|таможен|авиаци|финансов\w* рын",
    re.IGNORECASE,
)


class BillCards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = []
        self.card = None
        self.field = None
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        link = attrs.get("data-clickopen", "")
        if re.fullmatch(r"/bill/\d+-\d+", link):
            self.card = {"url": urljoin(HOMEPAGE, link), "number": link.split("/")[-1]}
            self.cards.append(self.card)
            self.field = None
            self.depth = 0
        if self.card is None or tag in {"img", "br", "input", "hr", "link", "meta"}:
            return
        if self.field is not None:
            self.depth += 1
        else:
            field = next(
                (FIELDS[c] for c in attrs.get("class", "").split() if c in FIELDS), None
            )
            if field:
                self.field = field
                self.depth = 1
                self.card[field] = ""

    def handle_endtag(self, tag):
        if self.field is not None:
            self.depth -= 1
            if not self.depth:
                self.field = None

    def handle_data(self, data):
        if self.field is not None:
            self.card[self.field] += data


class LegislationSource:
    name = "sozd"

    def __init__(self, http=http_get):
        self.http = http

    def fetch(self, store):
        parser = BillCards()
        parser.feed(self.http(HOMEPAGE, timeout=15).decode("utf-8"))
        if not parser.cards:
            raise ValueError("Карточки законопроектов в выдаче СОЗД не найдены")
        documents = {}
        for raw in parser.cards:
            card = {k: " ".join(v.split()) for k, v in raw.items()}
            title = card.get("title", "")
            stage = card.get("stage", "")
            match = re.search(
                r"\d{2}\.\d{2}\.\d{4}",
                card.get("updated") or card.get("registered", ""),
            )
            if not title or not stage or not match:
                continue
            published = datetime.strptime(match.group(), "%d.%m.%Y").date().isoformat()
            doc = Document(
                self.name,
                "government",
                title,
                stage,
                card["url"],
                published,
                {
                    "legislation": True,
                    "ref": card["number"],
                    "business_relevant": bool(BUSINESS.search(title)),
                },
            )
            documents[doc.id] = doc
        if not documents:
            raise ValueError("Выдача СОЗД не содержит полностью разобранных карточек")
        return list(documents.values())

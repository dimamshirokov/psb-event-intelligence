"""Public legislation cards published on the SOZD homepage."""

import re
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from ..config import industry_patterns
from ..textutil import norm
from ..models import MOSCOW, Document, short_hash
from .base import http_get

HOMEPAGE = "https://sozd.duma.gov.ru/"
FIELDS = {
    "o_txt": "title",
    "o_date": "registered",
    "date_time": "updated",
    "title_last_stage": "stage",
}
SECTOR_PATTERNS = {
    "Налоги": r"налогов\w* кодекс|ндс|страхов\w* взнос",
    "Закупки": r"закупк|контрактн\w* систем",
    "Авиация": r"авиаци|аэродром|воздушн\w* суд|воздушн\w* кодекс",
    "Промышленность": r"промышлен|производств\w* оборудован|станкостроен",
    "ВЭД": r"экспорт|импорт|таможен",
    "Финансы": r"банкротств|кредитовани|финансов\w* рын|банковск\w* деятельност",
    "МСП": r"субъект\w* (?:мсп|малого)|малого и среднего предпринимател|предпринимател",
    "Строительство": r"градостроител|долев\w* строительств|жилищн\w* кодекс",
    "Цифровые технологии": r"информационн\w* технолог|персональн\w* данн|искусственн\w* интеллект",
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
        self.pages = set()
        self.card = None
        self.field = None
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and "merge_pagination" in attrs.get("class", "").split():
            link = urlsplit(attrs.get("href", ""))
            page = parse_qs(link.query).get("page", [""])[0]
            if link.path == "/oz/b" and page.isdigit():
                self.pages.add(int(page))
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


class BillHistory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.events = []
        self.pending = None
        self.depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "oz_event" in attrs.get("class", "").split():
            self.pending = None
            self.depth = 0
            if attrs.get("data-eventdate") and attrs.get("id"):
                self.pending = {
                    "timestamp": attrs["data-eventdate"],
                    "id": attrs["id"],
                    "number": attrs.get("data-eventnum", ""),
                    "decision": [],
                }
        if self.pending is None or tag in {"br", "img", "input"}:
            return
        if self.depth:
            self.depth += 1
        elif tag == "span" and attrs.get("class") == "name":
            self.depth = 1

    def handle_endtag(self, tag):
        if self.depth:
            self.depth -= 1
            if self.depth == 0:
                self.events.append(self.pending)
                self.pending = None

    def handle_data(self, data):
        if self.depth:
            self.pending["decision"].append(data.strip())


def sectors_for(title):
    return [
        sector
        for sector, pattern in SECTOR_PATTERNS.items()
        if re.search(pattern, title, re.I)
    ]


def document(card, stage, timestamp, identity=None):
    title = card["title"]
    sectors = sectors_for(title)
    okved = sorted(
        {
            code
            for pattern, codes in industry_patterns()
            if pattern.search(norm(title))
            for code in codes
        }
    )
    meta = {
        "legislation": True,
        "okved_scope": okved,
        "ref": card["number"],
        "sectors": sectors,
        "business_relevant": bool(sectors or BUSINESS.search(title)),
    }
    if identity:
        meta["record_id"] = identity
    return Document("sozd", "government", title, stage, card["url"], timestamp, meta)


class LegislationSource:
    name = "sozd"

    def __init__(
        self, http=http_get, pages_per_poll=3, window_days=7, history=False, clock=None
    ):
        self.http = http
        self.pages_per_poll = pages_per_poll
        self.window_days = window_days
        self.history = history
        self.clock = clock or (lambda: datetime.now(MOSCOW).date())

    def fetch(self, store):
        today = self.clock()
        prior = store.get_state(self.name)
        if prior.get("window_to"):
            start, end = map(
                date.fromisoformat, (prior["window_from"], prior["window_to"])
            )
            page = prior["page"]
        else:
            start = (
                date.fromisoformat(prior["through"]) - timedelta(days=1)
                if prior.get("through")
                else today - timedelta(days=self.window_days - 1)
            )
            end = min(today, start + timedelta(days=self.window_days - 1))
            page = 1
        documents = {}
        for _ in range(self.pages_per_poll):
            window = f"{start:%d.%m.%Y} - {end:%d.%m.%Y}"
            endpoint = (
                urljoin(HOMEPAGE, "oz/b")
                + "?"
                + urlencode({"b[MaxDate]": window, "page": page})
            )
            page_html = self.http(endpoint, timeout=15).decode("utf-8")
            parser = BillCards()
            parser.feed(page_html)
            if not parser.cards and not re.search(
                r"по вашему запросу ничего не найдено|Записей не найдено|<div[^>]*>Нет данных",
                page_html,
                re.I,
            ):
                raise ValueError(
                    "СОЗД вернула страницу без карточек и без признака пустой выдачи"
                )
            for raw in parser.cards:
                card = {k: " ".join(v.split()) for k, v in raw.items()}
                stage = card.get("stage", "")
                updated = card.get("updated") or card.get("registered", "")
                match = re.search(
                    r"(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?", updated
                )
                if not card.get("title") or not stage or not match:
                    raise ValueError(
                        "В карточке СОЗД отсутствует заголовок, стадия или дата"
                    )
                when = datetime.strptime(match.group(1), "%d.%m.%Y").date()
                if not start <= when <= end:
                    raise ValueError("СОЗД вернула карточку вне заданного диапазона")
                timestamp = when.isoformat() + (
                    f"T{match.group(2)}:00" if match.group(2) else ""
                )
                summary = document(
                    card,
                    stage,
                    timestamp,
                    "summary:" + short_hash(card["number"], timestamp, stage),
                )
                if self.history and not store.rows(
                    "SELECT 1 FROM raw_news WHERE id=?", (summary.id,)
                ):
                    for event in self.fetch_history(card, start, end):
                        documents[event.id] = event
                documents[summary.id] = summary
            if not any(n > page for n in parser.pages):
                store.set_state(self.name, {"through": end.isoformat()})
                return list(documents.values())
            page += 1
        store.set_state(
            self.name,
            {
                "window_from": start.isoformat(),
                "window_to": end.isoformat(),
                "page": page,
            },
        )
        return list(documents.values())

    def fetch_history(self, card, start, end):
        parser = BillHistory()
        parser.feed(self.http(card["url"], timeout=15).decode("utf-8"))
        if not parser.events:
            raise ValueError("История стадий карточки СОЗД недоступна")
        events = []
        for event in parser.events:
            when = datetime.fromisoformat(event["timestamp"]).date()
            stage = " ".join(" ".join(event["decision"]).split())
            if stage and start <= when <= end:
                events.append(
                    document(
                        card,
                        f"{event['number']} {stage}".strip(),
                        event["timestamp"],
                        event["id"],
                    )
                )
        return events

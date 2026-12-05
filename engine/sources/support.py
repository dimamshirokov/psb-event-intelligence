"""РМСП–ПП ФНС: решения о поддержке с оригинальными полями XML."""

import os
import re
import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree

from ..models import MOSCOW, Document, short_hash
from ..textutil import inn_is_valid
from .base import Source, http_request, ssl_context
from .integration import SourceUnavailable

PASSPORT = "https://www.nalog.gov.ru/opendata/7707329152-rsmppp/"
ARCHIVE = re.compile(
    r"https://file\.nalog\.ru/opendata/7707329152-rsmppp/data-(\d{8})-structure-\d{8}\.zip"
)
MAX_ARCHIVE = 900_000_000
MAX_MEMBER = 16_000_000


def _iso(value):
    try:
        return datetime.strptime(value, "%d.%m.%Y").date().isoformat()
    except (ValueError, TypeError):
        return None


class SupportSource(Source):
    name = "fns_support"

    def __init__(
        self,
        members_per_poll=5,
        window_days=45,
        clock=lambda: datetime.now(MOSCOW).date(),
    ):
        self.members = members_per_poll
        self.window = window_days
        self.clock = clock

    def snapshot(self, store):
        override = os.getenv("PSB_SUPPORT_ZIP")
        if override:
            path = Path(override)
            if path.stat().st_size > MAX_ARCHIVE:
                raise SourceUnavailable("degraded", "oversized_archive")
            return (
                path,
                f"{path.name}:{path.stat().st_size}:{path.stat().st_mtime_ns}",
                PASSPORT,
            )
        listing = http_request(PASSPORT, timeout=15).decode("utf-8", "replace")
        rows = list(ARCHIVE.finditer(listing))
        if not rows:
            raise SourceUnavailable("degraded", "archive_link_missing")
        url = max(rows, key=lambda match: match[1]).group()
        cache = Path(store.path).parent / "cache"
        cache.mkdir(exist_ok=True)
        path = cache / url.rsplit("/", 1)[1]
        if not path.exists():
            self._download(url, path)
        return path, path.name, url

    @staticmethod
    def _download(url, path):
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                with urlopen(url, timeout=35, context=ssl_context()) as response:
                    if (
                        response.geturl() != url
                        or int(response.headers.get("Content-Length") or 0)
                        > MAX_ARCHIVE
                    ):
                        raise SourceUnavailable("degraded", "archive_download_rejected")
                    total = 0
                    while block := response.read(1024 * 1024):
                        total += len(block)
                        if total > MAX_ARCHIVE:
                            raise SourceUnavailable("degraded", "oversized_archive")
                        tmp.write(block)
                tmp.flush()
                with zipfile.ZipFile(tmp.name) as archive:
                    if not archive.infolist():
                        raise SourceUnavailable("degraded", "empty_archive")
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def fetch(self, store):
        path, version, url = self.snapshot(store)
        state = store.get_state(self.name)
        start = state.get("member", 0) if state.get("version") == version else 0
        today = self.clock()
        cutoff = (today - timedelta(days=self.window)).isoformat()
        docs, stats = [], {"registry_rows": 0, "recent_decisions": 0, "outside_msp": 0}
        with zipfile.ZipFile(path) as archive:
            members = sorted(
                (m for m in archive.infolist() if m.filename.lower().endswith(".xml")),
                key=lambda member: member.filename,
            )
            batch = members[start : start + self.members]
            for member in batch:
                if member.file_size > MAX_MEMBER:
                    raise SourceUnavailable("degraded", "oversized_xml")
                with archive.open(member) as stream:
                    parser = ElementTree.iterparse(stream, events=("start", "end"))
                    _, root = next(parser)
                    for action, node in parser:
                        if action == "end" and node.tag == "Документ":
                            docs.extend(
                                self._records(
                                    node, url, store, cutoff, today.isoformat(), stats
                                )
                            )
                            root.remove(node)
        store.set_state(
            self.name,
            {
                "version": version,
                "member": start + len(batch),
                "members_total": len(members),
                "backfill": True,
                **stats,
            },
        )
        return docs

    def _records(self, node, url, store, cutoff, today, stats):
        business = node.find("СвЮЛ")
        person = node.find("СвФЛ")
        if business is not None:
            inn, ogrn = business.get("ИННЮЛ"), business.get("ОГРН")
        elif person is not None and person.get("ОГРНИП"):
            inn, ogrn = person.get("ИННФЛ"), person.get("ОГРНИП")
        else:
            return
        if not inn_is_valid(inn):
            return
        for decision in node.findall("СвПредПод"):
            stats["registry_rows"] += 1
            day, number = _iso(decision.get("ДатаПрин")), decision.get("НомерПод")
            if not day or not number or not cutoff <= day <= today:
                continue
            stats["recent_decisions"] += 1
            company = store.company(inn)
            if not company or not company.get("is_msp"):
                stats["outside_msp"] += 1
                continue
            ended = _iso(decision.get("ДатаПрекр"))
            kind = decision.find("ВидПод")
            kind_name = kind.get("НаимВид") if kind is not None else None
            raw_xml = ElementTree.tostring(decision, encoding="unicode").strip()
            yield Document(
                self.name,
                "registry",
                f"Запись о поддержке ФНС № {number}",
                raw_xml,
                url,
                day,
                {
                    "observation": "support_terminated" if ended else "support_awarded",
                    "backfill": True,
                    "record_id": short_hash(number, inn, raw_xml),
                    "support_number": number,
                    "inn": inn,
                    "ogrn": ogrn,
                    "decision_date": day,
                    "termination_date": ended,
                    "kind": kind_name,
                    "authority": decision.get("НаимОрг"),
                    "source_document": node.get("ИдДок"),
                },
            )

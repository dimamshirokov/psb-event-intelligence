"""Порционный импорт опубликованной ФНС задолженности. Курсор — XML-файл внутри снимка."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree

from ..models import Document
from .base import http_request, ssl_context

PASSPORT = "https://www.nalog.gov.ru/opendata/7707329152-debtam/"
ARCHIVE = re.compile(
    r"https://file\.nalog\.ru/opendata/7707329152-debtam/data-(\d{8})-structure-\d{8}\.zip"
)


class DebtSource:
    name = "fns_debt"

    def __init__(self, members_per_poll=1):
        self.members = members_per_poll

    def snapshot(self, store):
        override = os.getenv("PSB_DEBT_ZIP")
        if override:
            path = Path(override)
            return (
                path,
                PASSPORT,
                f"{path.name}:{path.stat().st_size}:{path.stat().st_mtime_ns}",
            )
        html = http_request(PASSPORT, timeout=20).decode("utf-8", "replace")
        matches = list(ARCHIVE.finditer(html))
        if not matches:
            raise ValueError("На странице набора ФНС нет ссылки на ZIP")
        url = max(matches, key=lambda match: match.group(1)).group()
        cache = Path(store.path).parent / "cache"
        cache.mkdir(exist_ok=True)
        path = cache / url.rsplit("/", 1)[1]
        if not path.exists():
            with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
                try:
                    with urlopen(url, timeout=45, context=ssl_context()) as src:
                        shutil.copyfileobj(src, tmp)
                    tmp.flush()
                    with zipfile.ZipFile(tmp.name) as archive:
                        if not archive.namelist():
                            raise ValueError("Пустой архив ФНС")
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        return path, url, path.name

    def fetch(self, store):
        if not store.rows("SELECT 1 FROM companies WHERE is_msp=1 LIMIT 1"):
            return []
        path, url, version = self.snapshot(store)
        state = store.get_state(self.name)
        start = state.get("member", 0) if state.get("version") == version else 0
        docs = []
        with zipfile.ZipFile(path) as archive:
            names = sorted(n for n in archive.namelist() if n.lower().endswith(".xml"))
            for name in names[start : start + self.members]:
                with archive.open(name) as stream:
                    for _, node in ElementTree.iterparse(stream):
                        if node.tag != "Документ":
                            continue
                        org = node.find("СведНП")
                        if org is not None:
                            inn = org.get("ИННЮЛ")
                            company = store.company(inn)
                            if company and company.get("is_msp"):
                                doc = self.document(node, org, url)
                                if doc:
                                    docs.append(doc)
                        node.clear()
        store.set_state(
            self.name,
            {
                "version": version,
                "member": min(start + self.members, len(names)),
                "members_total": len(names),
                "url": url,
            },
        )
        return docs

    def document(self, node, org, url):
        total = sum(
            Decimal(x.attrib["ОбщСумНедоим"]) for x in node.findall("СведНедоим")
        )
        if total <= 0:
            return None
        inn, company = org.attrib["ИННЮЛ"], org.attrib["НаимОрг"]
        observed = (
            datetime.strptime(node.attrib["ДатаСост"], "%d.%m.%Y").date().isoformat()
        )
        published = (
            datetime.strptime(node.attrib["ДатаДок"], "%d.%m.%Y").date().isoformat()
        )
        evidence = ElementTree.tostring(node, encoding="unicode").strip()
        return Document(
            self.name,
            "registry",
            f"Сведения ФНС о задолженности {company} на {observed}",
            f"{company} (ИНН {inn}): общая сумма задолженности по данным ФНС на {observed} — {total} руб.\n{evidence}",
            url,
            published,
            {
                "event_type": "TAX_PROBLEM",
                "event_date": observed,
                "company": company,
                "inn": inn,
                "ref": node.attrib["ИдДок"],
                "amount": float(total),
                "quote": evidence,
            },
        )

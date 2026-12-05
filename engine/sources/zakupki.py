"""ЕИС «Закупки» (zakupki.gov.ru): заключённые контракты 44-ФЗ / 223-ФЗ → победитель с ИНН.

1. RSS реестра контрактов (``/epz/contract/search/rss.html`` с фильтрами) даёт реестровый
   номер, заказчика, цену и ссылку на карточку, но не поставщика.
2. Карточка контракта (``common-info.html``) содержит «Информацию о поставщиках» с ИНН,
   предмет контракта и способ определения поставщика.

Конкурентная процедура (аукцион, конкурс, запрос котировок/предложений) → TENDER_WIN
(уточняется до CONSTRUCTION_TENDER_WIN по предмету), контракт с единственным поставщиком →
NEW_CONTRACT. Реестровый номер контракта — ``ref`` для дедупликации.

TLS: сайт ЕИС подписан корневым сертификатом НУЦ Минцифры «Russian Trusted Root CA».
Он лежит в data/certs/ и используется только в запросах этого коннектора (см. README).
"""
from __future__ import annotations

import html as htmllib
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

from ..models import Document, now_iso
from ..store import Store
from ..textutil import inn_is_valid
from .base import RateLimiter, Source, http_request
from .integration import SourceUnavailable

ROOT = Path(__file__).resolve().parents[2]
BASE = "https://zakupki.gov.ru"
RU_ROOT_CA = ROOT / "data" / "certs" / "russian_trusted_root_ca.pem"
_TAG_RE = re.compile(r"<[^>]+>")
_COMPETITIVE = re.compile(r"аукцион|конкурс|котиров|запрос предложени|отбор", re.I)


def _rub(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return float(re.sub(r"[^\d,.]", "", s).replace(",", "."))
    except ValueError:
        return None


def _fmt(v: float | None) -> str:
    return f"{v:,.2f}".replace(",", "\u00a0").replace(".", ",") if v else "не указана"


def parse_contracts_rss(raw: bytes) -> list[dict]:
    """[{reg, url, customer, price, published_at}] из RSS реестра контрактов."""
    out = []
    for item in ET.fromstring(raw).iter("item"):
        desc = htmllib.unescape(item.findtext("description") or "")
        text = " ".join(_TAG_RE.sub(" ", desc).split())
        text = text.split("Найденный результат:", 1)[-1]  # до этого — параметры поиска («Цена контракта: от 1 000 000»)
        reg = re.search(r"Номер реестровой записи контракта:\s*(\d+)", text)
        link = item.findtext("link") or ""
        if not reg:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "").isoformat()
        except (TypeError, ValueError):
            published = now_iso()
        price = re.search(r"Цена контракта:\s*([\d\s ,]+)", text)
        out.append({
            "reg": reg.group(1), "url": link if link.startswith("http") else BASE + link,
            "customer": (item.findtext("author") or "").strip(), "price": _rub(price.group(1)) if price else None,
            "published_at": published,
        })
    return out


def parse_contract_card(raw: str) -> dict:
    """Поставщик (название, ИНН), предмет, цена, способ определения поставщика из карточки контракта."""
    t = htmllib.unescape(_TAG_RE.sub("|", raw))
    t = re.sub(r"\s*\|[\s|]*", "|", t)

    def field(label: str) -> str | None:
        m = re.search(re.escape(label) + r"[^|]*\|([^|]+)", t)
        return m.group(1).strip() if m else None

    supplier, inn = None, None
    i = t.find("Информация о поставщиках")
    if i >= 0:
        block = t[i : i + 3000]
        m = re.search(r"\|([^|]{3,400})\|(?:Является обособленным подразделением[^|]*\|)?ИНН:?\|(\d{10}|\d{12})\|",
                      block)
        if m:
            supplier, inn = m.group(1).strip(), m.group(2)
    return {
        "supplier": supplier, "inn": inn, "subject": field("Предмет контракта"),
        "price": _rub(field("Цена контракта")), "method": field("Способ определения поставщика"),
        "concluded": field("Дата заключения контракта"),
    }


class ZakupkiContractsSource(Source):
    def __init__(self, name: str = "zakupki", url: str = BASE + "/epz/contract/search/rss.html",
                 per_poll: int = 60, min_amount: float = 1_000_000, http=http_request,
                 cafile: Path | str | None = RU_ROOT_CA) -> None:
        self.name = name
        self.url = url
        self.per_poll = per_poll
        self.min_amount = min_amount
        self.http = http
        self.cafile = str(cafile) if cafile else None
        self.limiter = RateLimiter(1.5)

    def _get(self, url: str) -> bytes:
        if self.cafile and not Path(self.cafile).exists():
            raise FileNotFoundError(f"нет корневого сертификата Минцифры: {self.cafile} (см. README)")
        body = self.http(url, cafile=self.cafile, limiter=self.limiter, timeout=60)
        if body[:200].lstrip().lower().startswith(b"<!doctype html") and "не робот".encode() in body[:2000]:
            # ЕИС включил антибот-проверку (proof-of-work в браузере). Обходить её не будем.
            raise SourceUnavailable("blocked_access", "access_check")
        return body

    def fetch(self, store: Store) -> list[Document]:
        state = store.get_state(self.name)
        seen: list[str] = state.get("seen", [])
        seen_set = set(seen)
        items = [c for c in parse_contracts_rss(self._get(self.url))
                 if c["reg"] not in seen_set and (c["price"] or 0) >= self.min_amount]
        docs, failed = [], 0
        for c in items[: self.per_poll]:
            try:
                card = parse_contract_card(self._get(c["url"]).decode("utf-8", "ignore"))
            except Exception as exc:
                failed += 1
                state["last_error"] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            seen.append(c["reg"])
            if not card["inn"] or not inn_is_valid(card["inn"]):
                failed += 1
                continue
            competitive = bool(card["method"] and _COMPETITIVE.search(card["method"]))
            amount = card["price"] or c["price"]
            subject = card["subject"] or "предмет не указан"
            docs.append(Document(
                source="zakupki", source_type="procurement", url=c["url"], published_at=c["published_at"],
                title=(f"{'Победа в закупке' if competitive else 'Контракт с единственным поставщиком'}: "
                       f"{card['supplier']} — «{subject[:150]}»"),
                text=(f"Контракт № {c['reg']} заключён {card['concluded'] or ''} с заказчиком "
                      f"{c['customer']}. Поставщик: {card['supplier']}, ИНН {card['inn']}. "
                      f"Предмет: {subject}. Цена контракта {_fmt(amount)} руб. "
                      f"Способ определения поставщика: {card['method'] or 'не указан'}."),
                meta={"event_type": "TENDER_WIN" if competitive else "NEW_CONTRACT", "inn": card["inn"],
                      "company": card["supplier"], "amount": amount, "ref": c["reg"]},
            ))
        state["seen"] = seen[-5000:]
        state["last_poll"] = {"rss_new": len(items), "cards": min(len(items), self.per_poll), "failed": failed}
        store.set_state(self.name, state)
        return docs

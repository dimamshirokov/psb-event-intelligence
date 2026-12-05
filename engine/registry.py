"""Загрузка реестра МСП: CSV прототипа или открытые данные ФНС (XML / ZIP с XML).

Открытый набор ФНС «Единый реестр субъектов МСП»: https://www.nalog.gov.ru/opendata/7707329152-rsmp/
Каждый <Документ> содержит ОргВклМСП (ЮЛ) или ИПВклМСП (ИП), КатСубМСП, СведМН (регион),
СвОКВЭД/СвОКВЭДОсн. Парсер потоковый (iterparse), поэтому выдерживает полный реестр (~6 млн записей).
"""
from __future__ import annotations

from contextlib import nullcontext
import csv
import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Iterator

from .store import Store
from .sources.fns import pretty_name  # одно форматирование названий для ЕГРЮЛ и реестра
from .textutil import norm_company

CATEGORY = {"1": "микро", "2": "малое", "3": "среднее"}


def _row(**kw) -> dict:
    kw["norm_name"] = norm_company(kw.get("name") or "")
    official = norm_company(kw.get("legal_name") or "")
    kw["norm_legal_name"] = official if official and official != kw["norm_name"] else None
    kw.setdefault("status", "active")
    return kw


def read_csv(path: Path) -> Iterator[dict]:
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r["employees"] = int(r["employees"]) if r.get("employees") else None
            yield _row(**{k: (v or None) for k, v in r.items()})


def _region(el) -> str | None:
    """<Регион Тип="обл." Наим="Ленинградская"/> → «Ленинградская область»; г. Москва → «Г.Москва» (как в ЕГРЮЛ)."""
    if el is None:
        return None
    name, kind = el.get("Наим") or "", (el.get("Тип") or "").strip(". ").lower()
    full = {"обл": "область", "край": "край", "респ": "Республика", "ао": "автономный округ",
            "аобл": "автономная область", "г": "г."}.get(kind, kind)
    if full == "Республика":
        return f"Республика {name}"
    if full == "г.":
        return f"Г.{name}"
    return f"{name} {full}".strip()


def _date(d: str | None) -> str | None:
    if not d or len(d) != 10:
        return None
    return f"{d[6:]}-{d[3:5]}-{d[:2]}"


def _parse_fns_xml(stream) -> Iterator[dict]:
    """Документы файла открытых данных «Единый реестр субъектов МСП» (структура 4.06, 2026)."""
    for _, el in ET.iterparse(stream, events=("end",)):
        if el.tag != "Документ":
            continue
        org, ip = el.find("ОргВклМСП"), el.find("ИПВклМСП")
        okved = el.find("СвОКВЭД/СвОКВЭДОсн")
        extra = [o.get("КодОКВЭД") for o in el.findall("СвОКВЭД/СвОКВЭДДоп")][:20]
        if org is not None:
            inn, ogrn = org.get("ИННЮЛ"), org.get("ОГРН")
            name = pretty_name(org.get("НаимОргСокр") or org.get("НаимОрг") or "")
        elif ip is not None:
            fio = ip.find("ФИОИП")
            inn, ogrn = ip.get("ИННФЛ"), ip.get("ОГРНИП")
            name = "ИП " + " ".join(filter(None, (fio.get("Фамилия"), fio.get("Имя"), fio.get("Отчество")))) \
                if fio is not None else inn
        else:
            el.clear()
            continue
        ssch = el.get("ССЧР")
        yield _row(
            inn=inn, ogrn=ogrn, name=name, legal_name=org.get("НаимОрг") if org is not None else None, okved=okved.get("КодОКВЭД") if okved is not None else None,
            okved_extra=",".join(filter(None, extra)) or None, region=_region(el.find("СведМН/Регион")),
            msp_category=CATEGORY.get(el.get("КатСубМСП", ""), None), reg_date=None,
            employees=int(ssch) if ssch and ssch.isdigit() else None, founder_inn=None,
            is_msp=1, origin="registry", checked_at=_date(el.get("ДатаСост")),
        )
        el.clear()


def read_fns(path: Path) -> Iterator[dict]:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith(".xml"):
                    with z.open(n) as f:
                        yield from _parse_fns_xml(io.BufferedReader(f))
    else:
        with open(path, "rb") as f:
            yield from _parse_fns_xml(f)


def load(store: Store, path: str | Path, batch: int = 20000, progress=None, *, complete_snapshot=False) -> int:
    """Пополнить реестр или атомарно сверить состав МСП по полному снимку."""
    path = Path(path)
    rows = read_csv(path) if path.suffix == ".csv" else read_fns(path)
    total = 0

    def save(buf):
        if complete_snapshot:
            store.db.executemany("INSERT OR IGNORE INTO snapshot_inns VALUES (?)", ((r["inn"],) for r in buf))
        return store.upsert_companies(buf, registry_snapshot=True)

    with store.transaction() if complete_snapshot else nullcontext():
        if complete_snapshot:
            store.db.execute("CREATE TEMP TABLE snapshot_inns (inn TEXT PRIMARY KEY) WITHOUT ROWID")
        buf = []
        for record in rows:
            buf.append(record)
            if len(buf) >= batch:
                total += save(buf)
                buf.clear()
                if progress:
                    progress(total)
        if buf:
            total += save(buf)
        if complete_snapshot:
            if not total:
                raise ValueError("Полный снимок МСП пуст")
            store.db.execute("UPDATE companies SET was_msp=1,is_msp=0 WHERE is_msp=1 AND inn NOT IN"
                             " (SELECT inn FROM snapshot_inns)")
            store.db.execute("DROP TABLE snapshot_inns")
    store.requeue_registry_matches()
    from .models import now_iso

    store.set_state("msp_registry", {"loaded_at": now_iso(), "rows_imported": total,
                                    "complete_snapshot": complete_snapshot})
    return total

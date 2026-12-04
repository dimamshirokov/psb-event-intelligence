"""Нормализация русского текста, ИНН, суммы, названия компаний."""
from __future__ import annotations

import re

_ORG_FORMS = (
    r"общество с ограниченной ответственностью|акционерное общество|публичное акционерное общество|"
    r"индивидуальный предприниматель|ооо|пао|нао|зао|оао|ао|ип"
)
_ORG_FORM_RE = re.compile(rf"(?<![а-яa-z])({_ORG_FORMS})(?![а-яa-z])")
_NON_WORD_RE = re.compile(r"[^0-9a-zа-я]+")
_INN_RE = re.compile(r"(?<!\d)(\d{10}|\d{12})(?!\d)")
_QUOTED_RE = re.compile(r"[«\"“]([^»\"”]{2,80})[»\"”]")
# название в кавычках после организационной формы или «родового» слова: ООО «Ромашка», компания «Х»
_ORG_CUE = (
    r"ООО|АО|ПАО|ЗАО|ОАО|НАО|АНО|ГК|МКК|МФК|ТД|НПО|НПП|ПК|СПК|"
    r"[Гг]рупп\w* компаний|[Кк]омпани\w*|[Хх]олдинг\w*|[Аа]грохолдинг\w*|[Зз]авод\w*|[Фф]ирм\w*|"
    r"[Пп]редприяти\w*|[Зз]астройщик\w*|[Дд]евелопер\w*|[Пп]роизводител\w*|[Рр]итейлер\w*|[Сс]ет[ьи]|"
    r"[Оо]ператор\w*|[Кк]онцерн\w*|[Кк]орпораци\w*|[Пп]оставщик\w*|[Пп]одрядчик\w*|[Пп]ерев[оа]зчик\w*|"
    r"[Ии]нтегратор\w*|[Дд]истрибьютор\w*|[Сс]тартап\w*|[Пп]роизводств\w*|[Фф]абрик\w*|[Кк]омбинат\w*"
)
_ORG_NAME_RE = re.compile(rf"(?<![А-Яа-яЁё])(?:{_ORG_CUE})\s+[«\"“„]([^»\"”“]{{2,80}})[»\"”“]")
_AMOUNT_RE = re.compile(
    r"(\d[\d\s ]*(?:[.,]\d+)?)\s*(трлн|млрд|млн|тыс)\.?\s*(?:руб|₽|рублей)", re.IGNORECASE
)
_MULT = {"трлн": 1e12, "млрд": 1e9, "млн": 1e6, "тыс": 1e3}


def norm(text: str) -> str:
    """Нижний регистр, ё→е, неразрывные пробелы → пробел."""
    return (text or "").lower().replace("ё", "е").replace(" ", " ")


def norm_company(name: str) -> str:
    """«ООО "АэроДеталь-М"» → "аэродеталь м" — ключ для сопоставления с реестром."""
    s = _ORG_FORM_RE.sub(" ", norm(name))
    return " ".join(_NON_WORD_RE.sub(" ", s).split())


def inn_is_valid(inn: str) -> bool:
    """Проверка контрольных разрядов ИНН (10 знаков — ЮЛ, 12 — ИП/ФЛ)."""
    if not inn or not inn.isdigit() or len(inn) not in (10, 12):
        return False
    d = [int(c) for c in inn]

    def check(coeffs: list[int]) -> int:
        return sum(c * x for c, x in zip(coeffs, d)) % 11 % 10

    if len(inn) == 10:
        return check([2, 4, 10, 3, 5, 9, 4, 6, 8]) == d[9]
    return (
        check([7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == d[10]
        and check([3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8]) == d[11]
    )


def find_inns(text: str) -> list[str]:
    return [m for m in _INN_RE.findall(text or "") if inn_is_valid(m)]


def find_quoted(text: str) -> list[str]:
    return [m.strip() for m in _QUOTED_RE.findall(text or "")]


def find_org_names(text: str) -> list[str]:
    """Названия, которые точно относятся к организации: «ООО „Х“», «компания „Х“», «завод „Х“»."""
    out: list[str] = []
    for m in _ORG_NAME_RE.findall(text or ""):
        m = m.strip()
        if m and m not in out:
            out.append(m)
    return out


_REGION_KIND = {"область": r"обл", "край": r"кра", "округ": r"округ"}


def region_mentioned(region: str, text: str) -> bool:
    """Регион назван в тексте явно: «Тульская область» ↔ «в Тульской области», «Башкортостан».

    Города федерального значения не считаются: «Москва» есть почти в каждой новости
    (Мосбиржа, московский офис) и не различает тёзок."""
    words = norm(region).replace("(", " ").replace(")", " ").split()
    t = norm(text)
    if not words or words[0].startswith("г.") or "федерального значения" in norm(region):
        return False
    if words[-1] in _REGION_KIND and len(words) >= 2:  # «Тульская область» → «тульск\w* обл»
        stem = words[0][:-2]
        return re.search(rf"\b{re.escape(stem)}\w* {_REGION_KIND[words[-1]]}", t) is not None
    if words[0] == "республика" and len(words) >= 2:  # «Республика Башкортостан» → «башкортостан»
        return words[1][:7] in t
    return False


def find_amount(text: str) -> float | None:
    """Самая крупная сумма в тексте, в рублях («1,2 млрд руб.» → 1.2e9)."""
    best = None
    for num, unit in _AMOUNT_RE.findall(text or ""):
        try:
            value = float(num.replace(" ", "").replace(" ", "").replace(",", ".")) * _MULT[unit.lower()]
        except ValueError:
            continue
        best = value if best is None else max(best, value)
    return best


def fmt_rub(value: float | None) -> str:
    if not value:
        return ""
    for unit, mult in (("трлн", 1e12), ("млрд", 1e9), ("млн", 1e6), ("тыс", 1e3)):
        if value >= mult:
            return f"{value / mult:.1f}".rstrip("0").rstrip(".") + f" {unit} ₽"
    return f"{value:.0f} ₽"


def regional_scope(text: str) -> list[str]:
    """Явные географические ограничения программы, включая падежные формы."""
    pattern = (r"\b(?:[а-я-]+(?:ск|цк|жск|шск)[а-я]*\s+(?:кра[йяе]|област[ьи])"
               r"|республик[аеиуы]\s+[а-я-]+|[а-я-]+\s+автономн\w*\s+округ\w*)\b")
    regions = re.findall(pattern, norm(text))
    cities = re.findall(r"(?:в|для предприятий|на территории)\s+(москв[аые]|санкт-петербург[ае]?|севастопол[ьяе])\b", norm(text))
    return list(dict.fromkeys(regions + cities))


def region_matches(region: str, target: str) -> bool:
    region = norm(region).removeprefix("г.").strip()
    target = norm(target).removeprefix("г.").strip()
    if region == norm(target) or region_mentioned(region, target):
        return True
    roots = ("москв", "санкт-петербург", "севастопол")
    return any(region.startswith(root) and norm(target).startswith(root) and " " not in region and " " not in target for root in roots)

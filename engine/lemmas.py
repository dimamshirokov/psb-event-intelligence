"""Русская лемматизация для тематического корпуса (ТЗ 2.0, 4.1).

Основной путь — pymorphy3 (MIT), если установлен в окружении проекта: словарная нормальная форма
(«открыла» → «открыть», «цеха» → «цех»). Без него — отсечение окончаний и общая основа из пяти букв: слова
одного корня совпадают (возможны лишние совпадения), но это не лемма, и в отчётах указывается фактический режим (`engine`)."""
from __future__ import annotations

import re
from functools import lru_cache

try:  # необязательная зависимость
    import pymorphy3
    _MORPH = pymorphy3.MorphAnalyzer()
    ENGINE = f"pymorphy3 {pymorphy3.__version__}"
except ImportError:  # pragma: no cover - проверяется тестом без библиотеки
    _MORPH = None
    ENGINE = "suffix_stemmer"

WORD = re.compile(r"[а-яёa-z]+(?:-[а-яёa-z]+)?", re.IGNORECASE)
SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")
_ENDINGS = sorted("""ировавшимися ировавшихся ировавшими ировавшего ировавшему ировавшая ировавшее ировавшие
ировали ировала ировало ировать ируется ируются иться ться ешься ется ются ились илась илось ился
ыми ими ого его ому ему ой ей ую юю ая яя ое ее ые ие ых их ом ем ам ям ах ях ами ями ов ев ия ие ий
ла ло ли ть ти ет ит ут ют ат ят ешь ишь ем им ете ите а я о е и ы у ю ь й""".split(), key=len, reverse=True)


def available() -> bool:
    return _MORPH is not None


@lru_cache(maxsize=200_000)
def lemma(word: str) -> str:
    word = word.lower().replace("ё", "е")
    if _MORPH is not None:
        return _MORPH.parse(word)[0].normal_form.replace("ё", "е")
    for ending in _ENDINGS:
        if len(word) - len(ending) >= 3 and word.endswith(ending):
            word = word[: -len(ending)]
            break
    return word[:5]  # общая основа из 5 букв: «планирует»/«планировать», «открыла»/«открыть»


def tokens(text: str) -> list[str]:
    return [lemma(w) for w in WORD.findall(text or "")]


def sentences(text: str) -> list[str]:
    return [s.strip() for s in SENTENCE.split(text or "") if s.strip()]


def normalize_terms(terms) -> set[str]:
    """Слова словаря приводятся тем же способом, что и текст (иначе без pymorphy3 не совпадут)."""
    return {lemma(t) for t in terms}

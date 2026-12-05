"""Изменение распределения сопоставимых числовых рядов: River ADWIN (BSD-3-Clause, online-ml/river) и
простой исторический baseline (ТЗ 2.0, 4.2). Необязательный адаптер вне критического пути.

Ряд — одна метрика одного ИНН из полных сопоставимых снимков (`metric_observations`): число активных
вакансий полного снимка «Работы России», число и сумма новых контрактов за равные периоды. Пропуск — не
ноль: неполный снимок в ряд не попадает. Состояние детектора не хранится в pickle: оно детерминированно
восстанавливается повтором (replay) сохранённого ряда с теми же параметрами, версия параметров
записывается в результат.

Сигнал ADWIN означает изменение распределения ряда, а не доказанное расширение или риск."""
from __future__ import annotations

from statistics import mean

try:  # необязательная зависимость
    from river import __version__ as VERSION
    from river.drift import ADWIN
    IMPORT_ERROR = None
except ImportError as exc:  # pragma: no cover
    ADWIN, VERSION, IMPORT_ERROR = None, None, str(exc)

SCHEMA = """CREATE TABLE IF NOT EXISTS metric_observations (
    inn TEXT NOT NULL, metric TEXT NOT NULL, observed_at TEXT NOT NULL, value REAL NOT NULL,
    source TEXT NOT NULL, basis TEXT, PRIMARY KEY (inn, metric, observed_at)
)"""
PARAMS = {"delta": 0.002, "clock": 1, "grace_period": 5, "min_window_length": 2}
BASELINE = {"window": 3, "min_delta": 3, "min_growth": 0.3}


def available() -> bool:
    return ADWIN is not None


def ensure(store) -> None:
    store._x(SCHEMA)


def observe(store, inn: str, metric: str, observed_at: str, value: float, source: str, basis: str) -> None:
    """Добавить точку полного сопоставимого снимка; повтор той же точки не создаёт дубль."""
    ensure(store)
    store._x("INSERT OR IGNORE INTO metric_observations VALUES (?,?,?,?,?,?)",
             (inn, metric, observed_at, float(value), source, basis))


def series(store, inn: str, metric: str) -> list[dict]:
    ensure(store)
    return store.rows("SELECT observed_at, value, source, basis FROM metric_observations WHERE inn=? AND metric=? "
                      "ORDER BY observed_at", (inn, metric))


def baseline(values: list[float], cfg: dict = BASELINE) -> dict:
    """Среднее последних window точек против предыдущих window точек: порог роста и абсолютной разницы."""
    w = cfg["window"]
    if len(values) < 2 * w:
        return {"status": "insufficient_history", "points": len(values)}
    before, after = mean(values[-2 * w:-w]), mean(values[-w:])
    change = after - before
    hit = abs(change) >= max(cfg["min_delta"], abs(before) * cfg["min_growth"])
    return {"status": "change_detected" if hit else "no_change", "before": round(before, 3), "after": round(after, 3),
            "direction": "up" if change > 0 else "down" if change < 0 else "flat", "params": dict(cfg)}


def adwin(values: list[float], params: dict = PARAMS) -> dict:
    """Повтор ряда через river.drift.ADWIN: индексы точек изменения и средние до/после последней из них."""
    if not available():
        return {"status": "unavailable", "reason": IMPORT_ERROR}
    if len(values) < params["grace_period"] + params["min_window_length"]:
        return {"status": "insufficient_history", "points": len(values), "library": f"river {VERSION}"}
    detector = ADWIN(**params)
    points, widths = [], []
    for i, value in enumerate(values):
        detector.update(value)
        if detector.drift_detected:
            points.append(i)
            widths.append(int(detector.width))  # окно после сжатия — точки нового распределения
    result = {"status": "change_detected" if points else "no_change", "change_points": points,
              "library": f"river {VERSION}", "params": dict(params), "estimation": round(detector.estimation, 3)}
    if points:
        start = points[-1] - widths[-1] + 1
        before, after = values[:start] or values[:1], values[start:]
        result.update(before=round(mean(before), 3), after=round(mean(after), 3),
                      direction="up" if mean(after) > mean(before) else "down")
    return result


def assess(store, inn: str, metric: str) -> dict:
    """Оценка ряда обоими способами с метрикой, датами, значениями и основанием — для радара."""
    rows = series(store, inn, metric)
    values = [r["value"] for r in rows]
    return {"inn": inn, "metric": metric, "points": len(values),
            "period": [rows[0]["observed_at"], rows[-1]["observed_at"]] if rows else None,
            "last_value": values[-1] if values else None, "sources": sorted({r["source"] for r in rows}),
            "basis": sorted({r["basis"] for r in rows if r["basis"]}),
            "adwin": adwin(values), "baseline": baseline(values),
            "meaning": "изменение распределения ряда; не доказывает расширение или риск"}

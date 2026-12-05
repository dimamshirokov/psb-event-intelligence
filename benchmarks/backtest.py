"""Историческая проверка гипотез (ТЗ 2.0, раздел 8; подход проверки по срезу — по материалам Trend Signals
и кейса Газпромбанк.Тех, своя реализация для МСП). Это симуляция, а не реальное обнаружение в прошлом.

На дату среза C берутся только документы, полученные к C (`fetched_at <= C`), и подтверждённые продуктовые
события из них — гипотезы. В горизонте (C, C + H] ищутся последующие события того же ИНН из других
документов: подтверждения (того же семейства), опровержения (расторжение, ликвидация, банкротство), иначе
pending. Pending не считается отрицательным. Статус МСП на дату среза в данных отсутствует, поэтому он не
используется для отбора (иначе в прошлое попадает сегодняшний реестр).

    .venv/bin/python -m benchmarks.backtest --db <копия БД> --cutoff 2026-11-25 --horizon 10
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date, timedelta
from statistics import median

FAMILIES = {
    "expansion": {"BRANCH_OPENING", "CAPITAL_INVESTMENT", "EQUIPMENT_PURCHASE", "FLEET_EXPANSION", "HIRING_GROWTH",
                  "EARLY_RESIDENCY", "NEW_SALES_CHANNEL"},
    "contract": {"NEW_CONTRACT", "TENDER_WIN", "CONSTRUCTION_TENDER_WIN"},
    "funding": {"PUBLIC_FUNDING", "SUPPORT_PARTICIPATION"},
    "trade": {"FOREIGN_TRADE"},
}
REFUTING = {"CONTRACT_TERMINATION", "LIQUIDATION", "BANKRUPTCY"}


def family(event_type: str) -> str | None:
    return next((name for name, kinds in FAMILIES.items() if event_type in kinds), None)


def backtest(db: sqlite3.Connection, cutoff: str, horizon_days: int) -> dict:
    db.row_factory = sqlite3.Row
    end = (date.fromisoformat(cutoff) + timedelta(days=horizon_days)).isoformat()
    rows = [dict(r) for r in db.execute(
        """SELECT e.id, e.inn, e.event_type, e.raw_id, substr(COALESCE(r.published_at, e.event_date),1,10) published,
                  date(r.fetched_at) fetched, r.url
           FROM company_events e JOIN raw_news r ON r.id=e.raw_id
           WHERE e.is_valid=1 AND e.inn IS NOT NULL AND e.parent_id IS NULL ORDER BY r.fetched_at, e.id""")]
    latest = max((r["fetched"] for r in rows), default=None)
    known = [r for r in rows if r["fetched"] <= cutoff and family(r["event_type"])]
    hypotheses: dict[tuple, dict] = {}
    for r in known:  # первое обнаружение на ИНН и семейство событий
        hypotheses.setdefault((r["inn"], family(r["event_type"])), {
            "inn": r["inn"], "family": family(r["event_type"]), "first_detected_at": r["fetched"],
            "published_at": r["published"], "evidence": r["url"], "raw_ids": set()})["raw_ids"].add(r["raw_id"])
    later = [r for r in rows if cutoff < r["fetched"] <= end]
    out = []
    for h in hypotheses.values():
        confirm = [r for r in later if r["inn"] == h["inn"] and family(r["event_type"]) == h["family"]
                   and r["raw_id"] not in h["raw_ids"]]
        refute = [r for r in later if r["inn"] == h["inn"] and r["event_type"] in REFUTING]
        status = "refuted" if refute else "confirmed" if confirm else "pending"
        item = {k: v for k, v in h.items() if k != "raw_ids"} | {"status": status, "simulation": True}
        if confirm:
            item["confirmation_at"] = confirm[0]["fetched"]
            item["lead_time_days"] = (date.fromisoformat(confirm[0]["fetched"]) - date.fromisoformat(h["first_detected_at"])).days
        out.append(item)
    resolved = [h for h in out if h["status"] != "pending"]
    confirmed = [h for h in out if h["status"] == "confirmed"]
    complete = bool(latest and latest >= end)
    return {
        "cutoff": cutoff, "horizon_days": horizon_days, "horizon_end": end, "data_until": latest,
        "horizon_covered_by_data": complete, "simulation": True,
        "hypotheses": len(out), "confirmed": len(confirmed), "refuted": sum(h["status"] == "refuted" for h in out),
        "pending": sum(h["status"] == "pending" for h in out),
        "confirmation_rate_among_resolved": round(len(confirmed) / len(resolved), 3) if resolved else None,
        "median_lead_time_days": median([h["lead_time_days"] for h in confirmed]) if confirmed else None,
        "msp_status_as_of": "unavailable — не использовался для отбора",
        "items": out,
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--horizon", type=int, default=30)
    parser.add_argument("--out")
    args = parser.parse_args(argv)
    db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    result = backtest(db, args.cutoff, args.horizon)
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if args.out:
        open(args.out, "w", encoding="utf-8").write(text)
    print(json.dumps({k: v for k, v in result.items() if k != "items"}, ensure_ascii=False))


if __name__ == "__main__":
    main()

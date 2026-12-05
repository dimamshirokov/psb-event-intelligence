"""Сверка активных риск-сигналов (ТЗ, разделы 39 и 40.63) на копии снимка рабочей базы.

Часть A — проверки самого снимка: уникальность, ИНН (контрольная сумма и совпадение с XML ФНС),
сумма и дата против исходного XML, ссылка, цитата в тексте документа, принадлежность к МСП,
соответствие правилу rules.yaml, дубли, баллы и рекомендации.
Часть B — регрессия: та же копия пересчитывается текущим кодом (все документы заново, без сети и LLM),
и набор рисков сравнивается с исходным по ключу (ИНН, ИдДок ФНС).

    python -m benchmarks.reconcile_risks --snapshot data/nekit_snapshot.db --out output/risk-reconciliation

Исходный файл не меняется: часть B работает на отдельной копии в --out.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import time
from datetime import date
from pathlib import Path

import yaml

from engine.stages.validator import quote_found
from engine.textutil import inn_is_valid

ROOT = Path(__file__).resolve().parents[1]
RISK_SQL = ("SELECT t.*, e.quote, e.url, e.amount, e.event_date AS ev_date, e.status AS ev_status, e.is_valid, "
            "e.ref, e.raw_id, e.source, r.title AS raw_title, r.text AS raw_text "
            "FROM triggers t JOIN company_events e ON e.id = t.event_id LEFT JOIN raw_news r ON r.id = e.raw_id "
            "WHERE t.kind='risk' AND t.status='active'")


def rows(db: Path, sql: str, args=()) -> list[dict]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def xml_facts(quote: str) -> dict:
    inn = re.search(r'ИННЮЛ="(\d+)"|ИННФЛ="(\d+)"', quote or "")
    total = sum(float(x) for x in re.findall(r'ОбщСумНедоим="([\d.]+)"', quote or ""))
    state = re.search(r'ДатаСост="(\d\d)\.(\d\d)\.(\d{4})"', quote or "")
    doc = re.search(r'ИдДок="([^"]+)"', quote or "")
    return {"inn": (inn.group(1) or inn.group(2)) if inn else None, "amount": round(total, 2),
            "date": f"{state.group(3)}-{state.group(2)}-{state.group(1)}" if state else None,
            "doc_id": doc.group(1) if doc else None}


def check_snapshot(db: Path) -> dict:
    risks = rows(db, RISK_SQL)
    rules = yaml.safe_load((ROOT / "config" / "rules.yaml").read_text(encoding="utf-8"))
    engine_cfg = yaml.safe_load((ROOT / "config" / "engine.yaml").read_text(encoding="utf-8"))
    msp = {r["inn"]: r for r in rows(db, "SELECT inn, is_msp, origin, name FROM companies")}
    recs = {(r["inn"], r["trigger"]) for r in rows(db, "SELECT inn, trigger FROM recommendations WHERE kind='risk'")}
    valid_days = engine_cfg["ranking"].get("source_valid_days", {}).get("fns_debt")
    problems: dict[str, list[str]] = {}

    def bad(check: str, rid: str) -> None:
        problems.setdefault(check, []).append(rid)

    for r in risks:
        x = xml_facts(r["quote"])
        rid = r["id"]
        if not inn_is_valid(r["inn"] or ""):
            bad("ИНН: контрольная сумма", rid)
        if x["inn"] != r["inn"]:
            bad("ИНН: не совпадает с XML ФНС", rid)
        if r["amount"] is None or abs((r["amount"] or 0) - x["amount"]) > 0.011:
            bad("Сумма: не совпадает с ОбщСумНедоим XML", rid)
        if x["date"] != r["ev_date"] or r["event_date"] != r["ev_date"]:
            bad("Дата: не совпадает с ДатаСост XML", rid)
        if not (r["url"] or "").startswith("https://file.nalog.ru/opendata/7707329152-debtam/"):
            bad("Ссылка: не архив задолженности ФНС", rid)
        if not quote_found(r["quote"] or "", f"{r['raw_title'] or ''}. {r['raw_text'] or ''}"):
            bad("Цитата: не найдена в тексте документа", rid)
        if (r["ev_status"], r["is_valid"]) != ("validated", 1):
            bad("Событие: не валидировано", rid)
        c = msp.get(r["inn"])
        if not c or c["is_msp"] != 1:
            bad("Компания: нет в реестре МСП снимка", rid)
        if r["event_type"] not in rules["triggers"] or r["trigger"] not in rules["triggers"][r["event_type"]] \
                or r["trigger"] not in rules["risk"]:
            bad("Правило: тип/триггер не соответствует rules.yaml", rid)
        if r["score"] is None or r["rank"] is None:
            bad("Балл или ранг отсутствует", rid)
        if (r["inn"], r["trigger"]) not in recs:
            bad("Рекомендация по ИНН и риску отсутствует", rid)
        if valid_days and r["scored_on"] and r["ev_date"]:
            age = (date.fromisoformat(r["scored_on"]) - date.fromisoformat(r["ev_date"])).days
            if age > valid_days:
                bad(f"Актуальность: старше {valid_days} дн. на дату оценки", rid)
    keys = [(r["inn"], xml_facts(r["quote"])["doc_id"]) for r in risks]
    by_inn: dict[str, int] = {}
    for r in risks:
        by_inn[r["inn"]] = by_inn.get(r["inn"], 0) + 1
    return {
        "active_risks": len(risks),
        "sources": sorted({r["source"] for r in risks}),
        "unique_trigger_ids": len({r["id"] for r in risks}),
        "unique_events": len({r["event_id"] for r in risks}),
        "unique_inn_docid": len(set(keys)),
        "unique_inn": len(by_inn),
        "inn_with_several_risks": sum(1 for n in by_inn.values() if n > 1),
        "score_min_max": [min(r["score"] for r in risks), max(r["score"] for r in risks)] if risks else None,
        "problems": {k: {"count": len(v), "examples": v[:5]} for k, v in sorted(problems.items())},
    }


def regression(snapshot: Path, out: Path) -> dict:
    """Пересчитать копию текущим кодом и сравнить набор активных рисков с исходным."""
    from engine.scheduler import Scheduler
    from engine.stages import Context, load_settings
    from engine.store import Store

    # Выгрузка снимка создана без DEFAULT-значений схемы (например, triggers.status), поэтому пересчёт идёт
    # в новой базе со схемой текущего кода: переносятся только входные документы и справочник компаний.
    work = out / "regression.db"
    for p in (work, Path(f"{work}-wal"), Path(f"{work}-shm")):
        p.unlink(missing_ok=True)
    before = {(r["inn"], xml_facts(r["quote"])["doc_id"]): r for r in rows(snapshot, RISK_SQL)}
    store = Store(work)
    t0 = time.time()

    def copy(db):
        db.execute("ATTACH DATABASE ? AS snap", (str(snapshot),))  # только чтение из копии снимка
        for table in ("companies", "raw_news"):
            have = {r[1] for r in db.execute(f"PRAGMA main.table_info({table})")}
            cols = [r[1] for r in db.execute(f"PRAGMA snap.table_info({table})") if r[1] in have]
            db.execute(f"INSERT OR REPLACE INTO main.{table} ({','.join(cols)}) SELECT {','.join(cols)} FROM snap.{table}")
        db.execute("UPDATE main.raw_news SET status='new', n_events=NULL, note=NULL, outcome_code=NULL,"
                   " parser_used=NULL, llm_error=NULL, processed_at=NULL")
        return db.execute("SELECT COUNT(*) FROM main.raw_news").fetchone()[0]

    store.db.execute("PRAGMA foreign_keys=OFF")
    n = store._write(copy)
    store.db.execute("DETACH DATABASE snap")
    ctx = Context(store=store, settings=load_settings())  # без сети, без LLM, без уведомлений
    Scheduler(ctx).run_cycle(collect=False)
    store.close()
    elapsed = round(time.time() - t0, 1)
    after = {(r["inn"], xml_facts(r["quote"])["doc_id"]): r for r in rows(work, RISK_SQL)}
    fields = {"url": "url", "event_date": "ev_date", "amount": "amount", "quote": "quote", "trigger": "trigger",
              "rule_id": "rule_id"}
    changed: dict[str, list] = {}
    for key in before.keys() & after.keys():
        for name, col in fields.items():
            if before[key][col] != after[key][col]:
                changed.setdefault(name, []).append(list(key))
    score_diff = [round(after[k]["score"] - before[k]["score"], 2) for k in before.keys() & after.keys()
                  if before[k]["score"] is not None and after[k]["score"] is not None]
    return {
        "reprocessed_documents": n, "seconds": elapsed,
        "before": len(before), "after": len(after),
        "missing_after": [list(k) for k in sorted(before.keys() - after.keys())][:20],
        "missing_after_count": len(before.keys() - after.keys()),
        "new_after_count": len(after.keys() - before.keys()),
        "changed_fields": {k: {"count": len(v), "examples": v[:5]} for k, v in changed.items()},
        "score_changed": sum(1 for d in score_diff if abs(d) > 0.005),
        "score_delta_min_max": [min(score_diff), max(score_diff)] if score_diff else None,
        "scored_on_before": sorted({r["scored_on"] for r in before.values()}),
        "scored_on_after": sorted({r["scored_on"] for r in after.values()}),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", type=Path, default=ROOT / "data" / "nekit_snapshot.db")
    ap.add_argument("--out", type=Path, default=ROOT / "output" / "risk-reconciliation")
    ap.add_argument("--skip-regression", action="store_true")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    result = {"snapshot": str(args.snapshot), "snapshot_info": rows(args.snapshot, "SELECT * FROM export_info")
              if rows(args.snapshot, "SELECT name FROM sqlite_master WHERE name='export_info'") else None,
              "checks": check_snapshot(args.snapshot)}
    if not args.skip_regression:
        result["regression"] = regression(args.snapshot, args.out)
    (args.out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

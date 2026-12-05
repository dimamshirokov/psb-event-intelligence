"""Повторная обработка потерянных продуктовых кандидатов (ТЗ, 8.2 и раздел 45, шаг 5) на копии.

Новая база со схемой текущего кода получает входные документы и справочник компаний из снимка,
все стадии выполняются заново: правила (LLM — только если настроена в окружении), онлайн-ЕГРЮЛ и
реестр МСП через FnsClient с кэшем. Затем сравниваются продуктовые события до (снимок) и после
по документу и типу события. Исходный снимок не меняется.

    python -m benchmarks.rerun_lost --snapshot data/nekit_snapshot.db --out output/lost-rerun [--offline]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def rows(db: Path, sql: str, args=()) -> list[dict]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args)]
    finally:
        con.close()


def build(snapshot: Path, work: Path, online: bool) -> dict:
    from engine import llm as llm_mod
    from engine.scheduler import Scheduler
    from engine.sources.fns import FnsClient
    from engine.stages import Context, load_settings
    from engine.store import Store

    for p in (work, Path(f"{work}-wal"), Path(f"{work}-shm")):
        p.unlink(missing_ok=True)
    store = Store(work)

    def copy(db):
        db.execute("ATTACH DATABASE ? AS snap", (str(snapshot),))
        for table in ("companies", "raw_news"):
            have = {r[1] for r in db.execute(f"PRAGMA main.table_info({table})")}
            cols = [r[1] for r in db.execute(f"PRAGMA snap.table_info({table})") if r[1] in have]
            db.execute(f"INSERT OR REPLACE INTO main.{table} ({','.join(cols)}) SELECT {','.join(cols)} FROM snap.{table}")
        db.execute("UPDATE main.raw_news SET status='new', n_events=NULL, note=NULL, outcome_code=NULL,"
                   " parser_used=NULL, llm_error=NULL, processed_at=NULL")

    store._write(copy)
    store.db.execute("DETACH DATABASE snap")
    llm = llm_mod.router_from_env("extraction")
    ctx = Context(store=store, settings=load_settings(), online=FnsClient(store) if online else None, llm=llm)
    if llm:
        llm.sink = lambda rec: store.insert("llm_calls", rec)
    t0 = time.time()
    Scheduler(ctx).run_cycle(collect=False)
    stats = {"seconds": round(time.time() - t0, 1), "fns_calls": ctx.online.calls if ctx.online else 0,
             "llm": repr(llm) if llm else None, "counters": ctx.stats}
    store.close()
    return stats


def product_events(db: Path, risk_types: set[str]) -> list[dict]:
    marks = ",".join("?" * len(risk_types))
    return rows(db, f"""
        SELECT e.id, e.raw_id, e.event_type, e.company_name, e.inn, e.status, e.reason_code, e.is_valid,
               e.map_reason, e.validation_reason, e.attributes, e.parser, r.title, r.url, r.source,
               EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='active') AS active
        FROM company_events e LEFT JOIN raw_news r ON r.id=e.raw_id
        WHERE e.parent_id IS NULL AND e.event_type NOT IN ({marks}) AND COALESCE(e.reason_code,'')<>'industry_group'
    """, tuple(risk_types))


def category(e: dict | None) -> str:
    """Категории ТЗ 8.2 по фактическому исходу нового прогона."""
    if e is None:
        return "событие больше не извлекается (ошибочный участник/событие отсеяны)"
    if e["active"]:
        return "подтверждённое МСП с рекомендацией"
    if e["event_type"] == "INDUSTRY_SUPPORT":
        return "отраслевое событие"
    attrs = json.loads(e["attributes"] or "{}") if isinstance(e["attributes"], str) else (e["attributes"] or {})
    code = e["reason_code"] or ""
    if code == "not_msp":
        return "вне МСП (найден ИНН, не в реестре МСП)"
    if code == "company_ambiguous":
        return "неоднозначное юрлицо"
    if attrs.get("brand") and e["status"] == "not_found":
        return "коммерческий бренд без подтверждённого юрлица"
    if code in ("company_unknown", "industry_no_okved") and not e["company_name"]:
        return "событие без конкретной компании"
    if code == "company_unknown":
        return "компания не найдена"
    if e["status"] == "validated" and not e["is_valid"]:
        return f"не прошло валидацию ({code})"
    if e["status"] == "validated":
        return f"валидно, без рекомендации ({code})"
    return code or e["status"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", type=Path, default=ROOT / "data" / "nekit_snapshot.db")
    ap.add_argument("--out", type=Path, default=ROOT / "output" / "lost-rerun")
    ap.add_argument("--offline", action="store_true", help="без онлайн-ЕГРЮЛ и реестра МСП")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    from engine.extract import Catalog

    risk = {t for t, s in Catalog().specs.items() if s.polarity == "risk"}
    work = args.out / "rerun.db"
    stats = build(args.snapshot, work, not args.offline)
    before = product_events(args.snapshot, risk)
    after = product_events(work, risk)
    after_by = {}
    for e in after:
        after_by.setdefault((e["raw_id"], e["event_type"]), []).append(e)
    lost = [e for e in before if e["status"] == "not_found"]
    out_lost = []
    for e in lost:
        new = (after_by.get((e["raw_id"], e["event_type"])) or [None])[0]
        out_lost.append({"title": e["title"], "source": e["source"], "event_type": e["event_type"],
                         "before": {"company": e["company_name"], "inn": e["inn"], "code": e["reason_code"]},
                         "after": None if new is None else {"company": new["company_name"], "inn": new["inn"],
                                                            "status": new["status"], "code": new["reason_code"],
                                                            "active": bool(new["active"]), "parser": new["parser"],
                                                            "reason": (new["map_reason"] or new["validation_reason"] or "")[:400]},
                         "category": category(new)})
    seen = {(e["raw_id"], e["event_type"]) for e in before}
    fresh = [e for e in after if (e["raw_id"], e["event_type"]) not in seen]

    def funnel(evs):
        return {"product_candidates": len(evs), "with_inn": sum(1 for e in evs if e["inn"]),
                "not_found": sum(1 for e in evs if e["status"] == "not_found"),
                "validated_valid": sum(1 for e in evs if e["status"] == "validated" and e["is_valid"]),
                "with_active_recommendation": sum(1 for e in evs if e["active"])}

    cats: dict[str, int] = {}
    for x in out_lost:
        cats[x["category"]] = cats.get(x["category"], 0) + 1
    result = {"run": stats, "funnel_before": funnel(before), "funnel_after": funnel(after),
              "lost_before": len(lost), "lost_categories": cats, "lost": out_lost,
              "new_product_events": [{"title": e["title"], "source": e["source"], "event_type": e["event_type"],
                                      "company": e["company_name"], "inn": e["inn"], "status": e["status"],
                                      "code": e["reason_code"], "active": bool(e["active"]), "url": e["url"],
                                      "reason": (e["map_reason"] or "")[:400]} for e in fresh]}
    (args.out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in ("lost", "new_product_events")}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

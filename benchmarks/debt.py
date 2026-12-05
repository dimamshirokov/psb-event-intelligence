"""Full offline FNS benchmark on a new SQLite copy. See python -m benchmarks.debt -h."""

import argparse
import json
import os
import sqlite3
from pathlib import Path
from time import perf_counter

from engine.api import funnel
from engine.scheduler import STAGES
from engine.sources.debt import DebtSource
from engine.stages import Context
from engine.store import Store

TABLES = (
    "raw_news",
    "company_events",
    "triggers",
    "recommendation_notes",
    "source_state",
    "interpretation_queue",
    "company_review_queue",
)
STAGE_ORDER = ("collector", "parser", "mapper", "validator", "rules", "ranker")


def copy_registry(source, destination):
    destination.touch(exist_ok=False)
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(destination) as duplicate:
            original.backup(duplicate)
            for table in TABLES:
                duplicate.execute(f"DELETE FROM {table}")


def measure(archive, directory, source=None):
    if source:
        directory.mkdir(parents=True, exist_ok=True)
        copy_registry(source, directory / "debt.db")
    os.environ["PSB_DEBT_ZIP"] = str(archive.resolve())
    path = directory / "progress.json"
    progress = (
        json.loads(path.read_text())
        if path.exists()
        else {"seconds": {}, "processed": {}}
    )
    store = Store(directory / "debt.db")
    try:
        ctx = Context(store=store, sources=[DebtSource(members_per_poll=16)])
        timings, totals = progress["seconds"], progress["processed"]
        complete = set(progress.get("complete", ()))
        for stage in STAGE_ORDER:
            if stage in complete:
                continue
            total = totals.get(stage, 0)
            started = perf_counter()
            prior_seconds = timings.get(stage, 0)
            while True:
                if stage == "collector":
                    count = STAGES[stage](ctx)
                    state = store.get_state("fns_debt")
                    if not state or ctx.stats.get("source_errors_fns_debt"):
                        raise RuntimeError(f"Ошибка загрузки снимка ФНС: {ctx.stats}")
                    done = state["member"] == state["members_total"]
                else:
                    limit = 1_000_000 if stage == "ranker" else 5000
                    if stage in {"mapper", "validator", "rules"}:
                        with store.transaction():
                            count = STAGES[stage](ctx, limit)
                    else:
                        count = STAGES[stage](ctx, limit)
                    done = count == 0
                total += count
                totals[stage] = total
                timings[stage] = prior_seconds + perf_counter() - started
                if done:
                    complete.add(stage)
                progress["complete"] = sorted(complete)
                pending = path.with_suffix(".tmp")
                pending.write_text(json.dumps(progress))
                pending.replace(path)
                if done or total % 50_000 == 0:
                    print(stage, total, round(timings[stage], 2), flush=True)
                if done:
                    break
        result = {
            **progress,
            "archive": store.get_state("fns_debt"),
            "risk_funnel": funnel(store)["risk_funnel"],
            "msp_count": store.count_companies(True),
            "events": store.rows(
                "SELECT status,reason_code,COUNT(*) n FROM company_events GROUP BY 1,2"
            ),
            "active_companies": store.rows(
                "SELECT COUNT(DISTINCT inn) n FROM triggers WHERE kind='risk' AND status='active'"
            )[0]["n"],
        }
        (directory / "result.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2)
        )
        return result
    finally:
        store.close()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--archive", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    group = cli.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--registry-db", type=Path, help="исходная БД, открывается только на чтение"
    )
    group.add_argument(
        "--resume",
        action="store_true",
        help="продолжить прогон из каталога предыдущего замера",
    )
    args = cli.parse_args()
    if args.resume and not (args.output / "progress.json").exists():
        cli.error("--resume требует сохранённый прогресс")
    print(
        json.dumps(
            measure(args.archive, args.output, args.registry_db),
            ensure_ascii=False,
            indent=2,
        )
    )

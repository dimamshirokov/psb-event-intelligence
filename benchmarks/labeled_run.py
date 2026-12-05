"""Сравнение моделей на редакционных публикациях. Запись только во временные БД."""

import argparse
import csv
import json
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path
from statistics import median
from time import perf_counter

from benchmarks.news import counts, inputs
from engine.extract import Extractor
from engine.llm import router_from_env
from engine.stages import Context
from engine.stages.parser import parse_one
from engine.store import Store
from engine.textutil import norm_company

ROOT = Path(__file__).resolve().parents[1]


def cases(path):
    for key, group, doc, expected in inputs():
        if group == "editorial_holdout":
            yield key, {**vars(doc), "id": doc.id, "meta": "{}"}, expected, {}
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        with (ROOT / "benchmarks/labeled/review.tsv").open(encoding="utf-8") as f:
            for label in csv.DictReader(f, delimiter="\t"):
                row = db.execute(
                    "SELECT * FROM raw_news WHERE id=?", (label["id"],)
                ).fetchone()
                if row is None:
                    raise ValueError(f"В выбранном снимке нет документа {label['id']}")
                yield (
                    label["id"],
                    dict(row),
                    set(label["events"].split(",")) - {"-"},
                    label,
                )


def run(path, provider, limit):
    documents = list(cases(path))
    if len(documents) != 50:
        raise ValueError("Ожидалось 50 размеченных документов")
    if limit:
        documents = [documents[i * len(documents) // limit] for i in range(limit)]
    with tempfile.TemporaryDirectory() as temp:
        store = Store(Path(temp) / "evaluation.db")
        ctx = Context(store)
        extract = Extractor(ctx.catalog)
        calls, scored = [], []
        if provider != "rules":
            settings = ctx.settings["llm"]
            config = {**settings, "providers": {**settings["providers"]}}
            definition = dict(config["providers"][provider])
            if definition["kind"] == "openai":
                definition["timeout"] = min(20, definition["timeout"])
            config["providers"][provider] = definition
            ctx.llm = router_from_env("extraction", provider, config)
            ctx.llm.sink = calls.append
        start = perf_counter()
        for key, raw, expected, label in documents:
            tick = perf_counter()
            rows, summary = parse_one(ctx, raw, extract)
            predicted = {
                r["event_type"]
                for r in rows
                if r["assertion"]
                not in {"rumor", "forecast", "assumption", "cancelled"}
            }
            match = [
                r
                for r in rows
                if r["event_type"] in expected
                and label.get("actor")
                and norm_company(r["company_name"] or "")
                == norm_company(label["actor"])
            ]
            scored.append(
                {
                    "id": key,
                    "expected": sorted(expected),
                    "predicted": sorted(predicted),
                    "role_check": int(any(r["role"] == label["role"] for r in match))
                    if label.get("role")
                    else None,
                    "actor_check": int(bool(match)) if label.get("actor") else None,
                    "parser": summary["parser_used"],
                    "error": summary.get("llm_error"),
                    "seconds": perf_counter() - tick,
                }
            )
        store.close()
    elapsed = perf_counter() - start
    labels = set().union(
        *(set(row["expected"]) | set(row["predicted"]) for row in scored)
    )
    scores = [counts(kind, scored) for kind in labels]
    tp, fp, fn = (sum(x[key] for x in scores) for key in ("tp", "fp", "fn"))
    durations = sorted(row["seconds"] for row in scored)
    return {
        "mode": provider,
        "documents": len(scored),
        "wall_seconds": elapsed,
        "p50_seconds": median(durations),
        "p95_seconds": durations[(len(durations) * 95 - 1) // 100],
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "outcomes": dict(
            Counter(
                x["outcome"] if not x["error_code"] else x["error_code"] for x in calls
            )
        ),
        "actual_attempts": sum(x["error_code"] != "rate_limited" for x in calls),
        "reported_tokens": sum(
            (x["prompt_tokens"] or 0) + (x["completion_tokens"] or 0) for x in calls
        ),
        "role_check": [
            sum(row["role_check"] or 0 for row in scored),
            sum(row["role_check"] is not None for row in scored),
        ],
        "actor_check": [
            sum(row["actor_check"] or 0 for row in scored),
            sum(row["actor_check"] is not None for row in scored),
        ],
        "rows": scored,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument(
        "--mode",
        choices=["rules", "local", "qwen", "deepseek", "gigachat"],
        required=True,
    )
    parser.add_argument("--limit", type=int, choices=range(1, 51))
    args = parser.parse_args()
    print(json.dumps(run(args.db, args.mode, args.limit), ensure_ascii=False, indent=2))

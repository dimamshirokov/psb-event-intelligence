"""Measure event extraction on fixed labels. Run with python -m benchmarks.news."""

import argparse
import csv
import json
import math
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median
from time import perf_counter

from engine.extract import Extractor
from engine.llm import LLMClient
from engine.models import Document
from engine.sources.rss import parse_rss
from engine.stages import Context
from engine.stages.parser import parse_one
from engine.store import Store

ROOT = Path(__file__).resolve().parents[1]
NO_FACTS = {"rumor", "forecast", "assumption", "cancelled"}


def inputs():
    with (ROOT / "benchmarks/news_labels.tsv").open(encoding="utf-8") as file:
        for row in csv.DictReader(file, delimiter="\t"):
            labels = set(row["events"].split(",")) - {"-"}
            yield (
                row["id"],
                "scenario",
                Document("benchmark", "news", row["text"]),
                labels,
            )
    rss = (ROOT / "tests/fixtures/rss_cnews.xml").read_bytes()
    labels = [{"NEW_CONTRACT"}, {"NEW_CONTRACT"}, set()]
    yield from (
        (f"cnews-{i}", "editorial", doc, expected)
        for i, (doc, expected) in enumerate(
            zip(parse_rss(rss, "cnews"), labels, strict=True)
        )
    )

    with (ROOT / "benchmarks/editorial_holdout.jsonl").open(encoding="utf-8") as file:
        for line in file:
            item = json.loads(line)
            yield (
                item["id"],
                "editorial_holdout",
                Document(
                    item["source"],
                    "news",
                    item["title"],
                    item["text"],
                    item["url"],
                    item["published_at"],
                ),
                set(item["events"]),
            )


def evaluate(mode, workers, base_url, model):
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "bench.db")
        try:
            llm = LLMClient(base_url, model, timeout=180) if mode == "local" else None
            context = Context(store=store, llm=llm)
            extractor = Extractor(context.catalog)
            catalog = set(context.catalog.specs)
            cases = list(inputs())
            if set.union(*(expected for _, _, _, expected in cases)) != catalog:
                raise ValueError(
                    "Разметка должна содержать хотя бы один положительный пример на каждый тип"
                )
            queued_at = perf_counter()

            def classify(case):
                key, group, doc, expected = case
                raw = {**vars(doc), "id": doc.id, "meta": json.dumps(doc.meta)}
                started = perf_counter()
                try:
                    rows, outcome = parse_one(context, raw, extractor)
                    return {
                        "id": key,
                        "sample": group,
                        "url": doc.url,
                        "expected": sorted(expected),
                        "predicted": sorted(
                            {
                                r["event_type"]
                                for r in rows
                                if r["assertion"] not in NO_FACTS
                            }
                        ),
                        "parser": outcome["parser_used"],
                        "llm_error": outcome.get("llm_error"),
                        "request_seconds": perf_counter() - started,
                        "completion_seconds": perf_counter() - queued_at,
                    }
                finally:
                    store.close_reader()

            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(classify, cases))
            elapsed = perf_counter() - queued_at
            latencies = sorted(row["request_seconds"] for row in rows)
            return {
                "mode": mode,
                "workers": workers,
                "wall_seconds": elapsed,
                "documents_per_second": len(rows) / elapsed,
                "p50_seconds": median(latencies),
                "p95_seconds": latencies[math.ceil(0.95 * len(latencies)) - 1],
                "fallbacks": sum(bool(r["llm_error"]) for r in rows),
                "by_event": {k: counts(k, rows) for k in sorted(catalog)},
                "metrics_by_sample": {
                    kind: {
                        k: counts(k, [r for r in rows if r["sample"] == kind])
                        for k in sorted(catalog)
                    }
                    for kind in sorted({r["sample"] for r in rows})
                },
                "documents": rows,
            }
        finally:
            store.close()


def counts(label, rows):
    tp = sum(label in r["expected"] and label in r["predicted"] for r in rows)
    fp = sum(label not in r["expected"] and label in r["predicted"] for r in rows)
    fn = sum(label in r["expected"] and label not in r["predicted"] for r in rows)
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--mode", choices=["rules", "local"], default="rules")
    cli.add_argument("--workers", type=int, default=4, choices=[1, 2, 4, 8])
    cli.add_argument("--base-url", default="http://127.0.0.1:8081/v1")
    cli.add_argument("--model", default="gigachat-local")
    args = cli.parse_args()
    print(
        json.dumps(
            evaluate(args.mode, args.workers, args.base_url, args.model),
            indent=2,
            ensure_ascii=False,
        )
    )

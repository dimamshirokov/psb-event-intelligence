"""Freeze a control corpus and replay the real parser with a zero-cost model probe."""

import argparse
import csv
import hashlib
import json
import sqlite3
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from engine.extract import Extractor
from engine.stages import Context
from engine.stages.parser import parse_one
from engine.store import Store


def freeze(args):
    db = sqlite3.connect(Path(args.snapshot).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    buckets = defaultdict(list)
    sql = """SELECT id,source,source_type,title,text,url,published_at,meta,status,outcome_code
        FROM raw_news WHERE source_type IN ('news','company_press','government') AND source<>'sozd'
        AND status='processed' ORDER BY id"""
    for row in db.execute(sql):
        group = "background" if row["source"] in {"ria", "tass", "rbc", "interfax", "kommersant", "vedomosti", "72ru"} else "niche"
        buckets[(group, row["outcome_code"] or "unknown")].append(dict(row))
    for bucket in buckets.values():
        bucket.sort(key=lambda row: hashlib.sha256(("psb-v2-control-20261205:" + row["id"]).encode()).digest(), reverse=True)
    selected = []
    while buckets and len(selected) < args.size:
        for key in sorted(buckets):
            selected.append(buckets[key].pop())
            if not buckets[key]:
                del buckets[key]
            if len(selected) == args.size:
                break
    Path(args.corpus).write_text(json.dumps(selected, ensure_ascii=False))
    with Path(args.labels).open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(("document_id", "source", "url", "title", "event_type", "actor", "role", "as_of", "inn", "evidence", "product", "review_status"))
        for row in selected:
            writer.writerow([row[key] for key in ("id", "source", "url", "title")] + [""] * 8)


class Probe:
    provider = "benchmark_probe"
    model = "empty"

    def __init__(self):
        self.calls = 0

    def extract(self, *_):
        self.calls += 1
        return []


def replay(args):
    raw = Path(args.corpus).read_bytes()
    docs = json.loads(raw)
    with tempfile.TemporaryDirectory() as working:
        store = Store(Path(working) / "bench.db")
        model = Probe()
        ctx = Context(store, llm=model)
        extractor = Extractor(ctx.catalog)
        facts, documents_with_events, times = 0, 0, []
        for doc in docs:
            start = time.perf_counter()
            events, _ = parse_one(ctx, doc, extractor)
            times.append((time.perf_counter() - start) * 1000)
            facts += len(events)
            documents_with_events += bool(events)
        store.close()
    times.sort()
    result = {"sha256": hashlib.sha256(raw).hexdigest(), "documents": len(docs), "facts_by_rules": facts,
              "documents_with_events": documents_with_events, "model_path_entries": model.calls,
              "paid_calls": 0, "p50_ms": round(times[(len(times) - 1) // 2], 2),
              "p95_ms": round(times[(95 * (len(times) - 1)) // 100], 2), "precision_recall": "not_measured"}
    print(json.dumps(result, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("freeze")
    snapshot.add_argument("snapshot")
    snapshot.add_argument("corpus")
    snapshot.add_argument("labels")
    snapshot.add_argument("--size", type=int, default=72)
    measure = commands.add_parser("replay")
    measure.add_argument("corpus")
    args = parser.parse_args()
    (freeze if args.command == "freeze" else replay)(args)


if __name__ == "__main__":
    main()

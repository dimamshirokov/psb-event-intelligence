"""Независимая отложенная выборка для ручной разметки (ТЗ 2.0, раздел 8). Ответы системы в файл не пишутся:
колонки разметки пустые, precision/recall остаются not_measured до разметки человеком. Отбор со
стратификацией и фиксированным зерном: документы, отсеянные быстрым фильтром, прошедшие его, нишевые
источники, тексты с несколькими организациями, с планами и с контрактами.

    .venv/bin/python -m benchmarks.holdout --db <копия БД> --out benchmarks/holdout/holdout-20261205.csv --size 80
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import sqlite3
from collections import defaultdict

from engine.stages.parser import _BACKGROUND_FEEDS, _POSSIBLE_BUSINESS_ACTION
from engine.textutil import find_org_names, norm

SEED = "psb-holdout-20261205"
LABELS = ["relevance(strong|weak|irrelevant)", "event_type", "stage(plan|fact|cancelled)", "participants",
          "inn_if_stated", "roles", "evidence_quote", "contradictions", "notes", "annotator"]


def stratum(row) -> str:
    text = norm(f"{row['title']} {row['text'] or ''}")
    if row["source"] in _BACKGROUND_FEEDS and not _POSSIBLE_BUSINESS_ACTION.search(text):
        return "filtered_out_background"
    if any(w in text for w in ("контракт", "договор", "тендер")):
        return "contracts"
    if any(w in text for w in ("планиру", "намерен", "собира")):
        return "plans"
    if len(set(find_org_names(row["text"] or ""))) >= 2:
        return "several_companies"
    return "background_passed" if row["source"] in _BACKGROUND_FEEDS else "niche_and_press"


def build(db_path: str, size: int, exclude: set[str] = frozenset()) -> list[dict]:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    buckets = defaultdict(list)
    for row in db.execute("SELECT id,source,url,published_at,title,text FROM raw_news "
                          "WHERE source_type IN ('news','company_press','government') AND source<>'sozd'"):
        if row["id"] in exclude:  # контрольный корпус 72 документов не входит в отложенную выборку
            continue
        buckets[stratum(row)].append(dict(row))
    for rows in buckets.values():
        rows.sort(key=lambda r: hashlib.sha256((SEED + r["id"]).encode()).hexdigest())
    picked = []
    while len(picked) < size and any(buckets.values()):
        for name in sorted(buckets):
            if buckets[name] and len(picked) < size:
                picked.append({**buckets[name].pop(0), "stratum": name})
    return picked


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--size", type=int, default=80)
    parser.add_argument("--exclude", default="benchmarks/control/control-labels.csv")
    args = parser.parse_args(argv)
    with open(args.exclude, encoding="utf-8-sig") as fh:
        exclude = {row["document_id"] for row in csv.DictReader(fh)}
    rows = build(args.db, args.size, exclude)
    with open(args.out, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["document_id", "source", "url", "published_at", "title", "stratum"] + LABELS)
        for r in rows:
            writer.writerow([r["id"], r["source"], r["url"], (r["published_at"] or "")[:10], r["title"], r["stratum"]]
                            + [""] * len(LABELS))
    counts = defaultdict(int)
    for r in rows:
        counts[r["stratum"]] += 1
    print(dict(counts), len(rows))


if __name__ == "__main__":
    main()

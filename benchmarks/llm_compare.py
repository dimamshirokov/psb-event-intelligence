"""Живое сравнение правил и моделей (GigaChat, Qwen, DeepSeek) на одном и том же контрольном корпусе
(ТЗ 2.0, раздел 8). Каждый режим — отдельная временная БД, тот же парсер движка (`parse_one`), маршрут из
одного провайдера (без резерва на другую модель), телеметрия попыток пишется в `llm_calls`.

Ключи берутся из окружения или из `.env` в корне проекта; значения не выводятся. Сеть ЕГРЮЛ и дозагрузка
полных текстов выключены (`online=None`), чтобы режимы различались только парсером. Разметки нет:
precision/recall — not_measured; сравниваются найденные события, fallback на правила, время, токены.

    .venv/bin/python -m benchmarks.llm_compare output/control/corpus.json --modes rules,gigachat,qwen,deepseek \
        --out output/llm-compare.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def pct(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(round(q * (len(values) - 1))))], 1) if values else None


RATE_CODES = {"http_429", "rate_limited"}


def run_mode(mode: str, docs: list[dict], timeout: float = 180, wait_429: float = 65, attempts: int = 4) -> dict:
    from engine.extract import Extractor
    from engine.llm import router_from_env
    from engine.stages import Context
    from engine.stages.parser import parse_one
    from engine.store import Store

    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "bench.db")
        from engine.llm import _llm_settings

        cfg = _llm_settings()
        # Замер качества, а не устойчивости: увеличенный тайм-аут, а при 429 — ожидание сброса лимита и
        # повтор того же документа. Ключ МАИ допускает один одновременный запрос на обе модели.
        cfg = {**cfg, "providers": {name: {**spec, "timeout": timeout, "max_concurrency": 1}
                                    for name, spec in (cfg.get("providers") or {}).items()}}
        client = None if mode == "rules" else router_from_env("extraction", mode, cfg=cfg)
        if client is not None:
            client.sink = lambda rec: store.insert("llm_calls", rec)
        ctx = Context(store, llm=client, online=None)
        extractor = Extractor(ctx.catalog)
        per_doc, outcomes, parsers, types = [], Counter(), Counter(), Counter()
        started = time.perf_counter()
        waits = 0
        for doc in docs:
            for attempt in range(attempts):
                t0 = time.perf_counter()
                events, outcome = parse_one(ctx, doc, extractor)
                last = store.rows("SELECT error_code FROM llm_calls WHERE raw_id=? ORDER BY id DESC LIMIT 1", (doc["id"],))
                if client is None or not last or last[0]["error_code"] not in RATE_CODES or attempt == attempts - 1:
                    break
                waits += 1
                time.sleep(wait_429)
                for inner in getattr(client, "clients", [client]):
                    if hasattr(inner, "_cooldown_until"):
                        inner._cooldown_until = 0.0
                    if hasattr(inner, "_gate"):
                        inner._gate.blocked_until = 0.0
            per_doc.append((time.perf_counter() - t0) * 1000)
            outcomes[outcome.get("outcome_code")] += 1
            parsers[outcome.get("parser_used")] += 1
            types.update(e["event_type"] for e in events)
        calls = store.rows("SELECT provider, outcome, error_code, latency_ms, prompt_tokens, completion_tokens FROM llm_calls")
        store.close()
    ok = [c for c in calls if c["outcome"] == "ok"]
    return {
        "mode": mode, "model": getattr(client, "model", None), "documents": len(docs),
        "events": sum(types.values()), "documents_with_events": sum(n for k, n in outcomes.items() if k and "events" in k and "no_events" not in k),
        "event_types": dict(types.most_common()), "outcomes": dict(outcomes), "parser_used": dict(parsers),
        "llm_calls": len(calls), "llm_ok": len(ok), "llm_errors": dict(Counter(c["error_code"] for c in calls if c["outcome"] != "ok")),
        "fallback_to_rules_docs": sum(n for k, n in outcomes.items() if k and k.startswith("llm_failed")),
        "llm_latency_ms_p50": pct([c["latency_ms"] for c in ok], 0.5), "llm_latency_ms_p95": pct([c["latency_ms"] for c in ok], 0.95),
        "doc_ms_p50": pct(per_doc, 0.5), "doc_ms_p95": pct(per_doc, 0.95),
        "prompt_tokens": sum(c["prompt_tokens"] or 0 for c in ok), "completion_tokens": sum(c["completion_tokens"] or 0 for c in ok),
        "seconds": round(time.perf_counter() - started, 1), "waits_after_429": waits if client else 0,
        "timeout_s": timeout if client else None, "precision_recall": "not_measured",
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("corpus")
    parser.add_argument("--modes", default="rules,gigachat,qwen,deepseek")
    parser.add_argument("--out", default="output/llm-compare.json")
    args = parser.parse_args(argv)
    load_env()
    raw = Path(args.corpus).read_bytes()
    docs = json.loads(raw)
    results = {"corpus_sha256": hashlib.sha256(raw).hexdigest(), "modes": []}
    for mode in args.modes.split(","):
        try:
            result = run_mode(mode, docs)
        except Exception as exc:  # noqa: BLE001 - конфигурация провайдера отсутствует или неверна
            result = {"mode": mode, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        results["modes"].append(result)
        print(json.dumps({k: v for k, v in result.items() if k != "event_types"}, ensure_ascii=False), flush=True)
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

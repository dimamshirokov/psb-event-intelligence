"""Тематический корпус и динамика слабых сигналов (ТЗ 2.0, 4.1). Слой радара, не второй движок.

Методика — собственная адаптация, сверенная с изученными материалами (docs/weak-signals.md):
- Trend Signals (READY2HYPE/trend-signals-lct2026, лицензия не указана — код не заимствуется): рост
  считается по нормированной доле с тем же отбором в знаменателе, ускорение отдельно от роста, порог
  по абсолютному числу, распространение по независимым источникам, отсечение «обсуждения без
  деятельности» по разрыву между публикациями и наблюдениями реальной деятельности.
- WeakSignalFinder (LittleViewer, AGPL-3.0 — код не заимствуется): лемматизация, частоты по корпусу
  каждого прогона, контекст соседних слов, история частот между прогонами.

Документы берутся до сопоставления с ИНН (тематика не зависит от того, найдена ли компания), с
дисциплиной «as of»: только опубликованные и полученные к дате среза. Окна равной длины: W0 (текущее),
W1, W2. Для сопоставимости в знаменатель и числитель входят только источники, присутствующие во всех
трёх окнах; перепечатки (одинаковый адрес первоисточника или заголовок) считаются один раз.

    R_t = N_topic / N_total;  growth = R0 / R1 (R1 > 0);  A = R0 − 2·R1 + R2
    R1 = R2 = 0 и R0 > 0 → new_topic (не «бесконечный рост»)."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import lemmas
from .textutil import norm

CONFIG = Path(__file__).resolve().parents[1] / "config" / "weak_signals.yaml"
STRUCTURED_TYPES = ("procurement", "vacancies", "registry")


@lru_cache(maxsize=2)
def load(path: str = str(CONFIG)) -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    cfg["_negations"] = lemmas.normalize_terms(cfg["negations"])
    cfg["_plans"] = lemmas.normalize_terms(cfg["plan_markers"])
    for spec in cfg["topics"].values():
        spec["_actions"] = lemmas.normalize_terms(spec["actions"])
        spec["_objects"] = lemmas.normalize_terms(spec["objects"])
    return cfg


def topic_hits(title: str, text: str, cfg: dict | None = None) -> dict:
    """{тема: {state: fact|planned|negated, evidence: предложение}}; лучшее состояние по документу."""
    cfg = cfg or load()
    rank = {"fact": 3, "planned": 2, "negated": 1}
    out: dict[str, dict] = {}
    for sentence in lemmas.sentences(f"{title or ''}.\n{text or ''}"):
        words = lemmas.tokens(sentence)
        if not words:
            continue
        planned = any(w in cfg["_plans"] for w in words)
        for topic, spec in cfg["topics"].items():
            acts = [i for i, w in enumerate(words) if w in spec["_actions"]]
            objs = [i for i, w in enumerate(words) if w in spec["_objects"]]
            pairs = [(a, o) for a in acts for o in objs if a != o and abs(a - o) <= cfg["window"]]
            if not pairs:
                continue
            a, _ = pairs[0]
            negated = any(w in cfg["_negations"] for w in words[max(0, a - 2):a]) or (
                topic != "cancellation" and any(w in cfg["topics"]["cancellation"]["_actions"]
                                                for w in words[max(0, a - cfg["window"]):a + cfg["window"]]))
            state = "negated" if negated else "planned" if planned else "fact"
            if rank[state] > rank.get(out.get(topic, {}).get("state"), 0):
                out[topic] = {"state": state, "evidence": sentence[:300]}
    return out


def _host(url: str | None) -> str | None:
    host = urlsplit(url or "").hostname
    return host.removeprefix("www.") if host else None


def _title_key(title: str) -> str:
    return re.sub(r"[^\w]+", " ", norm(title)).strip()[:80]


def _windows(as_of: date, days: int) -> list[tuple[str, str]]:
    return [((as_of - timedelta(days=days * (k + 1) - 1)).isoformat(), (as_of - timedelta(days=days * k)).isoformat())
            for k in range(3)]


def corpus_dynamics(store, as_of: str, cfg: dict | None = None) -> dict:
    """Срез тем на дату as_of: числители, знаменатели, периоды, доли, рост, ускорение, статусы."""
    cfg = cfg or load()
    day = date.fromisoformat(as_of)
    windows = _windows(day, cfg["window_days"])
    types = ",".join("?" * len(cfg["text_source_types"]))
    rows = store.rows(
        f"""SELECT id,source,title,text,url,published_at,meta FROM raw_news
            WHERE source_type IN ({types}) AND substr(published_at,1,10) BETWEEN ? AND ?
              AND date(fetched_at) <= ? AND (meta IS NULL OR NOT json_valid(meta)
                   OR json_extract(meta,'$.content_scope') IS NOT 'listing')""",
        (*cfg["text_source_types"], windows[2][0], windows[0][1], as_of))
    by_window: list[list[dict]] = [[], [], []]
    for row in rows:
        published = row["published_at"][:10]
        for k, (start, end) in enumerate(windows):
            if start <= published <= end:
                by_window[k].append(row)
    comparable = set.intersection(*({r["source"] for r in docs} for docs in by_window)) if all(by_window) else set()
    deduped: list[dict[str, dict]] = []
    for docs in by_window:  # одна публикация — один документ: адрес первоисточника или заголовок
        unique: dict[str, dict] = {}
        seen_titles: set[str] = set()
        for row in sorted(docs, key=lambda r: (r["published_at"], r["id"])):
            if row["source"] not in comparable:
                continue
            meta = json.loads(row["meta"]) if row["meta"] else {}
            title = _title_key(row["title"])
            key = meta.get("origin_url") or title
            if key and key not in unique and title not in seen_titles:
                unique[key] = {**row, "_meta": meta}
            seen_titles.add(title)  # заголовок отброшенной копии тоже не считается заново
        deduped.append(unique)
    hits = [{key: topic_hits(row["title"], row["text"], cfg) for key, row in docs.items()} for docs in deduped]
    totals = [len(d) for d in deduped]
    events = {r["raw_id"]: r for r in store.rows(
        "SELECT raw_id, GROUP_CONCAT(DISTINCT inn) inns FROM company_events WHERE inn IS NOT NULL GROUP BY raw_id")}
    activity = store.rows(
        """SELECT e.event_type, substr(COALESCE(e.event_date, r.published_at),1,10) day, e.inn
           FROM company_events e JOIN raw_news r ON r.id=e.raw_id
           WHERE r.source_type IN ('procurement','vacancies','registry') AND e.is_valid=1
             AND date(r.fetched_at) <= ? AND substr(COALESCE(e.event_date, r.published_at),1,10) BETWEEN ? AND ?""",
        (as_of, windows[2][0], windows[0][1]))
    result = []
    for topic, spec in cfg["topics"].items():
        n = [sum(1 for h in w.values() if topic in h and h[topic]["state"] != "negated") for w in hits]
        negated = [sum(1 for h in w.values() if h.get(topic, {}).get("state") == "negated") for w in hits]
        planned = [sum(1 for h in w.values() if h.get(topic, {}).get("state") == "planned") for w in hits]
        share = [n[k] / totals[k] if totals[k] else None for k in range(3)]
        current = [deduped[0][key] for key, h in hits[0].items() if topic in h and h[topic]["state"] != "negated"]
        inns = {i for row in current for i in ((events.get(row["id"]) or {}).get("inns") or "").split(",") if i}
        hosts = {_host(row["_meta"].get("origin_url") or row["url"]) for row in current} - {None}
        regions = {row["_meta"].get("source_region") for row in current} - {None}
        acts = [sum(1 for a in activity if a["event_type"] in spec["activity_events"] and windows[k][0] <= a["day"] <= windows[k][1])
                for k in range(3)]
        if min(totals) < cfg["min_total_per_window"]:
            status, growth, accel = "insufficient_data", None, None
        else:
            growth = round(share[0] / share[1], 3) if share[1] else None
            accel = round(share[0] - 2 * share[1] + share[2], 4)
            if n[0] and not n[1] and not n[2]:
                status = "new_topic"
            elif n[0] < cfg["min_topic_current"]:
                status = "small_sample"
            elif share[0] > share[1] and accel > 0:
                status = "accelerating"
            elif share[0] > share[1]:
                status = "growing_slowing"
            elif share[0] < share[1]:
                status = "declining"
            else:
                status = "flat"
        result.append({
            "topic": topic, "label": spec["label"], "status": status,
            "windows": [{"start": s, "end": e} for s, e in windows],
            "topic_docs": n, "total_docs": totals, "share": [round(x, 4) if x is not None else None for x in share],
            "growth": growth, "acceleration": accel, "planned_docs": planned, "negated_docs": negated,
            "unique_inns_current": len(inns), "independent_sources_current": len(hosts), "regions_current": sorted(regions),
            "activity_observations": acts,
            "evidence_gap": bool(n[0] >= cfg["min_topic_current"] and spec["activity_events"] and not acts[0]),
            "examples": [{"url": row["url"], "title": row["title"], "evidence": hits[0][key][topic]["evidence"]}
                         for key, row in list(deduped[0].items()) if topic in hits[0][key]
                         and hits[0][key][topic]["state"] != "negated"][:3],
        })
    return {"as_of": as_of, "version": cfg["version"], "lemmatizer": lemmas.ENGINE,
            "comparable_sources": sorted(comparable), "documents_in_windows": [len(d) for d in by_window],
            "documents_after_dedup": totals, "topics": result,
            "note": "Пороги — эвристики до валидации; рост числа источников не считается трендом."}


def record(store, as_of: str, cfg: dict | None = None) -> dict:
    """Сохранить срез в trend_snapshots (topic = corpus:<тема>, region = all) — история частот по датам."""
    snap = corpus_dynamics(store, as_of, cfg)
    for row in snap["topics"]:
        payload = {**row, "lemmatizer": snap["lemmatizer"], "comparable_sources": snap["comparable_sources"]}
        store._x("INSERT INTO trend_snapshots(as_of,topic,region,payload,version) VALUES (?,?,?,?,?) "
                 "ON CONFLICT(as_of,topic,region,version) DO UPDATE SET payload=excluded.payload",
                 (as_of, "corpus:" + row["topic"], "all", json.dumps(payload, ensure_ascii=False), snap["version"]))
    return snap


def compare_with_regex_filter(docs: list[dict], cfg: dict | None = None) -> dict:
    """Лемматизированный фильтр против текущего регулярного выражения быстрого фильтра на тех же документах."""
    from .stages.parser import _POSSIBLE_BUSINESS_ACTION

    cfg = cfg or load()
    both = only_regex = only_lemma = neither = 0
    samples = {"only_regex": [], "only_lemma": []}
    for doc in docs:
        regex = bool(_POSSIBLE_BUSINESS_ACTION.search(norm(f"{doc['title']} {doc['text'] or ''}")))
        lemma = any(h["state"] != "negated" for h in topic_hits(doc["title"], doc["text"], cfg).values())
        if regex and lemma:
            both += 1
        elif regex:
            only_regex += 1
            if len(samples["only_regex"]) < 5:
                samples["only_regex"].append(doc["title"])
        elif lemma:
            only_lemma += 1
            if len(samples["only_lemma"]) < 5:
                samples["only_lemma"].append(doc["title"])
        else:
            neither += 1
    return {"documents": len(docs), "both": both, "only_regex": only_regex, "only_lemma": only_lemma,
            "neither": neither, "lemmatizer": lemmas.ENGINE, "samples": samples}

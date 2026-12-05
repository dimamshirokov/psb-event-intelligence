"""Administrative workbench. Configuration overlays and jobs live beside existing engine state."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from string import Formatter
from uuid import uuid4

import yaml

from . import admin
from .diagnostics import Filters
from .source_registry import registry
from .sources import build_sources
from .sources.integration import SourceUnavailable
from .sources.news_window import news_window
from .sources.tavily import Tavily, canonical_url
from .sources.workbench import PublicSource, host, parsed_url

ROOT = Path(__file__).resolve().parents[1]
ID = re.compile(r"[a-z][a-z0-9_]{1,39}")
PURPOSES = {"sales", "risk", "trends", "verification"}
STRATEGIES = {"event_discovery", "company_resolution", "event_verification", "company_enrichment", "industry_trend"}
VARIABLES = {"company", "region", "event", "project"}
STATES = {"draft", "active", "paused", "archived"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS workbench_config (
    kind TEXT NOT NULL, id TEXT NOT NULL, settings TEXT NOT NULL, state TEXT NOT NULL,
    version INTEGER NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(kind,id)
);
CREATE TABLE IF NOT EXISTS workbench_audit (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL, kind TEXT NOT NULL,
    entity_id TEXT NOT NULL, before TEXT, after TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_workbench_audit_entity ON workbench_audit(kind,entity_id,id DESC);
CREATE TABLE IF NOT EXISTS workbench_source_jobs (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at REAL, finished_at REAL, received INTEGER, error TEXT, latency_ms INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_workbench_live_job ON workbench_source_jobs(source)
WHERE state IN ('queued','running');
CREATE TABLE IF NOT EXISTS workbench_previews (
    fingerprint TEXT PRIMARY KEY, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workbench_collection_history (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, state TEXT NOT NULL, received INTEGER, new_documents INTEGER,
    latency_ms INTEGER, error TEXT, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_workbench_collection_source ON workbench_collection_history(source,id DESC);
CREATE TABLE IF NOT EXISTS workbench_stage_runs (
    id INTEGER PRIMARY KEY, stage TEXT NOT NULL, processed INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL, error TEXT, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_workbench_stage_run ON workbench_stage_runs(stage,id DESC);
CREATE TABLE IF NOT EXISTS workbench_tasks (
    recommendation_id TEXT PRIMARY KEY, inn TEXT NOT NULL, product TEXT NOT NULL, state TEXT NOT NULL,
    note TEXT NOT NULL, follow_up TEXT, version INTEGER NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class Error(ValueError):
    def __init__(self, message, status=400):
        self.status = status
        super().__init__(message)


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if value is not None else None


@lru_cache(maxsize=1)
def yaml_sources():
    return yaml.safe_load((ROOT / "config/sources.yaml").read_text(encoding="utf-8"))["sources"]


def text(value, label, size, required=False):
    if not isinstance(value, str) or len(value) > size or any(ord(char) < 32 and char not in "\n\t" for char in value):
        raise Error(f"Проверьте поле «{label}» (до {size} символов)")
    result = value.strip()
    if required and not result:
        raise Error(f"Заполните поле «{label}»")
    return result


def number(value, label, low, high):
    try:
        if isinstance(value, bool) or isinstance(value, float):
            raise ValueError
        value = int(value)
    except (ValueError, TypeError) as exc:
        raise Error(f"Поле «{label}» должно быть целым числом") from exc
    if not low <= value <= high:
        raise Error(f"Поле «{label}»: допустимо от {low} до {high}")
    return value


def values(value, label, maximum=20):
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list) or len(value) > maximum:
        raise Error(f"Поле «{label}»: максимум {maximum} значений")
    return list(dict.fromkeys(item for x in value if (item := text(x, label, 120))))


def normalize_source(body, builtin=None):
    if not isinstance(body, dict):
        raise Error("Ожидается объект источника")
    name = text(body.get("name", ""), "Код", 40, True)
    if not ID.fullmatch(name):
        raise Error("Код источника должен начинаться с латинской буквы и содержать только a–z, цифры и _")
    common = {
        "name": name, "label": text(body.get("label", name), "Название", 100, True),
        "niche": text(body.get("niche") or "", "Ниша", 100), "region": text(body.get("region") or "", "Регион", 100),
        "expected_events": values(body.get("expected_events", []), "События"),
        "purpose": body.get("purpose", "sales"), "priority": number(body.get("priority", 50), "Приоритет", 1, 100),
        "interval_seconds": number(body.get("interval_seconds", 1800), "Интервал в секундах", 60, 2_592_000),
    }
    if not isinstance(common["purpose"], str) or common["purpose"] not in PURPOSES:
        raise Error("Выберите назначение источника")
    if builtin:
        return {**common, "kind": builtin["kind"], "url": builtin.get("url"), "managed": False}
    kind = body.get("kind", "rss")
    if not isinstance(kind, str) or kind not in {"auto", "rss", "niche_html"}:
        raise Error("Для новых источников доступны RSS/Atom и HTML. API подключается зарегистрированным адаптером")
    raw_url = text(body.get("url", ""), "URL", 1000, True)
    url, domain = parsed_url(raw_url)
    if re.search(r"(?:^|&)[^=&#]*(?:token|secret|passwd|password|api[-_]?key|signature)=", url.query, re.I):
        raise Error("Для публичных источников используйте URL без ключей и секретов")
    domains = [host(x) for x in values(body.get("domains", [domain]), "Разрешённые домены", 5)]
    if not domains or domain not in domains:
        raise Error("Домен URL должен быть в списке разрешённых")
    prefix = text(body.get("path_prefix") or "/", "Путь публикаций", 200, True)
    if not prefix.startswith("/") or prefix.startswith("//"):
        raise Error("Путь публикаций должен начинаться с /")
    return {
        **common, "kind": kind, "url": url._replace(fragment="").geturl(), "domains": sorted(set(domains)),
        "path_prefix": prefix, "window_days": number(body.get("window_days", 30), "Окно публикаций", 1, 90),
        "per_poll": number(body.get("per_poll", 5), "Документы за сбор", 1, 30), "managed": True,
    }


def normalize_strategy(body):
    name = text(body.get("name", ""), "Код", 40, True)
    if not ID.fullmatch(name):
        raise Error("Введите код латиницей, например industry_region")
    goal = body.get("goal", "event_discovery")
    if not isinstance(goal, str) or goal not in STRATEGIES:
        raise Error("Выберите цель поиска")
    template = text(body.get("query", ""), "Поисковый запрос", 450, True)
    try:
        for _, name_field, spec, conv in Formatter().parse(template):
            if name_field is not None and (name_field not in VARIABLES or spec or conv):
                raise ValueError
    except ValueError as exc:
        raise Error("Допустимы только переменные {company}, {region}, {event}, {project}") from exc
    parameters = body.get("parameters", {})
    if not isinstance(parameters, dict):
        raise Error("Значения переменных должны быть объектом")
    bound = {key: text(parameters.get(key, ""), key, 100) for key in VARIABLES}
    if any(field is not None and not bound[field] for _, field, _, _ in Formatter().parse(template)):
        raise Error("Укажите значения всех переменных в запросе")
    excluded = [host(x) for x in values(body.get("exclude_domains", []), "Исключённые домены")]
    domains = [host(x) for x in values(body.get("domains", []), "Разрешённые домены")]
    included = [d for d in domains if not any(d == x or d.endswith("." + x) for x in excluded)]
    if not included:
        raise Error("Оставьте хотя бы один разрешённый домен")
    return {
        "name": name, "label": text(body.get("label", name), "Название", 100, True), "goal": goal, "query": template,
        "parameters": bound, "rendered_query": text(template.format(**bound), "Сформированный запрос", 450, True),
        "domains": sorted(set(domains)), "include_domains": sorted(set(included)), "exclude_domains": sorted(set(excluded)),
        "region": text(body.get("region", ""), "Регион", 100), "niche": text(body.get("niche", ""), "Ниша", 100),
        "expected_events": values(body.get("expected_events", []), "События"),
        "products": values(body.get("products", []), "Продукты"),
        "window_days": number(body.get("window_days", 30), "Окно публикаций", 1, 90),
        "interval_seconds": number(body.get("interval_seconds", 3600), "Интервал", 300, 2_592_000),
        "quota": number(body.get("quota", 1), "Запросы в день", 1, 12),
        "max_attempts": number(body.get("max_attempts", 2), "Попытки в день", 1, 12),
        "result_limit": number(body.get("result_limit", 5), "Лимит результатов", 1, 5),
    }


def configurations(store, kind):
    return {row["id"]: {**json.loads(row["settings"]), "state": row["state"], "version": row["version"],
                        "updated_at": row["updated_at"]}
            for row in store.rows("SELECT * FROM workbench_config WHERE kind=? ORDER BY id", (kind,))}


def source_settings(store):
    out = {spec["name"]: {**spec, "label": spec.get("label", spec["name"]), "version": 0, "managed": False,
                          "state": "active" if spec.get("enabled") else "paused", "priority": 50}
           for spec in yaml_sources()}
    for name, row in configurations(store, "source").items():
        out[name] = {**out.get(name, {}), **row}
    return out


def record_audit(db, action, kind, key, before=None, after=None, actor="admin"):
    db.execute("INSERT INTO workbench_audit(actor,action,kind,entity_id,before,after) VALUES (?,?,?,?,?,?)",
               (actor, action, kind, key, encode(before), encode(after)))


def fingerprint(config):
    return hashlib.sha256(encode(config).encode()).hexdigest()


def preview_source(store, body):
    name = text(body.get("name", ""), "Код", 40, True)
    builtin = next((row for row in yaml_sources() if row["name"] == name), None)
    if builtin and builtin["kind"] not in {"rss", "niche_html"}:
        raise Error("Для этого адаптера проверка доступна через «Запустить сбор»")
    if builtin:
        body = {**builtin, **body, "url": builtin["url"], "kind": builtin["kind"]}
    config = normalize_source(body)
    started = time.monotonic()
    try:
        kind, code, docs = PublicSource(config).inspect(number(body.get("sample", 3), "Число образцов", 1, 5))
    except (OSError, ValueError, SyntaxError) as exc:
        description = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        with store.transaction():
            record_audit(store.db, "test_failed", "source", name, after={"error": description})
        raise Error(f"Проверка источника завершилась ошибкой: {description}", 422) from exc
    samples = [{
        "title": d.title, "url": d.url, "published_at": None if d.meta.get("publication_date_unknown") else d.published_at,
        "text": d.text[:360], "duplicate": bool(store.rows("SELECT 1 FROM raw_news WHERE url=? LIMIT 1", (d.url,))),
    } for d in docs]
    verified = any(row["published_at"] and row["text"] for row in samples)
    elapsed = round((time.monotonic() - started) * 1000)
    with store.transaction():
        if verified and not builtin:
            store.db.execute("DELETE FROM workbench_previews WHERE expires_at<=?", (time.time(),))
            store.db.execute("INSERT OR REPLACE INTO workbench_previews VALUES (?,?)",
                             (fingerprint(config), time.time() + 1800))
        record_audit(store.db, "test_succeeded" if verified else "test_empty", "source", name,
                     after={"samples": len(samples), "http_status": code, "latency_ms": elapsed})
    return {"verified": verified, "adapter": kind, "http_status": code, "latency_ms": elapsed, "samples": samples}


def save(store, kind, body):
    key = text(body.get("name", ""), "Код", 40, True)
    builtin = next((row for row in yaml_sources() if row["name"] == key), None) if kind == "source" else None
    state = body.get("state", "draft")
    if not isinstance(state, str) or state not in STATES:
        raise Error("Недопустимый статус")
    with store.transaction():
        prior = (source_settings(store) if kind == "source" else configurations(store, kind)).get(key)
        version = number(body.get("version", 0), "Версия", 0, 100_000_000)
        if version != (prior or {}).get("version", 0):
            raise Error("Настройки изменились. Обновите страницу и повторите действие", 409)
        merged = {**(prior or {}), **body}
        config = normalize_source(merged, builtin) if kind == "source" else normalize_strategy(merged)
        if kind == "source" and not builtin and state == "active":
            unchanged = prior and prior["state"] in {"active", "paused", "archived"} and prior.get("verified") and all(
                prior.get(k) == v for k, v in config.items())
            receipt = store.rows("SELECT 1 FROM workbench_previews WHERE fingerprint=? AND expires_at>?",
                                 (fingerprint(config), time.time()))
            if not (unchanged or receipt):
                raise Error("Сначала проверьте текущие настройки источника", 409)
            config["verified"] = True
        elif prior and prior.get("verified") and all(prior.get(k) == v for k, v in config.items()):
            config["verified"] = True
        store.db.execute(
            "INSERT INTO workbench_config(kind,id,settings,state,version) VALUES (?,?,?,?,?)"
            " ON CONFLICT(kind,id) DO UPDATE SET settings=excluded.settings,state=excluded.state,"
            " version=excluded.version,updated_at=CURRENT_TIMESTAMP", (kind, key, encode(config), state, version + 1))
        if kind == "source" and prior and any(prior.get(k) != config.get(k) for k in ("interval_seconds", "url")):
            poll = store.get_state("poll:" + key)
            if poll.get("last_success"):
                store.set_state("poll:" + key, {**poll, "next_at": poll["last_success"] + config["interval_seconds"]})
        if kind == "source" and state != "active":
            store.db.execute("UPDATE workbench_source_jobs SET state='cancelled',finished_at=?,error='source_paused'"
                             " WHERE source=? AND state='queued'", (time.time(), key))
        record_audit(store.db, "save", kind, key, prior, {**config, "state": state, "version": version + 1})
    return {**config, "state": state, "version": version + 1}


def runtime_sources(ctx, defaults, scope=None):
    configs = configurations(ctx.store, "source")
    base = {src.name: src for src in defaults}
    for key, cfg in configs.items():
        if cfg["state"] != "active":
            base.pop(key, None)
            continue
        if scope is not None and key not in scope and not cfg["managed"]:
            continue
        if cfg["managed"]:
            base[key] = PublicSource(cfg)
        else:
            orig = base.get(key) or next(iter(build_sources([key])), None)
            if orig:
                orig.interval = cfg["interval_seconds"]
                base[key] = orig
    return sorted(base.values(), key=lambda src: (-configs.get(src.name, {}).get("priority", 50), src.name))


def enqueue(store, key):
    with store.transaction():
        cfg = source_settings(store).get(key)
        if not cfg or cfg["state"] != "active":
            raise Error("Запуск доступен только для активного источника", 409)
        active = store.rows("SELECT * FROM workbench_source_jobs WHERE source=? AND state IN ('queued','running')", (key,))
        if active:
            return active[0]
        if store.rows("SELECT 1 FROM workbench_source_jobs WHERE source=? AND finished_at>? LIMIT 1",
                      (key, time.time() - 3)):
            return store.rows("SELECT * FROM workbench_source_jobs WHERE source=? ORDER BY rowid DESC LIMIT 1", (key,))[0]
        key_job = uuid4().hex
        store.db.execute("INSERT INTO workbench_source_jobs(id,source,state) VALUES (?,?,'queued')", (key_job, key))
        record_audit(store.db, "enqueue", "source", key, after={"job_id": key_job})
        return store.rows("SELECT * FROM workbench_source_jobs WHERE id=?", (key_job,))[0]


def run_source_job(ctx, src, job_id):
    from .stages import collector

    start = time.time()
    with ctx.store.transaction():
        claimed = ctx.store.db.execute(
            "UPDATE workbench_source_jobs SET state='running',started_at=? WHERE id=? AND state='queued'",
            (start, job_id)).rowcount
    if not claimed:
        return 0
    received, error = None, None
    try:
        # Используется тот же атомарный collector, что и для планового сбора.
        received = collector.run(ctx, sources=[src], collection_id="workbench:" + job_id, started=start)
        poll = ctx.store.get_state("poll:" + src.name)
        error = poll.get("error")
        if poll.get("status") != "live_verified":
            error = error or poll.get("status") or "collector_unavailable"
    except Exception as exc:
        error = type(exc).__name__
    with ctx.store.transaction():
        ctx.store.db.execute("UPDATE workbench_source_jobs SET state=?,finished_at=?,received=?,error=?,latency_ms=? WHERE id=?",
                             ("failed" if error else "succeeded", time.time(), received, error,
                              round((time.time() - start) * 1000), job_id))
    return received or 0


def strategy_task(cfg):
    return {"kind": cfg["goal"], "query": cfg["rendered_query"], "domains": cfg["include_domains"],
            "topic": "news", "profile": cfg["name"], "window_days": cfg["window_days"],
            "result_limit": cfg["result_limit"], "interval_seconds": cfg["interval_seconds"], "quota": cfg["quota"],
            "max_attempts": cfg["max_attempts"]}


def active_search_tasks(store, day):
    tasks = []
    for cfg in configurations(store, "strategy").values():
        if cfg["state"] != "active":
            continue
        usage = store.get_state("strategy:" + cfg["name"])
        if usage.get("next_at", 0) > time.time():
            continue
        if usage.get("day") == day and (usage.get("requests", 0) >= cfg["quota"] or usage.get("attempts", 0) >= cfg["max_attempts"]):
            continue
        tasks.append(strategy_task(cfg))
    return tasks


def strategy_progress(store, task, day, *, requested, credits=None, error=None):
    if not (key := task.get("profile")):
        return
    usage = store.get_state("strategy:" + key)
    today = usage if usage.get("day") == day else {}
    result = {"at": timestamp(), "credits": credits, "error": error, "requested": requested}
    store.set_state("strategy:" + key, {
        "day": day, "requests": today.get("requests", 0) + int(requested),
        "attempts": today.get("attempts", 0) + 1, "next_at": time.time() + task["interval_seconds"],
        "history": [result, *usage.get("history", [])][:25],
    })


def preview_strategy(store, body):
    config = normalize_strategy(body)
    task = strategy_task(config)
    client = Tavily()
    if client.provider != "tavily" or not client.key:
        raise Error("Для проверки задайте TAVILY_API_KEY и SEARCH_PROVIDER=tavily на сервере", 422)
    day = datetime.now(timezone.utc).date().isoformat()
    with store.transaction():
        usage = store.get_state("workbench:preview:" + day)
        if usage.get("requests", 0) >= 12 or time.time() - usage.get("at", 0) < 3:
            raise Error("Лимит тестовых запросов. Повторите позже", 429)
        store.set_state("workbench:preview:" + day, {"requests": usage.get("requests", 0) + 1, "at": time.time()})
    start, end = news_window(task["window_days"])
    try:
        results, credits = client.search(task["query"], task["domains"], start, end, "news")
    except (SourceUnavailable, OSError) as exc:
        raise Error(f"Поисковый провайдер не выполнил запрос ({getattr(exc, 'code', type(exc).__name__)})", 422) from exc
    allowed = set(task["domains"])
    samples = []
    for item in results[:task["result_limit"]]:
        try:
            url = canonical_url(item.get("url"), allowed)
        except (ValueError, TypeError, AttributeError):
            continue
        samples.append({"title": str(item.get("title", ""))[:180], "url": url, "text": str(item.get("content", ""))[:360]})
    with store.transaction():
        record_audit(store.db, "preview", "strategy", config["name"], after={"samples": len(samples), "credits": credits})
    return {"query": task["query"], "samples": samples, "credits": credits}


def source_rows(store, query):
    configs = source_settings(store)
    rows = registry(store, specs=list(configs.values()), since=first(query, "from"), until=first(query, "to"))
    needle = first(query, "q", "").casefold()
    out = []
    for row in rows:
        key = row["name"]
        cfg = configs[key]
        row.update({name: cfg.get(name) for name in ("label", "state", "priority", "version", "managed", "purpose",
                                                     "domains", "path_prefix", "window_days", "per_poll")})
        if needle and needle not in (row["label"] + " " + key + " " + (row["url"] or "")).casefold():
            continue
        if any(query.get(name) and str(row.get(name)) not in query[name]
               for name in ("kind", "niche", "region", "status", "state", "priority")):
            continue
        out.append(row)
    sort = first(query, "sort", "label")
    if sort in {"yield_per_100_docs", "failures", "last_success", "documents", "latency_ms", "priority"}:
        return sorted(out, key=lambda row: (row.get(sort) is None, -(row.get(sort) or 0), row["name"]))
    return sorted(out, key=lambda row: row["label"].casefold())


def first(q, key, default=None):
    return (q.get(key) or [default])[0]


def paging(q, default=25):
    return number(first(q, "page", 1), "Страница", 1, 100_000), number(first(q, "per_page", default), "Строк на страницу", 1, 100)


def page_rows(rows, q):
    page, size = paging(q)
    return {"items": rows[(page - 1) * size:page * size], "total": len(rows), "page": page, "per_page": size}


def csv_sources(rows):
    sink = io.StringIO(newline="")
    fields = ("name", "label", "kind", "url", "niche", "region", "priority", "state", "status", "last_success",
              "next_at", "latency_ms", "documents", "events", "fulltext_documents", "yield_per_100_docs", "failures")
    writer = csv.DictWriter(sink, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({key: "'" + value if isinstance(value := row.get(key), str) and
                         (value.startswith(("\r", "\t", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))) else value
                         for key in fields})
    return sink.getvalue().encode("utf-8")


def manual_source(store, name):
    cfg = source_settings(store).get(name)
    if not cfg or cfg["state"] != "active":
        return None
    if cfg["managed"]:
        return PublicSource(cfg)
    src = next(iter(build_sources([name])), None)
    if src:
        src.interval = cfg["interval_seconds"]
    return src


def recover_jobs(store):
    # Не повторяем автоматически незавершённый запрос после рестарта: внешний сбор мог завершиться.
    with store.transaction():
        store.db.execute("UPDATE workbench_source_jobs SET state='failed',finished_at=?,error='worker_restarted'"
                         " WHERE state='running'", (time.time(),))


def date_value(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except (ValueError, TypeError) as exc:
        raise Error("Укажите дату в формате ГГГГ-ММ-ДД") from exc


def snapshot(ctx, diag, query):
    store = ctx.store
    q = store.rows
    filters = Filters.from_query(query)
    since, until = date_value(filters.date_from), date_value(filters.date_to)
    if since and until and since > until:
        raise Error("Начальная дата позже конечной")
    source = filters.source
    cohort = (source, source, since, since, until, until)
    cases = {}
    conditions = """(? IS NULL OR r.source=?) AND (? IS NULL OR substr(r.published_at,1,10)>=?)
        AND (? IS NULL OR substr(r.published_at,1,10)<=?)"""
    for kind in ("product", "risk"):
        event_filter = Filters(since, until, source, filters.stage, filters.event_type,
                               kind == "risk", kind == "product")
        base, args = diag._base("event", event_filter)
        counts = q(f"""SELECT COUNT(*) facts, COUNT(e.inn) identified,
                  COUNT(CASE WHEN c.is_msp=1 THEN 1 END) eligible,
                  COUNT(CASE WHEN e.is_valid=1 THEN 1 END) validated,
                  COUNT(CASE WHEN EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.kind=?) THEN 1 END) matched,
                  COUNT(CASE WHEN EXISTS(SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.kind=? AND t.status='active') THEN 1 END) active,
                  COUNT(CASE WHEN a.status='not_found' THEN 1 END) unresolved
                  FROM ({base}) a JOIN company_events e ON e.id=a.id LEFT JOIN companies c ON c.inn=e.inn""",
                   (kind, kind, *args))[0]
        cases[kind] = {"events": counts, "losses": diag.counts(event_filter)["event"]["reasons"]}
    stage_queries = {
        "collector": ("SELECT COUNT(*) n,MAX(fetched_at) last_at FROM raw_news r WHERE " + conditions, cohort),
        "parser": ("SELECT COUNT(*) n,MIN(fetched_at) oldest FROM raw_news r WHERE status='new' AND " + conditions, cohort),
        "mapper": ("SELECT COUNT(*) n,MIN(e.created_at) oldest FROM company_events e JOIN raw_news r ON r.id=e.raw_id WHERE e.status='pending' AND " + conditions, cohort),
        "validator": ("SELECT COUNT(*) n,MIN(e.created_at) oldest FROM company_events e JOIN raw_news r ON r.id=e.raw_id WHERE e.status='mapped' AND " + conditions, cohort),
        "intelligence": ("SELECT COUNT(*) n,MIN(e.updated_at) oldest FROM intelligence_queue i JOIN company_events e ON e.id=i.event_id JOIN raw_news r ON r.id=e.raw_id WHERE " + conditions, cohort),
        "rules": ("SELECT COUNT(*) n,MIN(e.created_at) oldest FROM company_events e JOIN raw_news r ON r.id=e.raw_id WHERE e.status='validated' AND e.is_valid=1 AND e.ruled_at IS NULL AND " + conditions, cohort),
        "ranker": ("SELECT COUNT(*) n,MIN(t.created_at) oldest FROM triggers t JOIN company_events e ON e.id=t.event_id JOIN raw_news r ON r.id=e.raw_id WHERE t.status='active' AND t.score IS NULL AND " + conditions, cohort),
    }
    scheduler = store.get_state("scheduler")
    stages = {name: q(sql, args)[0] for name, (sql, args) in stage_queries.items()}
    measurements = q("""WITH runs AS (
        SELECT *,ROW_NUMBER() OVER (PARTITION BY stage ORDER BY latency_ms,id) AS pos,
            COUNT(*) OVER (PARTITION BY stage) AS total FROM workbench_stage_runs WHERE at>=datetime('now','-24 hours'))
        SELECT stage,MAX(at) last_run,SUM(CASE WHEN error IS NOT NULL THEN 1 ELSE 0 END) errors,
            MAX(CASE WHEN pos=(total*50+99)/100 THEN latency_ms END) p50,
            MAX(CASE WHEN pos=(total*95+99)/100 THEN latency_ms END) p95 FROM runs GROUP BY stage""")
    for run in measurements:
        if run["stage"] in stages:
            stages[run["stage"]].update(run)
    for name in ("parser", "mapper", "validator", "intelligence", "rules", "ranker"):
        oldest = stages[name]["oldest"]
        stages[name]["age_seconds"] = max(0, round(time.time() - datetime.fromisoformat(oldest).replace(tzinfo=timezone.utc).timestamp())) if oldest else None
    groups = q("SELECT kind, COUNT(*) n FROM recommendations GROUP BY kind")
    source_list = source_rows(store, query)
    msp_state = store.get_state("msp_registry")
    return {
        "as_of": timestamp(), "funnel": cases, "stages": stages, "scheduler": scheduler,
        "workers": ctx.settings["pipeline"]["workers"], "sources": source_list,
        "recommendations": {row["kind"]: row["n"] for row in groups},
        "hypotheses": q("SELECT state, COUNT(*) n FROM hypotheses GROUP BY state"),
        "llm_configured": bool(ctx.llm or ctx.rank_llm),
        "tavily_configured": bool(Tavily().key), "tavily_status": store.get_state("tavily").get("status"),
        "msp": msp_state,
        "diagnostics": diag.counts(filters), "options": diag.options(),
        "documents": q("SELECT r.source_type, r.status, COUNT(*) n FROM raw_news r WHERE " + conditions +
                       " GROUP BY r.source_type,r.status ORDER BY n DESC", cohort),
    }


def pipeline_jobs(store, query):
    name = first(query, "stage", "collector")
    if name not in {"collector", "parser", "mapper", "validator", "intelligence", "rules", "ranker", "verification"}:
        raise Error("Неизвестный этап")
    if name == "collector":
        select = """SELECT id,source,state status,created_at at,COALESCE(error,'') reason, NULL inn, NULL model,
                           latency_ms, NULL attempts, NULL next_retry FROM workbench_source_jobs"""
    elif name == "parser":
        select = """SELECT id,source,status,fetched_at at,COALESCE(llm_error,outcome_code,'') reason,NULL inn,
                    (SELECT model FROM llm_calls l WHERE l.raw_id=raw_news.id ORDER BY l.id DESC LIMIT 1) model,
                    CAST((julianday(processed_at)-julianday(fetched_at))*86400000 AS INTEGER) latency_ms,
                    NULL attempts,NULL next_retry FROM raw_news"""
    elif name == "verification":
        select = """SELECT v.id,'verification' source,v.state status,h.first_seen at,COALESCE(v.last_error,v.predicate) reason,
                    h.inn,NULL model,NULL latency_ms,v.attempts,v.next_at next_retry
                    FROM verification_tasks v JOIN hypotheses h ON h.id=v.hypothesis_id"""
    else:
        criteria = {
            "mapper": "e.status IN ('pending','not_found') OR e.mapping_status='error'",
            "validator": "e.status='mapped' OR e.is_valid=0",
            "intelligence": "EXISTS (SELECT 1 FROM intelligence_queue i WHERE i.event_id=e.id)",
            "rules": "e.status='validated' AND e.is_valid=1",
            "ranker": "EXISTS (SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.status='active' AND t.score IS NULL)",
        }
        select = f"""SELECT e.id,e.source,e.status,e.updated_at at,COALESCE(e.reason_code,'') reason,e.inn,
                     NULL model,NULL latency_ms,e.map_attempts attempts,e.retry_at next_retry
                     FROM company_events e WHERE {criteria[name]}"""
    filters, args = [], []
    for field in ("source", "status", "reason", "inn", "model"):
        if first(query, field):
            filters.append(f"{field}=?")
            args.append(first(query, field))
    if first(query, "q"):
        needle = text(first(query, "q"), "Поиск", 120)
        filters.append("(instr(id,?)>0 OR instr(COALESCE(inn,''),?)>0)")
        args.extend([needle, needle])
    for key, op in (("from", ">="), ("to", "<=")):
        if value := date_value(first(query, key)):
            filters.append(f"substr(at,1,10){op}?")
            args.append(value)
    tail = " WHERE " + " AND ".join(filters) if filters else ""
    page, size = paging(query)
    return {"items": store.rows(f"SELECT * FROM ({select}){tail} ORDER BY at DESC,id LIMIT ? OFFSET ?", (*args,size,(page-1)*size)),
            "total": store.rows(f"SELECT COUNT(*) n FROM ({select}){tail}", tuple(args))[0]["n"],
            "page": page, "per_page": size, "as_of": timestamp()}


DEFINITIONS = {
    "availability": ["Доступность источников", "Успешные последние опросы / активные источники с известным исходом", "%", "poll:*", "Текущий снимок; без проверки не считаются"],
    "fulltext": ["Полный текст", "Документы статьи / документы с отметкой объёма текста", "%", "raw_news.meta", "По источникам с телеметрией объёма текста"],
    "mapping": ["Покрытие ИНН", "Факты с ИНН / извлечённые факты в срезе", "%", "company_events", "Покрытие; точность требует разметки"],
    "precision": ["Точность, полнота, P@K", "Совпадение с независимой разметкой", "%", "оценочная выборка", "Нужна независимая размеченная выборка"],
    "yield": ["Продуктовый выход", "Активные уникальные пары ИНН + продукт на 100 обработанных документов", "пар / 100", "raw_news, company_events, triggers", "Считается на источник, реестры показаны отдельно"],
    "confirmation": ["Доля подтверждённых", "Гипотезы supported / (supported + refuted + closed + expired)", "%", "hypotheses", "Pending показаны отдельно; closed/expired в знаменателе"],
    "lead": ["От первого обнаружения до подтверждения", "Первый supported минус первое обнаружение", "часы", "hypotheses, hypothesis_history", "Сопоставимое разделение replay/live требует метки запуска"],
    "parse": ["От сбора до завершения парсинга", "processed_at − fetched_at, квантили p50/p95", "мс", "raw_news", "Дата обработки включает ожидание очереди"],
    "publish": ["От публикации до извлечения", "processed_at − published_at, p50/p95", "мс", "raw_news", "Только известные метки с временем, исключены отрицательные интервалы"],
    "throughput": ["Поступление и обработка", "Число записей на UTC-день по fetched_at и processed_at", "документов", "raw_news", "Срез по времени выполнения, две независимые серии"],
    "backlog": ["Возраст старейшей записи", "Сейчас минус первая отметка в очереди стадии", "секунды", "очереди движка", "Пустая очередь не имеет возраста"],
    "llm": ["Вызовы и токены LLM", "Попытки, токены и p50/p95 успешных вызовов", "запросов / токенов / мс", "llm_calls", "Неизвестные токены не заменены нулём"],
    "cost": ["Расходы и стоимость лида", "Фактические кредиты; денежная стоимость при известном тарифе", "кредиты / ₽", "Tavily, журнал LLM", "Денежного тарифа в хранилище нет"],
}


def metrics(ctx, diag, query):
    store = ctx.store
    as_of = timestamp()
    since = date_value(first(query, "from")) or (datetime.now(timezone.utc) - timedelta(days=29)).date().isoformat()
    until = date_value(first(query, "to")) or as_of[:10]
    if since > until:
        raise Error("Начальная дата позже конечной")
    source = first(query, "source")
    q = store.rows
    bound = (since, until, source, source)
    by_day = q("""SELECT day,SUM(fetched) fetched,SUM(processed) processed FROM (
          SELECT substr(fetched_at,1,10) day,COUNT(*) fetched,0 processed FROM raw_news
          WHERE substr(fetched_at,1,10) BETWEEN ? AND ? AND (? IS NULL OR source=?) GROUP BY 1
          UNION ALL
          SELECT substr(processed_at,1,10),0,COUNT(*) FROM raw_news
          WHERE substr(processed_at,1,10) BETWEEN ? AND ? AND (? IS NULL OR source=?) GROUP BY 1)
          GROUP BY day ORDER BY day LIMIT 370""", (*bound,*bound))
    def percentiles(statement, args):
        return q(f"""WITH valueset AS ({statement}),
                  ranked AS (SELECT value,ROW_NUMBER() OVER(ORDER BY value) pos,COUNT(*) OVER() n FROM valueset WHERE value>=0)
                  SELECT COALESCE(MAX(n),0) n,ROUND(MAX(CASE WHEN pos=(n*50+99)/100 THEN value END),1) p50,
                  ROUND(MAX(CASE WHEN pos=(n*95+99)/100 THEN value END),1) p95 FROM ranked""", args)[0]
    latencies = {
        "parse": percentiles("SELECT (julianday(processed_at)-julianday(fetched_at))*86400000 value FROM raw_news "
                             "WHERE substr(processed_at,1,10) BETWEEN ? AND ? AND (? IS NULL OR source=?)", bound),
        "publish": percentiles("SELECT (julianday(processed_at)-julianday(published_at))*86400000 value FROM raw_news "
                                "WHERE length(published_at)>10 AND substr(processed_at,1,10) BETWEEN ? AND ? "
                                "AND (? IS NULL OR source=?)", bound),
        "lead": percentiles("SELECT (julianday(MIN(o.recorded_at))-julianday(h.first_seen))*24 value "
                             "FROM hypotheses h JOIN hypothesis_history o ON h.id=o.hypothesis_id WHERE o.state='supported' "
                             "GROUP BY h.id HAVING substr(MIN(o.recorded_at),1,10) BETWEEN ? AND ?", (since,until)),
        "llm": percentiles("SELECT latency_ms value FROM llm_calls l LEFT JOIN raw_news r ON r.id=l.raw_id "
                           "WHERE outcome='ok' AND substr(ts,1,10) BETWEEN ? AND ? AND (? IS NULL OR r.source=?)", bound),
    }
    mapped = q("""SELECT COUNT(e.inn) identified,COUNT(*) n FROM company_events e JOIN raw_news r ON e.raw_id=r.id
                  WHERE substr(r.published_at,1,10) BETWEEN ? AND ? AND (? IS NULL OR r.source=?)
                    AND e.parent_id IS NULL AND COALESCE(e.reason_code,'')!='industry_group'""", bound)[0]
    return {"as_of": as_of, "from": since, "to": until, "definitions": DEFINITIONS, "by_day": by_day, "mapping": mapped,
            "latencies": latencies,
            "llm": q("""SELECT provider,task,outcome,COUNT(*) n,SUM(attempts) attempts,SUM(prompt_tokens) prompt_tokens,
                         SUM(completion_tokens) completion_tokens FROM llm_calls l LEFT JOIN raw_news r ON r.id=l.raw_id
                         WHERE substr(ts,1,10) BETWEEN ? AND ? AND (? IS NULL OR r.source=?)
                         GROUP BY provider,task,outcome ORDER BY n DESC""", bound),
            "sources": source_rows(store, query), "tavily": {key: store.get_state("tavily").get(key)
                                                               for key in ("day", "requests", "status")},
            "hypotheses": q("SELECT state,COUNT(*) n FROM hypotheses GROUP BY state")}


def radar(ctx, query):
    store = ctx.store
    page, size = paging(query)
    clause, args = [], []
    for field in ("state", "region", "inn"):
        if arg := first(query, field):
            clause.append(f"h.{field}=?")
            args.append(arg)
    if arg := first(query, "event_type"):
        clause.append("EXISTS(SELECT 1 FROM hypothesis_evidence l JOIN event_evidence e ON l.evidence_id=e.id"
                      " WHERE l.hypothesis_id=h.id AND e.event_type=?)")
        args.append(arg)
    if arg := first(query, "source"):
        clause.append("EXISTS(SELECT 1 FROM hypothesis_evidence l JOIN event_evidence e ON l.evidence_id=e.id"
                      " WHERE l.hypothesis_id=h.id AND e.source=?)")
        args.append(arg)
    for key, op in (("from", ">="), ("to", "<=")):
        if value := date_value(first(query, key)):
            clause.append(f"substr(h.first_seen,1,10){op}?")
            args.append(value)
    where = (" WHERE " + " AND ".join(clause)) if clause else ""
    base = " FROM hypotheses h" + where
    items = store.rows("SELECT h.*" + base + " ORDER BY first_seen DESC,id LIMIT ? OFFSET ?", (*args, size, (page-1)*size))
    for item in items:
        item["checks"] = json.loads(item["checks"])
        item["verification"] = store.rows("SELECT predicate,state,attempts,next_at,last_error FROM verification_tasks "
                                          "WHERE hypothesis_id=? ORDER BY id", (item["id"],))
        item["evidence"] = store.rows("SELECT e.* FROM event_evidence e JOIN hypothesis_evidence h ON h.evidence_id=e.id "
                                      "WHERE h.hypothesis_id=? ORDER BY e.id", (item["id"],))
        for evidence in item["evidence"]:
            evidence.pop("payload", None)
    return {"items": items, "total": store.rows("SELECT COUNT(*) n" + base, tuple(args))[0]["n"], "page": page,
            "per_page": size, "as_of": timestamp(),
            "trends": [{**r, "payload": json.loads(r["payload"])} for r in store.rows(
                "SELECT * FROM trend_snapshots ORDER BY as_of DESC,topic,region LIMIT 30")],
            "version": admin.versions()["radar"]}


def audit_rows(store, query):
    items = []
    where, args = [], []
    needle = text(first(query, "q", ""), "Поиск", 180)
    if needle:
        where.append("(instr(entity_id,?)>0 OR instr(COALESCE(after,''),?)>0)")
        args.extend([needle, needle])
    for field in ("kind", "action", "actor"):
        if value := first(query, field):
            where.append(f"{field}=?")
            args.append(value)
    for key, op in (("from", ">="), ("to", "<=")):
        if value := date_value(first(query, key)):
            where.append(f"substr(created_at,1,10){op}?")
            args.append(value)
    tail = (" WHERE " + " AND ".join(where)) if where else ""
    page, size = paging(query)
    for row in store.rows(f"SELECT * FROM workbench_audit{tail} ORDER BY id DESC LIMIT ? OFFSET ?", (*args,size,(page-1)*size)):
        for field in ("before", "after"):
            row[field] = json.loads(row[field]) if row[field] else None
        items.append(row)
    decision_where = """ FROM company_events e WHERE (?='' OR e.id=? OR e.inn=? OR e.raw_id=?) AND
                           (? IS NULL OR e.source=?) AND (? IS NULL OR e.status=?) AND (? IS NULL OR e.reason_code=?)
                           AND (? IS NULL OR substr(e.updated_at,1,10)>=?)
                           AND (? IS NULL OR substr(e.updated_at,1,10)<=?)"""
    decision_args = (needle,needle,needle,needle,*[value for key in ("source","status","reason","from","to")
                                                  for value in (first(query,key),)*2])
    events = store.rows("SELECT e.id,e.inn,e.raw_id,e.event_type,e.source,e.status,e.reason_code,e.updated_at"
                        + decision_where + " ORDER BY e.updated_at DESC,e.id LIMIT ? OFFSET ?", (*decision_args,size,(page-1)*size))
    decisions_total = store.rows("SELECT COUNT(*) n" + decision_where, decision_args)[0]["n"]
    journal = store.rows("""SELECT id,hypothesis_id,state,opportunity,recorded_at FROM hypothesis_history
                            WHERE (?='' OR hypothesis_id=?) ORDER BY id DESC LIMIT ?""", (needle,needle,size))
    return {"items": items, "total": store.rows("SELECT COUNT(*) n FROM workbench_audit" + tail, tuple(args))[0]["n"],
            "decisions": events, "decisions_total": decisions_total, "hypotheses": journal, "page": page, "per_page": size}


def get(ctx, diag, route, query):
    store = ctx.store
    parts = route.split("/")
    if route == "snapshot":
        return snapshot(ctx, diag, query)
    if route in {"sources", "sources.csv"}:
        date_value(first(query, "from"))
        date_value(first(query, "to"))
        rows = source_rows(store, query)
        if route.endswith(".csv"):
            return csv_sources(rows)
        all_sources = source_rows(store, {}) if query else rows
        facets = {k: sorted({str(r[k]) for r in all_sources if r.get(k) is not None})
                  for k in ("kind", "niche", "region", "status", "state", "priority")}
        return {**page_rows(rows, query), "facets": facets, "as_of": timestamp()}
    if len(parts) == 2 and parts[0] == "sources":
        key = parts[1]
        rows = source_rows(store, {})
        row = next((r for r in rows if r["name"] == key), None)
        if not row:
            raise Error("Источник не найден", 404)
        return {**row, "config": source_settings(store)[key],
                "jobs": store.rows("SELECT * FROM workbench_source_jobs WHERE source=? ORDER BY rowid DESC LIMIT 30", (key,)),
                "history": store.rows("SELECT * FROM workbench_collection_history WHERE source=? ORDER BY id DESC LIMIT 30", (key,)),
                "documents": store.rows("SELECT id,title,url,published_at,n_events FROM raw_news WHERE source=? "
                                        "ORDER BY fetched_at DESC LIMIT 5", (key,)),
                "audit": audit_rows(store, {"q": [key]})["items"]}
    if route == "strategies":
        rows = list(configurations(store, "strategy").values())
        for row in rows:
            row["usage"] = store.get_state("strategy:" + row["name"])
        defaults = [c.get("tasks", []) for c in yaml_sources() if c["kind"] == "tavily"]
        return {"items": rows, "defaults": defaults[0] if defaults else [], "status": store.get_state("tavily"),
                "configured": bool(Tavily().key), "source_state": source_settings(store).get("tavily", {}).get("state")}
    if route == "funnel":
        return funnel_items(store, diag, query)
    if route == "pipeline":
        return pipeline_jobs(store, query)
    if route == "signals":
        return radar(ctx, query)
    if route == "metrics":
        return metrics(ctx, diag, query)
    if route == "rules":
        return {"versions": admin.versions(), "scoring": admin.scoring_coefficients(),
                "events": diag.options()["event_types"], "policy": ctx.settings["pipeline"],
                "source_window_days": yaml.safe_load((ROOT / "config/sources.yaml").read_text())["news_window_days"],
                "reference": {name: (ROOT / "config" / name).read_text(encoding="utf-8") for name in
                              ("events.yaml", "rules.yaml", "scenarios.yaml", "weak_signals.yaml")}}
    if route == "audit":
        return audit_rows(store, query)
    if route == "diagnostics":
        level, reason = first(query, "level", "event"), first(query, "reason")
        if level not in {"document", "event"}:
            raise Error("Выберите документы или события")
        if key := first(query, "id"):
            item = diag.document_card(key) if level == "document" else diag.event_card(key)
            if not item:
                raise Error("Запись не найдена", 404)
            return item
        page, size = paging(query)
        return diag.list(level, Filters.from_query(query), reason, page, size)
    raise Error("Раздел не найден", 404)


def post(sched, route, body):
    store = sched.ctx.store
    if route == "sources/test":
        return preview_source(store, body), 200
    if route == "sources/save":
        return save(store, "source", body), 200
    if route == "sources/run":
        if getattr(sched, "queue_only", False):
            raise Error("Для ручного сбора запустите движок в режиме live", 409)
        return enqueue(store, text(body.get("name", ""), "Код", 40, True)), 202
    if route == "strategies/preview":
        return preview_strategy(store, body), 200
    if route == "strategies/save":
        return save(store, "strategy", body), 200
    if route == "rules/validate":
        return rules_preview(sched.ctx, body), 200
    raise Error("Действие не найдено", 404)


def funnel_items(store, diag, query):
    kind, step = first(query, "kind"), first(query, "step")
    if kind not in {"product", "risk"}:
        raise Error("Выберите продуктовые или рисковые события")
    criteria = {
        "facts": "1", "identified": "e.inn IS NOT NULL", "eligible": "c.is_msp=1", "validated": "e.is_valid=1",
        "matched": "EXISTS (SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.kind=?)",
        "active": "EXISTS (SELECT 1 FROM triggers t WHERE t.event_id=e.id AND t.kind=? AND t.status='active')",
        "unresolved": "a.status='not_found'",
    }
    if step not in criteria:
        raise Error("Неизвестный шаг")
    f = Filters.from_query(query)
    base, args = diag._base("event", Filters(f.date_from, f.date_to, f.source, f.stage, f.event_type,
                                            kind == "risk", kind == "product"))
    if step in {"matched", "active"}:
        args.append(kind)
    tail = (" FROM (" + base + ") a JOIN company_events e ON e.id=a.id LEFT JOIN companies c ON c.inn=e.inn"
            " WHERE " + criteria[step])
    page, size = paging(query)
    return {"items": store.rows("SELECT a.*" + tail + " ORDER BY a.published_at DESC,a.id LIMIT ? OFFSET ?", (*args,size,(page-1)*size)),
            "total": store.rows("SELECT COUNT(*) n" + tail, tuple(args))[0]["n"], "page": page, "per_page": size}


def rules_preview(ctx, body):
    """Evaluate an uploaded rules candidate through the same engine, without writes."""
    from .config import validate
    from .stages.rules import Rules, apply

    raw = text(body.get("yaml", ""), "YAML правил", 28_000, True)
    limit = number(body.get("limit", 25), "Размер выборки", 1, 100)
    try:
        if any(isinstance(token, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
               for token in yaml.scan(raw)):
            raise ValueError("Развёрните ссылки и якоря YAML перед проверкой")
        candidate = yaml.safe_load(raw)
        if not isinstance(candidate, dict) or set(candidate) - {"triggers","details","risk","blocking"}:
            raise ValueError("Допустимы разделы triggers, details, risk и blocking")
        if candidate.get("blocking", {}).get("liquidating_blocks_products", True) is not True:
            raise ValueError("Правило о ликвидации должно оставаться включённым")
        validate(ctx.settings, yaml.safe_load((ROOT / "config/events.yaml").read_text()),
                 candidate, yaml.safe_load((ROOT / "config/sources.yaml").read_text()))
        for details in candidate.get("details", {}).values():
            for value in details.values():
                for _, key, spec, conv in Formatter().parse(value.get("why", "")):
                    if key is not None and (key not in {"label","amount","okved","region","source"} or spec or conv):
                        raise ValueError("В пояснении правила задана неизвестная переменная")
        proposed = Rules.from_config(candidate, "candidate.yaml")
        current = Rules()
        items = []
        sample = ctx.store.rows("SELECT * FROM company_events WHERE is_valid=1 AND inn IS NOT NULL "
                                "ORDER BY updated_at DESC,id LIMIT ?", (limit,))
        for event in sample:
            company = ctx.store.company(event["inn"]) or {}
            before, _, _, _ = apply(ctx,current,event,company)
            after, _, _, _ = apply(ctx,proposed,event,company)
            def signature(matches):
                return sorted((entry["kind"],entry["trigger"],entry["rule_id"],entry["explanation"]) for entry in matches)
            if signature(before) != signature(after):
                items.append({"id":event["id"],"inn":event["inn"],"event_type":event["event_type"],
                              "before":[row["trigger"] for row in before],"after":[row["trigger"] for row in after]})
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as exc:
        # Ruamel/PyYAML messages can embed arbitrary snippets or huge input. Return a bounded diagnostic.
        message = str(exc).splitlines()[0][:230] if str(exc) else type(exc).__name__
        raise Error(f"Проверка правил: {message}",422) from exc
    return {"as_of":timestamp(),"sample":len(sample),"affected":len(items),"items":items,
            "version":hashlib.sha256(raw.encode()).hexdigest()[:12]}

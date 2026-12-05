"""SQLite-хранилище: реестр компаний, документы, события, выходные записи.

Конкурентный доступ: база в режиме WAL (читатели не блокируют писателя и наоборот),
busy_timeout 10 с. Каждый поток читает через своё соединение (HTTP-обработчики не ждут
опросчик источников), запись идёт через одно соединение под замком. При «database is locked»
операция повторяется с нарастающей паузой.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import sqlite3
from .event_intelligence import SCHEMA as INTELLIGENCE_SCHEMA, seed as seed_intelligence
from .textutil import norm_company, region_mentioned
import threading
import time
from pathlib import Path

log = logging.getLogger("engine.store")
BUSY_TIMEOUT_MS = 10_000
_RETRIES = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS companies (
    inn TEXT PRIMARY KEY, name TEXT, norm_name TEXT, okved TEXT, okved_extra TEXT,
    region TEXT, msp_category TEXT, reg_date TEXT, employees INTEGER,
    status TEXT DEFAULT 'active', founder_inn TEXT,
    ogrn TEXT, is_msp INTEGER DEFAULT 1, origin TEXT DEFAULT 'registry', checked_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_companies_norm ON companies(norm_name);
CREATE INDEX IF NOT EXISTS ix_companies_okved ON companies(okved);
-- 1. сборщик → «сырые новости»: status new → processed (фильтр + парсер)
CREATE TABLE IF NOT EXISTS raw_news (
    id TEXT PRIMARY KEY, source TEXT, source_type TEXT, url TEXT, title TEXT, text TEXT,
    published_at TEXT, meta TEXT, status TEXT DEFAULT 'new', n_events INTEGER, note TEXT,
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP, processed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_raw_status ON raw_news(status);
CREATE INDEX IF NOT EXISTS ix_raw_status_fetched ON raw_news(status,fetched_at);
CREATE INDEX IF NOT EXISTS ix_raw_type ON raw_news(source_type);
CREATE INDEX IF NOT EXISTS ix_law_updates ON raw_news(published_at) WHERE source='sozd';
-- 2. фильтр + парсер → «company events»: pending → (маппер) mapped | not_found → (валидатор) validated
CREATE TABLE IF NOT EXISTS company_events (
    id TEXT PRIMARY KEY, raw_id TEXT, parent_id TEXT,
    company_name TEXT, company_type TEXT, role TEXT, location TEXT, inn TEXT, alt_names TEXT,
    event_type TEXT, event_date TEXT, amount REAL, ref TEXT, okved_targets TEXT,
    quote TEXT, confidence REAL, parser TEXT, negated INTEGER DEFAULT 0, hedged INTEGER DEFAULT 0,
    source TEXT, source_type TEXT, url TEXT, title TEXT,
    status TEXT DEFAULT 'pending', map_reason TEXT,
    is_valid INTEGER, validation_reason TEXT, awaiting INTEGER DEFAULT 0, sources TEXT,
    ruled_at TEXT, rules_note TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_ce_status ON company_events(status);
CREATE INDEX IF NOT EXISTS ix_ce_key ON company_events(inn, event_type);
-- 5. правила → «triggers»; 6. ранжировщик проставляет score и rank
CREATE TABLE IF NOT EXISTS triggers (
    id TEXT PRIMARY KEY, event_id TEXT, inn TEXT, event_type TEXT, trigger TEXT, kind TEXT,
    event_date TEXT, explanation TEXT, rule_id TEXT, rule_source TEXT,
    status TEXT DEFAULT 'active', score REAL, rank INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_tr_event ON triggers(event_id);
CREATE VIEW IF NOT EXISTS recommendations AS
 SELECT t.inn || ':' || t.kind || ':' || t.trigger id, t.inn, t.kind, t.trigger, MAX(t.score) priority,
        COUNT(DISTINCT t.event_id) event_count FROM triggers t JOIN company_events e ON e.id=t.event_id
 WHERE t.status='active' AND t.score IS NOT NULL AND e.is_valid=1 GROUP BY t.inn,t.kind,t.trigger;
CREATE INDEX IF NOT EXISTS ix_tr_company_product ON triggers(inn,kind,trigger,status);
CREATE TABLE IF NOT EXISTS recommendation_notes (
    recommendation_id TEXT PRIMARY KEY, fingerprint TEXT, event_ids TEXT, focus TEXT
);
CREATE TABLE IF NOT EXISTS source_state (source TEXT PRIMARY KEY, state TEXT);
-- кеш Company Discovery: соответствие бренда (и контекста региона) юрлицу с доказательствами и сроком
CREATE TABLE IF NOT EXISTS brand_cache (
    brand TEXT, context TEXT, inn TEXT, status TEXT, reason TEXT, evidence TEXT, alternatives TEXT,
    checked_at TEXT, expires_at TEXT, PRIMARY KEY (brand, context)
);
-- телеметрия LLM: одна строка на попытку вызова провайдера (без ключей и текстов)
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT CURRENT_TIMESTAMP, task TEXT, provider TEXT, model TEXT,
    prompt_version TEXT, raw_id TEXT, outcome TEXT, error_code TEXT, attempts INTEGER, latency_ms REAL,
    prompt_tokens INTEGER, completion_tokens INTEGER
);
CREATE TABLE IF NOT EXISTS interpretation_queue (
    inn TEXT PRIMARY KEY, priority REAL, version INTEGER DEFAULT 1, next_at REAL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS queue_rank_interpretation AFTER UPDATE OF score,status ON triggers
WHEN OLD.score IS NOT NEW.score OR OLD.status IS NOT NEW.status
BEGIN
    INSERT INTO interpretation_queue (inn,priority) VALUES (NEW.inn,COALESCE(NEW.score,0))
    ON CONFLICT(inn) DO UPDATE SET version=version+1, priority=MAX(priority,excluded.priority), next_at=0;
END;
CREATE TABLE IF NOT EXISTS company_review_queue (inn TEXT PRIMARY KEY);
CREATE TRIGGER IF NOT EXISTS queue_changed_company AFTER UPDATE OF is_msp,status ON companies
WHEN (OLD.is_msp IS NOT NEW.is_msp OR OLD.status IS NOT NEW.status)
AND (NEW.is_msp=0 OR NEW.status IN ('liquidating','liquidated'))
AND EXISTS (SELECT 1 FROM triggers WHERE inn=NEW.inn AND kind='product' AND status='active')
BEGIN
    INSERT OR IGNORE INTO company_review_queue VALUES (NEW.inn);
END;
CREATE TRIGGER IF NOT EXISTS update_active_ranks AFTER UPDATE OF status ON triggers
WHEN OLD.status IS NOT NEW.status
BEGIN
    INSERT OR REPLACE INTO source_state VALUES ('rank_dirty','{"changed":true}');
END;
CREATE TABLE IF NOT EXISTS lookup_cache (key TEXT PRIMARY KEY, value TEXT, fetched_at REAL);
"""
# колонки, добавленные после первой версии схемы: старые БД догоняются ALTER TABLE
_MIGRATIONS = {
    "companies": {"ogrn": "TEXT", "is_msp": "INTEGER DEFAULT 1", "origin": "TEXT DEFAULT 'registry'",
                  "checked_at": "TEXT", "was_msp":"INTEGER DEFAULT 0", "legal_name":"TEXT", "norm_legal_name":"TEXT"},
    # диагностика «Почему нет сигнала»: машинные коды исхода в момент решения (старые записи — NULL)
    "triggers": {"base_weight":"REAL", "source_weight":"REAL", "relevance_score":"REAL",
                 "freshness_score":"REAL", "confidence_score":"REAL", "scored_on":"TEXT"},
    "recommendation_notes": {"provider": "TEXT"},
    "raw_news": {"parser_used": "TEXT", "outcome_code": "TEXT", "llm_error": "TEXT", "collection_id": "TEXT"},
    "company_events": {"reason_code": "TEXT", "reason_detail": "TEXT", "related_event_id": "TEXT",
                       "assertion": "TEXT", "attributes": "TEXT", "mapping_status":"TEXT",
                       "validation_status":"TEXT", "validated_at":"TEXT", "extraction_confidence":"REAL",
                       "retry_at":"REAL", "map_attempts":"INTEGER DEFAULT 0", "contradictory_sources":"TEXT", "origin_key":"TEXT", "enrichment":"TEXT"},
}

COMPANY_FIELDS = (
    "inn", "name", "norm_name", "okved", "okved_extra", "region",
    "msp_category", "reg_date", "employees", "status", "founder_inn",
    "ogrn", "is_msp", "origin", "checked_at", "legal_name", "norm_legal_name",
)


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False)
    conn.create_function("region_in_scope",2,lambda region,scope: region_mentioned(region or "",scope),deterministic=True)
    conn.create_function("normalize_name",1,norm_company,deterministic=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _retry(fn):
    """Повторить операцию при «database is locked/busy» (другой процесс или долгая транзакция)."""
    for attempt in range(_RETRIES):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or attempt == _RETRIES - 1:
                raise
            delay = 0.2 * 2 ** attempt
            log.warning("БД занята (%s), повтор через %.1f с", exc, delay)
            time.sleep(delay)


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _enc(v):
    """dict/list → JSON-строка, bool → 0/1; остальное как есть."""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, bool):
        return int(v)
    return v


class Store:
    def __init__(self, path: str | Path = "data/engine.db") -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self.db = _connect(self.path)  # соединение-писатель
        self.lock = threading.RLock()
        self._local = threading.local()
        self._readers: list[sqlite3.Connection] = []
        with self.lock:
            mode = _retry(lambda: self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0])
            if mode != "wal":
                log.warning("SQLite не перешла в режим WAL (%s), возможны блокировки", mode)
            self.db.execute("PRAGMA synchronous=NORMAL")
            _retry(lambda: self.db.executescript(SCHEMA))
            self.db.execute("BEGIN IMMEDIATE")
            for table, cols in _MIGRATIONS.items():
                have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
                for col, typ in cols.items():
                    if col not in have:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            if self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('tax_review_label')").rowcount:
                self.db.execute("UPDATE triggers SET trigger='Риск: проверить сведения ФНС' WHERE rule_id='R-TAX'"
                                " AND trigger='Риск: возможные трудности с погашением кредита'")
            if self.db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('review_old_products')").rowcount:
                self.db.execute("INSERT OR IGNORE INTO company_review_queue SELECT DISTINCT t.inn FROM triggers t "
                                "JOIN companies c ON c.inn=t.inn WHERE t.status='active' AND t.kind='product' "
                                "AND (c.is_msp=0 OR c.status IN ('liquidating','liquidated'))")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_companies_ogrn ON companies(ogrn) WHERE ogrn IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_companies_legal ON companies(norm_legal_name) WHERE norm_legal_name IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_raw_collection ON raw_news(collection_id) WHERE collection_id IS NOT NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_raw_url ON raw_news(url)")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_ce_raw ON company_events(raw_id)")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_ce_reason ON company_events(reason_code)")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_ce_pending_order ON company_events(created_at) WHERE status='pending'")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_ce_mapped_order ON company_events(created_at) WHERE status='mapped'")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_ce_map_retry ON company_events(retry_at) WHERE mapping_status='error'")
            self.db.execute("CREATE INDEX IF NOT EXISTS ix_ce_rules_wait ON company_events(created_at) "
                            "WHERE status='validated' AND is_valid=1 AND inn IS NOT NULL AND ruled_at IS NULL")

            self.db.commit()
            _retry(lambda: self.db.executescript(INTELLIGENCE_SCHEMA))
            from .workbench_admin import SCHEMA as WORKBENCH_SCHEMA

            _retry(lambda: self.db.executescript(WORKBENCH_SCHEMA))
            with self.db:
                seed_intelligence(self.db)

    def close_reader(self):
        conn = getattr(self._local, "conn", None)
        if conn:
            with self.lock:
                self._readers.remove(conn)
            conn.close()
            self._local.conn = None

    @contextmanager
    def transaction(self):
        if getattr(self._local, "atomic", False):
            self.db.execute("SAVEPOINT nested_stage_write")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK TO nested_stage_write")
                raise
            finally:
                self.db.execute("RELEASE nested_stage_write")
            return
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            self._local.atomic = True
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
            finally:
                self._local.atomic = False

    def _reader(self) -> sqlite3.Connection:
        if getattr(self._local, "atomic", False):
            return self.db
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = _connect(self.path)
            self._local.conn = conn
            with self.lock:
                self._readers.append(conn)
        return conn

    def close(self) -> None:
        with self.lock:
            for c in self._readers:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._readers.clear()
            self.db.close()

    def _q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return _retry(lambda: self._reader().execute(sql, args).fetchall())

    def _write(self, fn):
        """Запись под замком через соединение-писатель, с откатом при ошибке и повтором при блокировке."""
        if getattr(self._local, "atomic", False):
            return fn(self.db)

        def go():
            with self.lock:
                try:
                    result = fn(self.db)
                    self.db.commit()
                    return result
                except BaseException:
                    self.db.rollback()
                    raise
        return _retry(go)

    def _x(self, sql: str, args: tuple = ()) -> int:
        return self._write(lambda db: db.execute(sql, args).rowcount)

    # --- компании --------------------------------------------------------------
    def upsert_companies(self, rows: list[dict], *, registry_snapshot: bool = False) -> int:
        updates = {f: f"excluded.{f}" for f in COMPANY_FIELDS if f != "inn"}
        if registry_snapshot:
            # Статус ЮЛ принадлежит ЕГРЮЛ. Снимок МСП пополняет карточку без потери этого поля.
            updates = {f: f"COALESCE(excluded.{f},companies.{f})" for f in updates}
            updates["status"] = "CASE WHEN companies.status IS NULL OR companies.status='active' THEN excluded.status ELSE companies.status END"
            updates["origin"] = "CASE WHEN companies.origin IN ('fns_online','registry+egrul') THEN 'registry+egrul' ELSE excluded.origin END"
        updates["was_msp"] = "MAX(COALESCE(companies.was_msp,0),COALESCE(companies.is_msp,0),excluded.is_msp)"
        sql = (f"INSERT INTO companies ({','.join(COMPANY_FIELDS)}) VALUES ({','.join('?'*len(COMPANY_FIELDS))}) "
               + "ON CONFLICT(inn) DO UPDATE SET " + ",".join(f"{key}={value}" for key,value in updates.items()))
        defaults = {"is_msp": 1, "origin": "registry", "status": "active"}
        data = [tuple(r.get(f) if r.get(f) is not None else defaults.get(f) for f in COMPANY_FIELDS) for r in rows]
        self._write(lambda db: db.executemany(sql, data))
        return len(rows)

    def requeue_registry_matches(self):
        return self._x("UPDATE company_events SET status='pending', mapping_status='pending',retry_at=NULL "
                       "WHERE status='not_found' AND reason_code IN ('company_ambiguous','company_unknown','not_msp') "
                       "AND (EXISTS (SELECT 1 FROM companies c WHERE c.norm_name=normalize_name(company_events.company_name) "
                       "OR c.norm_legal_name=normalize_name(company_events.company_name)) OR EXISTS (SELECT 1 FROM raw_news r "
                       "JOIN companies c ON c.inn=json_extract(r.meta,'$.inn') WHERE r.id=company_events.raw_id AND c.is_msp=1))")

    def company(self, inn: str) -> dict | None:
        rows = self._q("SELECT * FROM companies WHERE inn=?", (inn,))
        return dict(rows[0]) if rows else None

    def companies_by_norm(self, norm_name: str) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM companies WHERE norm_name=? OR norm_legal_name=?", (norm_name,norm_name))]

    def all_company_names(self, registry_only: bool = False) -> list[tuple[str, str]]:
        where = " WHERE COALESCE(origin,'registry') LIKE 'registry%'" if registry_only else ""
        return [(r["norm_name"], r["inn"]) for r in self._q(f"SELECT norm_name, inn FROM companies{where}")]

    def companies_by_okved(self, prefixes: list[str], registry_only: bool = True,
                           limit: int | None = None, regions=None) -> tuple[list[dict], int]:
        """(компании, всего найдено) загруженного реестра МСП с ОКВЭД из списка.

        Компании, найденные онлайн по отдельным новостям, — случайная выборка, раскладывать на
        них отраслевые события нельзя. На полном реестре по одному ОКВЭД бывают сотни тысяч
        компаний, поэтому выдача ограничивается ``limit`` (сначала средние, затем малые, микро)."""
        extra = " AND is_msp=1 AND COALESCE(origin,'registry') LIKE 'registry%'" if registry_only else ""
        where = " OR ".join("(okved >= ? AND okved < ?)" for _ in prefixes)
        args: list = [x for p in prefixes for x in (p, p + "~")]
        if regions:
            extra += " AND (" + " OR ".join("region_in_scope(region, ?)" for _ in regions) + ")"
            args.extend(regions)
        total = self._q(f"SELECT COUNT(*) c FROM companies WHERE ({where}){extra}", tuple(args))[0]["c"]
        order = (" ORDER BY CASE msp_category WHEN 'среднее' THEN 0 WHEN 'малое' THEN 1 ELSE 2 END,"
                 " COALESCE(employees,0) DESC")
        lim = f" LIMIT {int(limit)}" if limit else ""
        rows = self._q(f"SELECT * FROM companies WHERE ({where}){extra}{order}{lim}", tuple(args))
        return [dict(r) for r in rows], total

    def companies_by_founder(self, founder_inn: str) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM companies WHERE founder_inn=?", (founder_inn,))]

    def count_companies(self, msp_only: bool = False) -> int:
        where = " WHERE is_msp=1" if msp_only else ""
        return self._q(f"SELECT COUNT(*) c FROM companies{where}")[0]["c"]

    def msp_companies(self, limit: int = 10_000) -> list[dict]:
        """Watchlist для коннекторов hh и ФНС: компании МСП, по которым движок уже видел события
        (не весь реестр — в нём миллионы записей), сначала недавние."""
        rows = self._q(
            "SELECT c.* FROM companies c JOIN (SELECT inn, MAX(updated_at) u FROM company_events WHERE inn IS NOT NULL"
            " GROUP BY inn) e ON e.inn=c.inn WHERE c.is_msp=1 AND COALESCE(c.status,'active') NOT LIKE 'liquidated%'"
            " ORDER BY e.u DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def registry_size(self) -> int:
        return self._q("SELECT COUNT(*) c FROM companies WHERE COALESCE(origin,'registry') LIKE 'registry%'")[0]["c"]

    # --- массовая загрузка реестра ---------------------------------------------------
    def reset_runtime(self) -> None:
        """Очистить накопленные документы, события, поток и кэши, сохранив загруженный реестр МСП."""
        def go(db):
            db.execute("DELETE FROM recommendation_notes")
            db.execute("DELETE FROM interpretation_queue")
            for table in ("verification_tasks", "hypothesis_history", "hypothesis_evidence", "hypotheses",
                          "event_evidence", "trend_snapshots", "intelligence_queue"):
                db.execute(f"DELETE FROM {table}")
            for t in ("raw_news", "company_events", "triggers", "source_state", "lookup_cache"):
                db.execute(f"DELETE FROM {t}")
            db.execute("DELETE FROM companies WHERE COALESCE(origin,'registry') NOT LIKE 'registry%'")
            db.execute("UPDATE companies SET origin='registry' WHERE origin!='registry'")
        self._write(go)

    # --- кэш онлайн-запросов (ЕГРЮЛ, реестр МСП) ----------------------------------
    def cache_get(self, key: str, ttl: float) -> object | None:
        import time

        rows = self._q("SELECT value, fetched_at FROM lookup_cache WHERE key=?", (key,))
        if rows and time.time() - rows[0]["fetched_at"] < ttl:
            return json.loads(rows[0]["value"])
        return None

    def cache_put(self, key: str, value: object) -> None:
        import time

        self._x("INSERT OR REPLACE INTO lookup_cache VALUES (?,?,?)",
                (key, json.dumps(value, ensure_ascii=False), time.time()))

    # --- общие операции над таблицами стадий -----------------------------------------
    def rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._q(sql, args)]

    def update(self, table: str, row_id: str, **fields) -> None:
        if table in ("company_events",):
            fields.setdefault("updated_at", _now())
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE {table} SET {cols} WHERE id=?", (*[_enc(v) for v in fields.values()], row_id))

    def insert(self, table: str, row: dict, ignore: bool = True) -> bool:
        cols = ", ".join(row)
        verb = "INSERT OR IGNORE" if ignore else "INSERT OR REPLACE"
        return self._x(f"{verb} INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})",
                       tuple(_enc(v) for v in row.values())) == 1

    def status_counts(self, table: str, by: str = "status") -> dict[str, int]:
        return {str(r["k"]): r["c"] for r in self._q(f"SELECT {by} k, COUNT(*) c FROM {table} GROUP BY {by}")}

    def doc_counts(self) -> dict[str, int]:
        return self.status_counts("raw_news", "source")

    def reprocess(self) -> int:
        """Пересчитать все стадии по уже собранным документам: raw_news → new, события и триггеры удалить.
        Реестр, кэш ЕГРЮЛ/LLM и состояние коннекторов сохраняются."""
        def go(db):
            db.execute("DELETE FROM recommendation_notes")
            db.execute("DELETE FROM interpretation_queue")
            db.execute("DELETE FROM triggers")
            db.execute("DELETE FROM company_events")
            db.execute("DELETE FROM intelligence_queue")
            db.execute("DELETE FROM hypothesis_evidence")
            db.execute("UPDATE hypotheses SET state='needs_evidence',opportunity='needs_clarification',"
                       "checks='{}',next_action='Ожидает повторной обработки'")
            return db.execute("UPDATE raw_news SET status='new', n_events=NULL, note=NULL, outcome_code=NULL,"
                              " parser_used=NULL, llm_error=NULL, processed_at=NULL,"
                              " meta=json_set(CASE WHEN json_valid(meta) THEN meta ELSE '{}' END,'$.backfill',1)").rowcount
        return self._write(go)

    def migrate_legacy(self) -> int:
        """Перенести исходные документы один раз и сохранить оригинальные таблицы."""
        have = {r["name"] for r in self._q("SELECT name FROM sqlite_master WHERE type='table'")}
        if "documents" not in have:
            return 0

        def go(db):
            if not db.execute("INSERT OR IGNORE INTO schema_migrations VALUES ('legacy_documents')").rowcount:
                return 0
            n = db.execute("INSERT OR IGNORE INTO raw_news (id, source, source_type, url, title, text, published_at,"
                           " meta, status, fetched_at) SELECT id, source, source_type, url, title, text, published_at,"
                           " meta, 'new', ingested_at FROM documents").rowcount
            # Старая история остаётся доступной. INSERT OR IGNORE делает перенос повторяемым.
            return n
        n = self._write(go)
        log.info("миграция: %d документов прежней схемы перенесены в raw_news(new), история сохранена", n)
        return n

    # --- «сырые новости» --------------------------------------------------------------
    def add_raw(self, doc, collection_id: str | None = None) -> bool:
        """False, если документ уже собран раньше (дубль на уровне источника)."""
        return self.insert("raw_news", {
            "id": doc.id, "source": doc.source, "source_type": doc.source_type, "url": doc.url,
            "title": doc.title, "text": doc.text, "published_at": doc.published_at, "meta": doc.meta,
            "collection_id": collection_id,
        })

    # --- состояние коннекторов -------------------------------------------------
    def get_state(self, source: str) -> dict:
        rows = self._q("SELECT state FROM source_state WHERE source=?", (source,))
        return json.loads(rows[0]["state"]) if rows else {}

    def set_state(self, source: str, state: dict) -> None:
        self._x("INSERT OR REPLACE INTO source_state VALUES (?,?)", (source, json.dumps(state, ensure_ascii=False)))

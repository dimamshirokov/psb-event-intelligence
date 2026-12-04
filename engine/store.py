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
import threading
import time
from pathlib import Path

from .textutil import region_matches

log = logging.getLogger("engine.store")
BUSY_TIMEOUT_MS = 10_000
_RETRIES = 6

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    inn TEXT PRIMARY KEY, name TEXT, norm_name TEXT, okved TEXT, okved_extra TEXT,
    region TEXT, msp_category TEXT, reg_date TEXT, employees INTEGER,
    status TEXT DEFAULT 'active', founder_inn TEXT,
    ogrn TEXT, is_msp INTEGER DEFAULT 1, origin TEXT DEFAULT 'registry', checked_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_companies_norm ON companies(norm_name);
CREATE INDEX IF NOT EXISTS ix_companies_okved ON companies(okved);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY, source TEXT, source_type TEXT, url TEXT, published_at TEXT,
    title TEXT, text TEXT, meta TEXT, ingested_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, type TEXT, inn TEXT, status TEXT, confidence REAL,
    date TEXT, ref TEXT, title TEXT, data TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_events_key ON events(inn, type);
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY, kind TEXT, inn TEXT, event_id TEXT, emitted_at TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS source_state (source TEXT PRIMARY KEY, state TEXT);
CREATE TABLE IF NOT EXISTS lookup_cache (key TEXT PRIMARY KEY, value TEXT, fetched_at REAL);
"""
# колонки, добавленные после первой версии схемы: старые БД догоняются ALTER TABLE
_MIGRATIONS = {
    "ogrn": "TEXT", "is_msp": "INTEGER DEFAULT 1", "origin": "TEXT DEFAULT 'registry'", "checked_at": "TEXT",
}

COMPANY_FIELDS = (
    "inn", "name", "norm_name", "okved", "okved_extra", "region",
    "msp_category", "reg_date", "employees", "status", "founder_inn",
    "ogrn", "is_msp", "origin", "checked_at",
)


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False)
    conn.create_function("region_matches", 2, lambda r, t: region_matches(r or "", t), deterministic=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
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
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(companies)")}
            for col, typ in _MIGRATIONS.items():
                if col not in have:
                    self.db.execute(f"ALTER TABLE companies ADD COLUMN {col} {typ}")
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(documents)")}
            if "processing" not in cols:
                self.db.execute("ALTER TABLE documents ADD COLUMN processing TEXT NOT NULL DEFAULT 'done'")
            if "last_error" not in cols:
                self.db.execute("ALTER TABLE documents ADD COLUMN last_error TEXT")
            self.db.commit()

    def _reader(self) -> sqlite3.Connection:
        if getattr(self._local, "transaction", False):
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

    @contextmanager
    def transaction(self):
        """Изменения одного документа видны читателям вместе с отметкой об успехе."""
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            self._local.transaction = True
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
            finally:
                self._local.transaction = False

    def _write(self, fn):
        """Запись под замком через соединение-писатель, с откатом при ошибке и повтором при блокировке."""
        if getattr(self._local, "transaction", False):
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
    def upsert_companies(self, rows: list[dict]) -> int:
        sql = (
            f"INSERT OR REPLACE INTO companies ({','.join(COMPANY_FIELDS)}) "
            f"VALUES ({','.join('?' * len(COMPANY_FIELDS))})"
        )
        defaults = {"is_msp": 1, "origin": "registry", "status": "active"}
        data = [tuple(r.get(f) if r.get(f) is not None else defaults.get(f) for f in COMPANY_FIELDS) for r in rows]
        self._write(lambda db: db.executemany(sql, data))
        return len(rows)

    def company(self, inn: str) -> dict | None:
        rows = self._q("SELECT * FROM companies WHERE inn=?", (inn,))
        return dict(rows[0]) if rows else None

    def companies_by_norm(self, norm_name: str) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM companies WHERE norm_name=?", (norm_name,))]

    def all_company_names(self, registry_only: bool = False) -> list[tuple[str, str]]:
        where = " WHERE COALESCE(origin,'registry') LIKE 'registry%'" if registry_only else ""
        return [(r["norm_name"], r["inn"]) for r in self._q(f"SELECT norm_name, inn FROM companies{where}")]

    def companies_by_okved(self, prefixes: list[str], registry_only: bool = True,
                           limit: int | None = None, regions: list[str] | None = None) -> tuple[list[dict], int]:
        """(компании, всего найдено) загруженного реестра МСП с ОКВЭД из списка.

        Компании, найденные онлайн по отдельным новостям, — случайная выборка, раскладывать на
        них отраслевые события нельзя. На полном реестре по одному ОКВЭД бывают сотни тысяч
        компаний, поэтому выдача ограничивается ``limit`` (сначала средние, затем малые, микро)."""
        extra = " AND is_msp=1 AND COALESCE(origin,'registry') LIKE 'registry%'" if registry_only else ""
        where = " OR ".join("(okved >= ? AND okved < ?)" for _ in prefixes)
        args: list = [x for p in prefixes for x in (p, p + "~")]
        if regions:
            extra += " AND (" + " OR ".join("region_matches(region, ?)" for _ in regions) + ")"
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
            "SELECT c.* FROM companies c JOIN (SELECT inn, MAX(updated_at) u FROM events WHERE inn IS NOT NULL"
            " GROUP BY inn) e ON e.inn=c.inn WHERE c.is_msp=1 AND COALESCE(c.status,'active') NOT LIKE 'liquidated%'"
            " ORDER BY e.u DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def registry_size(self) -> int:
        return self._q("SELECT COUNT(*) c FROM companies WHERE COALESCE(origin,'registry') LIKE 'registry%'")[0]["c"]

    # --- массовая загрузка реестра ---------------------------------------------------
    def bulk_begin(self) -> None:
        def go(db):
            db.execute("PRAGMA synchronous=OFF")
            db.execute("DROP INDEX IF EXISTS ix_companies_norm")
            db.execute("DROP INDEX IF EXISTS ix_companies_okved")
        self._write(go)

    def bulk_end(self) -> None:
        def go(db):
            db.executescript(SCHEMA)  # пересоздаёт индексы
            db.execute("PRAGMA synchronous=NORMAL")
        self._write(go)

    def reset_runtime(self) -> None:
        """Очистить накопленные документы, события, поток и кэши, сохранив загруженный реестр МСП."""
        def go(db):
            for t in ("documents", "events", "records", "source_state", "lookup_cache"):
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

    # --- документы -------------------------------------------------------------
    def add_document(self, doc, processing="done") -> bool:
        """False, если такой документ уже обрабатывался (дубль на уровне источника)."""
        return self._x(
            "INSERT OR IGNORE INTO documents (id, source, source_type, url, published_at, title, text, meta, processing)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (doc.id, doc.source, doc.source_type, doc.url, doc.published_at, doc.title, doc.text,
             json.dumps(doc.meta, ensure_ascii=False), processing),
        ) == 1

    def pending_documents(self):
        from .models import Document
        rows = self._q("SELECT * FROM documents WHERE processing IN ('queued','failed') ORDER BY rowid")
        return [Document(source=r["source"], source_type=r["source_type"], title=r["title"], text=r["text"],
                         published_at=r["published_at"], url=r["url"], meta=json.loads(r["meta"])) for r in rows]

    def document_status(self, doc_id):
        rows = self._q("SELECT processing FROM documents WHERE id=?", (doc_id,))
        return rows[0]["processing"] if rows else None

    def mark_document(self, doc_id, state, error=None):
        self._x("UPDATE documents SET processing=?, last_error=? WHERE id=?", (state, error, doc_id))

    def processing_counts(self):
        return {r[0]: r[1] for r in self._q("SELECT processing, count(*) FROM documents GROUP BY processing")}

    # --- события ---------------------------------------------------------------
    def save_event(self, ev) -> None:
        from dataclasses import asdict

        self._x(
            "INSERT OR REPLACE INTO events (id, type, inn, status, confidence, date, ref, title, data, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
            (ev.id, ev.type, ev.inn, ev.status, ev.confidence, ev.date, ev.ref, ev.title,
             json.dumps(asdict(ev), ensure_ascii=False)),
        )

    def events_for(self, inn: str, types: list[str] | None = None) -> list[dict]:
        rows = self._q("SELECT data FROM events WHERE inn=? ORDER BY date", (inn,))
        evs = [json.loads(r["data"]) for r in rows]
        return [e for e in evs if types is None or e["type"] in types]

    def list_events(self, limit: int = 200) -> list[dict]:
        rows = self._q("SELECT data FROM events ORDER BY updated_at DESC, date DESC LIMIT ?", (limit,))
        return [json.loads(r["data"]) for r in rows]

    def doc_counts(self) -> dict[str, int]:
        return {r["source"]: r["c"] for r in self._q("SELECT source, COUNT(*) c FROM documents GROUP BY source")}

    def event_status_counts(self) -> dict[str, int]:
        return {r["status"]: r["c"] for r in self._q("SELECT status, COUNT(*) c FROM events GROUP BY status")}

    # --- выходной поток --------------------------------------------------------
    def add_record(self, rec: dict) -> None:
        self._x(
            "INSERT OR REPLACE INTO records (id, kind, inn, event_id, emitted_at, data) VALUES (?,?,?,?,?,?)",
            (rec["record_id"], rec["record_type"], rec["inn"], rec["event"]["id"], rec["emitted_at"],
             json.dumps(rec, ensure_ascii=False)),
        )

    def has_record_for(self, event_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM records WHERE event_id=? AND kind='signal'", (event_id,)))

    def list_records(self, limit: int = 200) -> list[dict]:
        rows = self._q("SELECT data FROM records ORDER BY emitted_at DESC, rowid DESC LIMIT ?", (limit,))
        return [json.loads(r["data"]) for r in rows]

    # --- состояние коннекторов -------------------------------------------------
    def get_state(self, source: str) -> dict:
        rows = self._q("SELECT state FROM source_state WHERE source=?", (source,))
        return json.loads(rows[0]["state"]) if rows else {}

    def set_state(self, source: str, state: dict) -> None:
        self._x("INSERT OR REPLACE INTO source_state VALUES (?,?)", (source, json.dumps(state, ensure_ascii=False)))

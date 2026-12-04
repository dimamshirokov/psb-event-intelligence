"""Командная строка движка событий.

    python -m engine live [--reset] [--interval 600] [--once]   # реальные источники + дашборд (по умолчанию)
    python -m engine run [--sources interfax,tass]              # один проход по источникам, без сервера
    python -m engine watch [--interval 600]                     # опрос по расписанию без дашборда
    python -m engine stats                                      # счётчики по стадиям и последние сигналы
    python -m engine ingest --title "..." [--text "..."] [--source manual]
    python -m engine init --registry data-XXXX.zip              # (необязательно) загрузить реестр МСП ФНС офлайн
    python -m engine serve                                      # только API + дашборд над текущей БД
    python -m engine replay                                     # синтетический поток из tests/fixtures (для отладки)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import registry
from .models import Document
from .llm import Models
from .notify import Broker, default_notifiers
from .pipeline import Engine, load_settings
from .server import serve
from .sources import DemoSource, build_sources
from .sources.fns import FnsClient
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "live.db"
REPLAY_DB = ROOT / "data" / "replay.db"
FIXTURES = ROOT / "tests" / "fixtures"
log = logging.getLogger("engine")


def make_engine(db: Path, broker: Broker | None = None, console: bool = True, online: bool = True,
                use_models: bool = True) -> Engine:
    settings = load_settings()
    settings["notify"]["jsonl_path"] = str(ROOT / settings["notify"]["jsonl_path"])
    on_event = (lambda ev: broker.publish("event", ev)) if broker else None
    store = Store(db)
    return Engine(store, default_notifiers(settings, broker, console), on_event,
                  online=FnsClient(store) if online else None, models=Models.from_env() if use_models else None)


def reset_runtime(db: Path) -> None:
    """--reset для live/run: очистить накопленные события и кэши, но не загруженный реестр МСП."""
    if db.exists():
        Store(db).reset_runtime()
    jsonl = ROOT / load_settings()["notify"]["jsonl_path"]
    if jsonl.exists():
        jsonl.unlink()


def wipe(db: Path) -> None:
    for p in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm"), ROOT / load_settings()["notify"]["jsonl_path"]):
        if p.exists():
            p.unlink()


def poll(engine: Engine, sources) -> int:
    total = len(engine.retry_pending())
    for src in sources:
        t0 = time.time()
        before = dict(engine.stats)
        try:
            docs = src.fetch(engine.store)
        except Exception as exc:  # недоступный источник не останавливает остальные
            log.warning("источник %s недоступен: %s", src.name, exc)
            engine.stats[f"source_errors_{src.name}"] += 1
            continue
        recs = engine.ingest(docs)
        total += len(recs)
        ev = engine.stats["events"] - before.get("events", 0)
        log.info("%s: документов %d, событий %d, записей %d (%.0f с)", src.name, len(docs), ev, len(recs), time.time() - t0)
    return total


def watch_loop(engine: Engine, sources, interval: float, stop: threading.Event) -> None:
    """Опрос по расписанию. Никогда не завершается из-за ошибки: она пишется в лог, опрос продолжается."""
    while not stop.is_set():
        try:
            poll(engine, sources)
        except Exception:
            engine.stats["poll_errors"] += 1
            log.exception("сбой опроса источников, повтор через %.0f с", interval)
        stop.wait(interval)


class InstanceLock:
    """Один процесс движка на одну БД: файл <db>.lock с PID под flock (macOS/Linux).

    Второй запуск над той же БД раньше приводил к «database is locked» и падению опросчика."""

    def __init__(self, db: Path) -> None:
        self.path = Path(str(db) + ".lock")
        self.fh = None

    def acquire(self) -> None:
        try:
            import fcntl
        except ImportError:  # Windows: без блокировки, только предупреждение
            if self.path.exists():
                log.warning("возможно, движок уже запущен над этой БД (файл %s)", self.path)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.seek(0)
            pid = self.fh.read().strip() or "?"
            print(f"Движок уже запущен над этой базой ({self.path.with_suffix('')}), PID {pid}.\n"
                  f"Остановите его (kill {pid} или Ctrl+C в его окне) либо запустите с другой базой: --db <файл>.",
                  file=sys.stderr)
            sys.exit(1)
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(str(os.getpid()))
        self.fh.flush()


def print_stats(store: Store, limit: int = 10) -> None:
    docs = store.doc_counts()
    st = store.event_status_counts()
    print("Обработка документов:", store.processing_counts())
    recs = store.list_records(10_000)
    print("Документы по источникам:", docs, "всего", sum(docs.values()))
    print("События по статусам:", st, "всего", sum(st.values()))
    print(f"Компании в БД: {store.count_companies()} (из них МСП: {store.count_companies(msp_only=True)})")
    print(f"Записи в потоке: {len(recs)} (signal: {sum(r['record_type'] == 'signal' for r in recs)}, "
          f"retraction: {sum(r['record_type'] == 'retraction' for r in recs)})")
    for r in recs[:limit]:
        c = r["company"]
        print(f"  {r['inn']} {c['name']} [{c.get('msp_category')}, ОКВЭД {c.get('okved')}, {c.get('region')}] "
              f"{r['event']['type']} conf={r['event']['confidence']} → "
              f"{'; '.join(t['name'] for t in r['triggers'])} | {r['event']['sources'][0]['url']}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m engine", description="ПСБ: интеллектуальный движок событий МСП")
    ap.add_argument("--db", type=Path, default=None, help=f"по умолчанию {DEFAULT_DB.relative_to(ROOT)}")
    ap.add_argument("--offline", action="store_true", help="не обращаться к ЕГРЮЛ/реестру МСП онлайн")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("live", help="реальные источники + дашборд (по умолчанию)")
    p.add_argument("--reset", action="store_true",
                   help="очистить накопленные события, поток и кэши (загруженный реестр МСП сохраняется)")
    p.add_argument("--once", action="store_true", help="один проход по источникам без сервера, затем статистика")
    for q in (p, sub.add_parser("serve"), sub.add_parser("replay", help="синтетический поток из tests/fixtures")):
        q.add_argument("--host", default="127.0.0.1")
        q.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
        q.add_argument("--interval", type=float, default=None, help="секунд между опросами")
        q.add_argument("--no-browser", action="store_true")
    p.add_argument("--sources", default=None, help="через запятую; по умолчанию — enabled из config/sources.json")

    p = sub.add_parser("init")
    p.add_argument("--registry", type=Path, required=True, help="CSV или XML/ZIP открытых данных ФНС")
    p.add_argument("--reset", action="store_true")

    p = sub.add_parser("run")
    p.add_argument("--sources", default=None)

    p = sub.add_parser("watch")
    p.add_argument("--sources", default=None)
    p.add_argument("--interval", type=float, default=None)

    sub.add_parser("stats")

    p = sub.add_parser("ingest")
    p.add_argument("--title", required=True)
    p.add_argument("--text", default="")
    p.add_argument("--source", default="manual")
    p.add_argument("--url", default="")

    args = ap.parse_args(argv)
    if args.cmd is None:
        args = ap.parse_args(["live", *(argv if argv is not None else sys.argv[1:])])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    db = args.db or (REPLAY_DB if args.cmd == "replay" else DEFAULT_DB)
    names = args.sources.split(",") if getattr(args, "sources", None) else None
    cfg_interval = float(json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))["poll_interval_sec"])
    online = not args.offline
    if args.cmd in ("live", "serve", "replay", "watch", "run", "init", "ingest"):
        _lock = InstanceLock(db)  # noqa: F841 — держим до выхода процесса
        _lock.acquire()

    if args.cmd == "init":
        if args.reset:
            wipe(db)
        t0 = time.time()
        n = registry.load(Store(db), args.registry,
                          progress=lambda k: print(f"  {k:,} записей, {time.time() - t0:.0f} с", flush=True)
                          if k % 500_000 < 20_000 else None)
        print(f"Реестр МСП загружен: {n:,} записей за {time.time() - t0:.0f} с → {db}")
        return

    if args.cmd == "stats":
        print_stats(Store(db), limit=20)
        return

    if args.cmd == "run" or (args.cmd == "live" and args.once):
        if getattr(args, "reset", False):
            reset_runtime(db)
        engine = make_engine(db, online=online)
        poll(engine, build_sources(names))
        print(f"Готово. Счётчики прохода: {dict(engine.stats)}; запросов к ФНС: "
              f"{engine.resolver.online.calls if engine.resolver.online else 0}")
        print_stats(engine.store)
        return

    if args.cmd == "ingest":
        engine = make_engine(db, online=online)
        recs = engine.ingest([Document(source=args.source, source_type="news", title=args.title,
                                       text=args.text, url=args.url)])
        print(f"Записей в поток: {len(recs)}. События: {dict(engine.stats)}")
        for e in engine.store.list_events(5):
            print(f"  {e['status']}: {e['type']} ИНН {e['inn']} — {'; '.join(e['reasons'])}")
        return

    if args.cmd == "watch":
        engine = make_engine(db, online=online)
        interval = args.interval or cfg_interval
        print(f"Автономный режим, опрос каждые {interval:.0f} с. Ctrl+C — выход.")
        try:
            watch_loop(engine, build_sources(names), interval, threading.Event())
        except KeyboardInterrupt:
            pass
        return

    # live / serve / replay: дашборд + фоновый опрос
    broker = Broker()
    if args.cmd == "replay":
        wipe(db)
        n = registry.load(Store(db), FIXTURES / "msp_demo.csv")
        print(f"Синтетический реестр: {n} компаний (вымышленные, только для отладки) → {db}")
        engine = make_engine(db, broker, online=False, use_models=False)
        sources = [DemoSource("demo", FIXTURES / "demo_feed.jsonl", batch=2)]
        interval = args.interval or 4.0
    else:
        if args.cmd == "live" and args.reset:
            reset_runtime(db)
        engine = make_engine(db, broker, online=online)
        sources = build_sources(names) if args.cmd == "live" else []
        interval = args.interval or cfg_interval
    httpd = serve(engine, broker, args.host, args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"Дашборд: {url}  БД: {db}")
    stop = threading.Event()
    if sources:
        print(f"Источники: {', '.join(s.name for s in sources)}; опрос каждые {interval:.0f} с")
        threading.Thread(target=lambda: (time.sleep(2), watch_loop(engine, sources, interval, stop)),
                         daemon=True).start()
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        stop.set()
        httpd.server_close()


if __name__ == "__main__":
    sys.exit(main())

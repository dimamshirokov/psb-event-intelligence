"""Командная строка движка событий (Scheduler со стадиями сборщик → парсер → маппер →
валидатор → правила → ранжировщик).

    python -m engine live [--reset] [--interval 600] [--once]   # Scheduler + дашборд (по умолчанию)
    python -m engine run [--sources interfax,tass]              # один полный цикл всех стадий, без сервера
    python -m engine stage parser [--limit 100]                 # одна стадия над своей очередью
    python -m engine watch [--interval 600]                     # Scheduler без дашборда
    python -m engine stats                                      # таблицы и статусы, лучшие триггеры
    python -m engine ingest --title "..." [--text "..."] [--source manual]
    python -m engine init --registry data-XXXX.zip              # (необязательно) загрузить реестр МСП ФНС офлайн
    python -m engine serve                                      # только API + дашборд над текущей БД
    python -m engine replay                                     # синтетический поток из tests/fixtures (для отладки)
"""
from __future__ import annotations

import argparse
import json
import yaml
import logging
import os
import signal
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import api, registry
from . import llm as llm_mod
from .models import Document
from .notify import Broker, default_notifiers
from .scheduler import ORDER, STAGES, Scheduler, default_jobs
from .server import serve
from .sources import DemoSource, build_sources
from .sources.fns import FnsClient
from .sources.company_news import CompanyNewsSource
from .stages import Context, load_settings
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "live.db"
REPLAY_DB = ROOT / "data" / "replay.db"
FIXTURES = ROOT / "tests" / "fixtures"
log = logging.getLogger("engine")


def make_context(db: Path, sources=None, broker: Broker | None = None, console: bool = True,
                 online: bool = True, llm: bool | str = True) -> Context:
    settings = load_settings()
    settings["notify"]["jsonl_path"] = os.environ.get("PSB_JSONL_PATH") or str(ROOT / settings["notify"]["jsonl_path"])
    store = Store(db)
    store.migrate_legacy()
    ctx = Context(store=store, sources=sources or [], online=FnsClient(store) if online else None,
                  llm=_llm(llm), settings=settings,
                  notifiers=default_notifiers(settings, broker, console))
    rank_provider = os.getenv("RANK_LLM_PROVIDER")
    if llm and llm != "none" and rank_provider:
        if rank_provider == "auto":
            ctx.rank_llm = ctx.llm if getattr(ctx.llm,"provider",None) == "gigachat" else llm_mod.GigaChatClient.from_env() or ctx.llm
        else:
            ctx.rank_llm = ctx.llm if rank_provider == getattr(ctx.llm, "provider", None) else _llm(rank_provider)
        ctx.settings["llm"]["rank_explanations"] = ctx.rank_llm is not None
    if llm is not False and llm != "none":
        try:
            ctx.identify_llm = llm_mod.router_from_env("identification")
        except ValueError:
            ctx.identify_llm = None
    for client in {id(c): c for c in (ctx.llm, ctx.rank_llm, ctx.identify_llm)
                   if isinstance(c, llm_mod.LLMRouter)}.values():
        client.sink = lambda rec: store.insert("llm_calls", rec)  # телеметрия каждой попытки вызова
    if broker:
        def on_event(event_id: str) -> None:
            rows = store.rows("SELECT * FROM company_events WHERE id=?", (event_id,))
            if rows:
                broker.publish("event", api.event_view(store, ctx.catalog, rows[0]))
        ctx.on_event = on_event
    if ctx.llm:
        log.info("парсер новостей: %s; структурные источники — без LLM; при сбое — следующий провайдер, затем правила",
                 ctx.llm)
    else:
        log.info("парсер новостей: правила config/events.yaml (LLM не выбрана: --llm, LLM_BASE_URL или GIGACHAT_AUTH_KEY)")
    return ctx


def _llm(choice: bool | str):
    """True → по окружению (LLM_PROVIDER, по умолчанию auto); False → без LLM; строка — провайдер."""
    if choice is False:
        return None
    try:
        return llm_mod.from_env(os.getenv("LLM_PROVIDER",load_settings()["llm"]["provider"]) if choice is True else choice)
    except ValueError as exc:
        print(f"Ошибка настройки LLM: {exc}", file=sys.stderr)
        sys.exit(2)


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
    f = api.funnel(store)
    docs = store.doc_counts()
    print("raw_news (сырые новости) по статусам:", f["raw_news"], "| по источникам:", docs)
    print("company_events по статусам:", f["company_events"], "| валидные/невалидные:", f["validated"],
          "| парсер:", f["parsers"])
    print("triggers по статусам:", f["triggers"], "| виды:", f["trigger_kinds"])
    print(f"Компании в БД: {store.count_companies():,} (из них МСП: {store.count_companies(msp_only=True):,})")
    print(f"Лучшие триггеры (ранжировщик):")
    for t in api.list_triggers(store, limit):
        if t["status"] != "active":
            continue
        print(f"  #{t['rank']} score={t['score']} ИНН {t['inn']} {t['company'] or ''} | {t['event_type']} → "
              f"{t['trigger']} | {t['event_date']} | {t['url']}")


def browser_urls(host: str, port: int) -> list[str]:
    """Менеджерская часть (главный дашборд) и АРМ администратора. Для 0.0.0.0/:: браузер идёт на loopback,
    тогда работает и локальный автовход администратора."""
    if host in ("", "0.0.0.0", "::"):
        host = "127.0.0.1"
    base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    return [base + "/", base + "/admin/overview"]


def should_open_browser(no_browser: bool = False) -> bool:
    """Не открывать браузер по флагу --no-browser, PSB_NO_BROWSER=1, в Docker и на Linux без дисплея."""
    if no_browser or os.getenv("PSB_NO_BROWSER", "").strip().lower() in ("1", "true", "yes"):
        return False
    if Path("/.dockerenv").exists():
        return False
    if sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return False
    return True


def open_workspaces(host: str, port: int) -> None:
    for i, url in enumerate(browser_urls(host, port)):
        try:
            webbrowser.open(url, new=1 if i == 0 else 2)
        except Exception:  # браузер — удобство, а не условие работы движка
            logging.getLogger("engine").debug("браузер не открыт: %s", url)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m engine", description="ПСБ: интеллектуальный движок событий МСП")
    ap.add_argument("--db", type=Path, default=None, help=f"по умолчанию {DEFAULT_DB.relative_to(ROOT)}")
    ap.add_argument("--offline", action="store_true", help="не обращаться к ЕГРЮЛ/реестру МСП онлайн")
    ap.add_argument("--no-llm", action="store_true", help="парсер только на правилах, даже если LLM настроена")
    ap.add_argument("--llm", choices=("auto", "qwen", "deepseek", "gigachat", "local", "none"), default=None,
                    help="парсер новостей: gigachat (GIGACHAT_AUTH_KEY), local (LLM_BASE_URL, LLM_MODEL), "
                         "none — правила; по умолчанию LLM_PROVIDER или auto")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("live", help="реальные источники + дашборд (по умолчанию)")
    p.add_argument("--reset", action="store_true",
                   help="очистить накопленные события, поток и кэши (загруженный реестр МСП сохраняется)")
    p.add_argument("--once", action="store_true", help="один проход по источникам без сервера, затем статистика")
    p.add_argument("--reprocess", action="store_true",
                   help="пересчитать события по уже собранным документам (коды причин для диагностики)")
    for q in (p, sub.add_parser("serve"), sub.add_parser("replay", help="синтетический поток из tests/fixtures")):
        q.add_argument("--host", default="127.0.0.1")
        q.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
        q.add_argument("--interval", type=float, default=None, help="секунд между опросами")
        q.add_argument("--no-browser", action="store_true")
    p.add_argument("--sources", default=None, help="через запятую; по умолчанию — enabled из config/sources.yaml")

    p = sub.add_parser("init")
    p.add_argument("--complete-snapshot", action="store_true", help="сверить принадлежность к МСП по полному снимку ФНС")
    p.add_argument("--registry", type=Path, required=True, help="CSV или XML/ZIP открытых данных ФНС")
    p.add_argument("--reset", action="store_true")

    p = sub.add_parser("run")
    p.add_argument("--sources", default=None)

    p = sub.add_parser("stage", help="запустить одну стадию над её очередью")
    p.add_argument("name", choices=ORDER)
    p.add_argument("--limit", type=int, default=500)
    p.add_argument("--sources", default=None, help="для collector")

    p = sub.add_parser("watch")
    p.add_argument("--sources", default=None)
    p.add_argument("--interval", type=float, default=None)

    sub.add_parser("stats")
    p = sub.add_parser("company",help="Досье по ИНН и поиск публикаций в архиве")
    p.add_argument("inn")
    p.add_argument("--refresh",action="store_true",help="Получить свежие ленты перед поиском")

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
    cfg_interval = float(yaml.safe_load((ROOT / "config" / "sources.yaml").read_text(encoding="utf-8"))["poll_interval_sec"])
    online = not args.offline
    use_llm = False if args.no_llm else (args.llm or True)
    if args.cmd in ("live", "replay", "watch", "run", "init", "ingest", "stage") or (args.cmd == "company" and args.refresh):
        _lock = InstanceLock(db)  # noqa: F841 — держим до выхода процесса
        _lock.acquire()

    if args.cmd == "init":
        if args.reset:
            wipe(db)
        t0 = time.time()
        n = registry.load(Store(db), args.registry, complete_snapshot=args.complete_snapshot,
                          progress=lambda k: print(f"  {k:,} записей, {time.time() - t0:.0f} с", flush=True)
                          if k % 500_000 < 20_000 else None)
        print(f"Реестр МСП загружен: {n:,} записей за {time.time() - t0:.0f} с → {db}")
        return

    if args.cmd == "company":
        from .intelligence import dossier
        if not args.refresh:
            store = Store(db)
            try:
                print(json.dumps(dossier(store,args.inn),ensure_ascii=False,indent=2))
            finally:
                store.close()
            return
        ctx = make_context(db,online=online,llm=use_llm)
        if online and not ctx.store.company(args.inn):
            ctx.online.company(args.inn)
        ctx.sources = [CompanyNewsSource(inn=args.inn)]
        Scheduler(ctx).run_cycle()
        print(json.dumps(dossier(ctx.store,args.inn),ensure_ascii=False,indent=2))
        return
    if args.cmd == "stats":
        print_stats(Store(db), limit=20)
        return

    if args.cmd == "live" and getattr(args, "reprocess", False):
        print(f"Документов к повторной обработке: {Store(db).reprocess()}")
    if args.cmd == "run" or (args.cmd == "live" and args.once):
        if getattr(args, "reset", False):
            reset_runtime(db)
        ctx = make_context(db, build_sources(names), online=online, llm=use_llm)
        t0 = time.time()
        counts = Scheduler(ctx, default_jobs()).run_cycle()
        print(f"Цикл Scheduler за {time.time() - t0:.0f} с. Обработано по стадиям: {counts}")
        print(f"Счётчики: {ctx.stats}; запросов к ФНС: {ctx.online.calls if ctx.online else 0}; "
              f"к LLM: {ctx.llm.calls if ctx.llm else 0}")
        print_stats(ctx.store)
        return

    if args.cmd == "stage":
        ctx = make_context(db, build_sources(names) if args.name == "collector" else [], online=online, llm=use_llm)
        n = STAGES[args.name](ctx) if args.name == "collector" else STAGES[args.name](ctx, args.limit)
        print(f"Стадия {args.name}: обработано {n}. Счётчики: {ctx.stats}")
        return

    if args.cmd == "ingest":
        ctx = make_context(db, online=online, llm=use_llm)
        doc = Document(source=args.source, source_type="news", title=args.title, text=args.text, url=args.url)
        ctx.store.add_raw(doc)
        Scheduler(ctx).run_cycle(collect=False)
        for e in ctx.store.rows("SELECT * FROM company_events WHERE raw_id=?", (doc.id,)):
            v = api.event_view(ctx.store, ctx.catalog, e)
            print(f"  {v['status']}: {e['event_type']} «{e['company_name']}» ИНН {e['inn']} — {'; '.join(v['reasons'])}")
        print(f"Счётчики: {ctx.stats}")
        return

    if args.cmd == "watch":
        ctx = make_context(db, build_sources(names), online=online, llm=use_llm)
        interval = args.interval or cfg_interval
        print(f"Scheduler без дашборда: сбор каждые {interval:.0f} с, стадии каждые 5 с. Ctrl+C — выход.")
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        try:
            sched = Scheduler(ctx, default_jobs(interval))
            sched.source_scope = names
            sched.run_forever(stop)
        except KeyboardInterrupt:
            stop.set()
        finally:
            ctx.store.close()
        return

    # live / serve / replay: дашборд + Scheduler в фоне
    broker = Broker()
    if args.cmd == "replay":
        wipe(db)
        n = registry.load(Store(db), FIXTURES / "msp_demo.csv")
        print(f"Синтетический реестр: {n} компаний (вымышленные, только для отладки) → {db}")
        ctx = make_context(db, [DemoSource("demo", FIXTURES / "demo_feed.jsonl", batch=2)], broker,
                           online=False, llm=use_llm)
        interval = args.interval or 4.0
        ctx.sources[0].interval = interval
    else:
        if args.cmd == "live" and args.reset:
            reset_runtime(db)
        ctx = make_context(db, build_sources(names) if args.cmd == "live" else [], broker, online=online, llm=use_llm)
        interval = args.interval or cfg_interval
    sched = Scheduler(ctx, default_jobs(interval))
    sched.queue_only = args.cmd == "serve"
    sched.source_scope = names if args.cmd == "live" else None
    httpd = serve(sched, broker, args.host, args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"Менеджер: {url}  Администратор: {url}admin/overview  БД: {db}")
    stop = threading.Event()
    if ctx.sources or args.cmd == "live":
        if args.cmd == "live":
            from .workbench_admin import recover_jobs
            recover_jobs(ctx.store)
        print(f"Scheduler: источники {', '.join(s.name for s in ctx.sources)}; сбор каждые {interval:.0f} с, "
              f"стадии парсер → маппер → валидатор → правила → ранжировщик каждые 5 с")
        threading.Thread(target=lambda: (time.sleep(2), sched.run_forever(stop)), daemon=True).start()
    if should_open_browser(args.no_browser):
        threading.Timer(1.0, open_workspaces, (args.host, args.port)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        stop.set()
        httpd.server_close()


if __name__ == "__main__":
    sys.exit(main())

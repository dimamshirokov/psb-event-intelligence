"""Параллельное чтение источников, атомарное сохранение документов и их курсора."""
import logging
import time
from uuid import uuid4

from ..parallel import prepare
from . import Context

log = logging.getLogger("engine.collector")


class FetchStore:
    """Коннектор может продвинуть курсор только вместе с полученной порцией."""
    def __init__(self, store):
        self.store = store
        self.states = {}

    def __getattr__(self, key):
        return getattr(self.store, key)

    def set_state(self, source, state):
        self.states[source] = state

    def get_state(self, source):
        return self.states[source] if source in self.states else self.store.get_state(source)


def _record_collection(store, collection_id, started, source, result):
    previous = store.get_state("collection:last")
    if previous.get("started", 0) > started:
        return
    details = previous.get("sources", {}) if previous.get("id") == collection_id else {}
    store.set_state("collection:last", {
        "id": collection_id, "started": started, "sources": {**details, source: result},
    })


def run(ctx: Context, limit=None, sources=None, scheduled=False, collection_id=None, started=None):
    now = time.time()
    collection_id = collection_id or uuid4().hex
    started = now if started is None else started
    sources = list(ctx.sources if sources is None else sources)
    if scheduled:
        sources = [s for s in sources if ctx.store.get_state("poll:" + s.name).get("next_at", 0) <= now]

    def fetch(src):
        fetch_started = time.monotonic()
        buffered = FetchStore(ctx.store)
        try:
            return src.fetch(buffered), buffered.states, round((time.monotonic() - fetch_started) * 1000)
        finally:
            ctx.store.close_reader()

    total = 0
    if len(sources) == 1:
        try:
            results = [fetch(sources[0])]
        except Exception as exc:
            results = [exc]
    else:
        results = prepare(sources, fetch, ctx.settings["pipeline"]["workers"])
    for src, result in zip(sources, results):
        key = "poll:" + src.name
        if isinstance(result, Exception):
            error = getattr(result, "code", type(result).__name__)
            status = getattr(result, "status", None)
            status = status if isinstance(status, str) else "degraded"
            error = error if isinstance(error, str) else f"http_{error}"
            prior = ctx.store.get_state(key)
            failures = prior.get("failures", 0) + 1
            delay = min(ctx.settings["scheduler"]["retry_max_seconds"], 30 * 2 ** min(failures - 1, 10))
            with ctx.store.transaction():
                ctx.store.set_state(key, {"next_at": time.time() + delay, "failures": failures, "error": error, "status": status, "last_success": prior.get("last_success")})
                _record_collection(ctx.store, collection_id, started, src.name, {"error": error, "status": status})
                ctx.store.db.execute("INSERT INTO workbench_collection_history(source,state,error) VALUES (?,?,?)",
                                     (src.name,status,error))
            ctx.count("source_errors_" + src.name)
            log.warning("Источник %s: %s", src.name, error)
            continue
        docs, states, latency = result
        with ctx.store.transaction():
            added = sum(ctx.store.add_raw(d, collection_id=collection_id) for d in docs)
            for name, state in states.items():
                ctx.store.set_state(name, state)
            observed = states.get(src.name, {})
            status = observed.get("status", "live_verified")
            last_success = time.time() if status == "live_verified" else ctx.store.get_state(key).get("last_success")
            ctx.store.set_state(key, {"next_at": time.time() + getattr(src, "interval", 0), "documents": len(docs),
                                      "status": status, "last_success": last_success, "error": observed.get("error"),
                                      "latency_ms": latency, "duplicates": len(docs) - added})
            _record_collection(ctx.store, collection_id, started, src.name, {"received": len(docs), "new": added})
            ctx.store.db.execute("INSERT INTO workbench_collection_history(source,state,received,new_documents,latency_ms,error)"
                                 " VALUES (?,?,?,?,?,?)",(src.name,status,len(docs),added,latency,observed.get("error")))
        total += added
        ctx.count("raw_fetched", len(docs))
        ctx.count("raw_duplicates", len(docs) - added)
    return total

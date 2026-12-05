"""Параллельное чтение источников, атомарное сохранение документов и их курсора."""
import logging
import time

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


def run(ctx: Context, limit=None, sources=None, scheduled=False):
    now = time.time()
    sources = list(ctx.sources if sources is None else sources)
    if scheduled:
        sources = [s for s in sources if ctx.store.get_state("poll:" + s.name).get("next_at", 0) <= now]

    def fetch(src):
        buffered = FetchStore(ctx.store)
        try:
            return src.fetch(buffered), buffered.states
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
            failures = ctx.store.get_state(key).get("failures", 0) + 1
            delay = min(ctx.settings["scheduler"]["retry_max_seconds"], 30 * 2 ** min(failures - 1, 10))
            ctx.store.set_state(key, {"next_at": time.time() + delay, "failures": failures, "error": type(result).__name__})
            ctx.count("source_errors_" + src.name)
            log.warning("Источник %s: %s", src.name, type(result).__name__)
            continue
        docs, states = result
        with ctx.store.transaction():
            added = sum(ctx.store.add_raw(d) for d in docs)
            for name, state in states.items():
                ctx.store.set_state(name, state)
            ctx.store.set_state(key, {"next_at": time.time() + getattr(src, "interval", 0), "documents": len(docs)})
        total += added
        ctx.count("raw_fetched", len(docs))
        ctx.count("raw_duplicates", len(docs) - added)
    return total

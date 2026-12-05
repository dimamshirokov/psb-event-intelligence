"""Scheduler: каждая стадия — отдельная периодическая задача над своей порцией записей.

Стадии не вызывают друг друга: сборщик пишет raw_news(new), парсер берёт new и пишет
company_events(pending), маппер — pending → mapped/not_found, валидатор — mapped → validated,
правила — validated → triggers, ранжировщик — triggers без score. Поэтому любую стадию можно
перезапустить отдельно (`python -m engine stage mapper`), а сбой одной не останавливает остальные.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .config import settings
from .event_intelligence import process as sync_intelligence
from .intelligence import interpret_pending
from .stages import Context, collector, mapper, parser, ranker, rules, validator

log = logging.getLogger("engine.scheduler")


@dataclass
class Job:
    name: str
    run: callable
    interval: float  # секунд между запусками, если прошлый запуск не выбрал порцию целиком
    limit: int = 500
    next_at: float = 0.0
    runs: int = 0
    errors: int = 0
    last_count: int = 0


STAGES = {
    "collector": collector.run, "parser": parser.run, "mapper": mapper.run,
    "validator": validator.run, "intelligence": sync_intelligence, "rules": rules.run, "ranker": ranker.run,
}
ORDER = list(STAGES)


def default_jobs(collect_interval: float = 600, stage_interval: float | None = None) -> list[Job]:
    stage_interval = stage_interval or settings()["scheduler"]["stage_interval"]
    return [Job("collector", collector.run, collect_interval, limit=0)] + [
        Job(name, STAGES[name], stage_interval, limit=settings()["pipeline"]["stage_limits"].get(name,settings()["pipeline"]["batch_size"])) for name in ORDER[1:]]


class Scheduler:
    def __init__(self, ctx: Context, jobs: list[Job] | None = None) -> None:
        self.ctx = ctx
        self.source_scope = None
        self.jobs = jobs or default_jobs()
        self.lock = threading.RLock()  # сериализация downstream-стадий и ручного ingest
        self.parser_lock = threading.RLock()  # один разбор; downstream может читать уже сохранённые события

    def run_job(self, job: Job) -> int:
        with (self.parser_lock if job.name == "parser" else self.lock):
            return self._run_job(job)

    def _run_job(self, job: Job) -> int:
        started = time.monotonic()
        result, error = 0, None
        try:
            result = job.run(self.ctx, job.limit) if job.limit else job.run(self.ctx)
            job.runs += 1
            job.last_count = result
        except Exception as exc:
            error = type(exc).__name__
            job.errors += 1
            self.ctx.count(f"{job.name}_job_errors")
            log.exception("стадия %s завершилась с ошибкой, продолжаю", job.name)
        if result or error or time.monotonic() - started > 0.1:
            self.ctx.store.insert("workbench_stage_runs", {"stage":job.name,"processed":result,
                "latency_ms":round((time.monotonic()-started)*1000),"error":error})
        return result

    def drain(self) -> dict[str, int]:
        """Прогнать стадии после сборщика, пока в очередях есть записи (без ожидания интервалов)."""
        done = {j.name: 0 for j in self.jobs}
        while True:
            moved = 0
            for job in self.jobs:
                if job.name == "collector":
                    continue
                n = self.run_job(job)
                done[job.name] += n
                moved += n
            if not moved:
                return done

    def run_cycle(self, collect: bool = True) -> dict[str, int]:
        """Один полный цикл: сбор, затем все стадии до опустошения очередей."""
        counts = {"collector": 0}
        if collect:
            counts["collector"] = self.run_job(next(j for j in self.jobs if j.name == "collector"))
        for k, v in self.drain().items():
            if k != "collector":
                counts[k] = v
        interpret_pending(self.ctx)
        return counts

    def run_forever(self, stop: threading.Event) -> None:
        """Каждая стадия запускается по своему интервалу; выбрала порцию целиком — сразу ещё раз."""
        from concurrent.futures import ThreadPoolExecutor

        from .workbench_admin import run_source_job, runtime_sources

        jobs = list(self.jobs)
        sources = []
        collector_job = next((j for j in jobs if j.run is collector.run), None)
        if collector_job:
            sources = list(self.ctx.sources)
            jobs.remove(collector_job)
        pending = {}
        parse_task = None
        analysis = None
        next_analysis = 0
        with ThreadPoolExecutor(max_workers=self.ctx.settings["pipeline"]["workers"]) as pool, \
                ThreadPoolExecutor(max_workers=1, thread_name_prefix="parser") as parsing:
            while not stop.is_set():
                now = time.time()
                deadlines = []
                if analysis is not None and analysis.done():
                    try:
                        analysis.result()
                    except Exception:
                        log.exception("Ошибка фоновой интерпретации")
                    analysis = None
                if (self.ctx.llm or self.ctx.rank_llm) and analysis is None and now >= next_analysis:
                    analysis = pool.submit(interpret_pending, self.ctx)
                    next_analysis = now + self.ctx.settings["llm"]["poll_seconds"]
                if collector_job:
                    current = runtime_sources(self.ctx, sources, self.source_scope)
                    configured = {src.name: src for src in current}
                    waiting = self.ctx.store.rows("SELECT id,source FROM workbench_source_jobs WHERE state='queued' ORDER BY rowid")
                    manual = {}
                    for row in waiting:
                        src = configured.get(row["source"])
                        if src is None:
                            from .workbench_admin import manual_source
                            src = manual_source(self.ctx.store, row["source"])
                        if src:
                            manual[src.name] = (src, row["id"])
                    for name, task in list(pending.items()):
                        if task.done():
                            try:
                                collector_job.last_count = task.result()
                            except Exception:
                                collector_job.errors += 1
                                log.exception("Сбой сбора %s", name)
                            collector_job.runs += 1
                            del pending[name]
                    for name, (src, job_id) in manual.items():
                        if name not in pending and len(pending) < self.ctx.settings["pipeline"]["workers"]:
                            pending[name] = pool.submit(run_source_job, self.ctx, src, job_id)
                    for src in current:
                        if src.name in pending or len(pending) >= self.ctx.settings["pipeline"]["workers"]:
                            continue
                        due = self.ctx.store.get_state("poll:" + src.name).get("next_at", 0)
                        profile_due = getattr(src, "profile_due", None)
                        if due <= now or (profile_due and profile_due(self.ctx.store)):
                            started = now - now % collector_job.interval
                            pending[src.name] = pool.submit(
                                collector.run, self.ctx, sources=[src],
                                collection_id=f"scheduled:{started:.6f}", started=started,
                            )
                        else:
                            deadlines.append(due - now)
                    deadlines.append(1)
                for job in jobs:
                    if job.name == "parser":
                        if parse_task is not None and parse_task.done():
                            count = parse_task.result()
                            log.info("Scheduler %s: %d записей, ошибок %d", job.name, count, job.errors)
                            job.next_at = time.monotonic() + (0 if job.limit and count >= job.limit else job.interval)
                            parse_task = None
                        if parse_task is None and time.monotonic() >= job.next_at and not stop.is_set():
                            parse_task = parsing.submit(self.run_job, job)
                        deadlines.append(0.5 if parse_task is not None else job.next_at - time.monotonic())
                        continue
                    if time.monotonic() >= job.next_at and not stop.is_set():
                        self.ctx.store.set_state("scheduler", {"heartbeat":time.time(), "stage":job.name})
                        count = self.run_job(job)
                        log.info("Scheduler %s: %d записей, ошибок %d", job.name,count,job.errors)
                        job.next_at = time.monotonic() + (0 if job.limit and count >= job.limit else job.interval)
                    deadlines.append(job.next_at-time.monotonic())
                if pending:
                    deadlines.append(1)
                stop.wait(max(0.05,min(deadlines,default=5)))

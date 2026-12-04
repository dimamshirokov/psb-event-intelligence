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
    "validator": validator.run, "rules": rules.run, "ranker": ranker.run,
}
ORDER = list(STAGES)


def default_jobs(collect_interval: float = 600, stage_interval: float = 5) -> list[Job]:
    return [Job("collector", collector.run, collect_interval, limit=0)] + [
        Job(name, STAGES[name], stage_interval) for name in ORDER[1:]]


class Scheduler:
    def __init__(self, ctx: Context, jobs: list[Job] | None = None) -> None:
        self.ctx = ctx
        self.jobs = jobs or default_jobs()
        self.lock = threading.RLock()  # одна стадия за раз: фоновый цикл и ручной ingest из API не пересекаются

    def run_job(self, job: Job) -> int:
        with self.lock:
            return self._run_job(job)

    def _run_job(self, job: Job) -> int:
        try:
            n = job.run(self.ctx, job.limit) if job.limit else job.run(self.ctx)
            job.runs += 1
            job.last_count = n
            return n
        except Exception:
            job.errors += 1
            self.ctx.count(f"{job.name}_job_errors")
            log.exception("стадия %s завершилась с ошибкой, продолжаю", job.name)
            return 0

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
        return counts

    def run_forever(self, stop: threading.Event) -> None:
        """Каждая стадия запускается по своему интервалу; выбрала порцию целиком — сразу ещё раз."""
        while not stop.is_set():
            now = time.monotonic()
            for job in self.jobs:
                if stop.is_set() or now < job.next_at:
                    continue
                n = self.run_job(job)
                full = job.limit and n >= job.limit
                job.next_at = time.monotonic() + (0 if full else job.interval)
            stop.wait(max(0.2, min(j.next_at for j in self.jobs) - time.monotonic()))

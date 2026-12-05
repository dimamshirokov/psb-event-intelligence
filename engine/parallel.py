"""Ограниченная конкурентность для синхронных клиентов HTTP и SQLite."""

import asyncio


def prepare(items, fn, workers):
    async def batch():
        slots = asyncio.Semaphore(workers)

        async def one(item):
            async with slots:
                return await asyncio.to_thread(fn, item)

        return await asyncio.gather(
            *(one(item) for item in items), return_exceptions=True
        )

    return asyncio.run(batch())

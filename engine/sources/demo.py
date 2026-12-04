"""Демо-поток: воспроизводит заранее подготовленные документы разных источников порциями,
имитируя появление новых данных во времени. Формат — JSONL с полями Document."""
from __future__ import annotations

import json
from pathlib import Path

from ..models import Document
from ..store import Store
from .base import Source


class DemoSource(Source):
    def __init__(self, name: str, path: Path, batch: int = 2) -> None:
        self.name = name
        self.path = Path(path)
        self.batch = batch

    def _all(self) -> list[Document]:
        lines = self.path.read_text(encoding="utf-8").splitlines()
        return [Document(**json.loads(x)) for x in lines if x.strip() and not x.startswith("//")]

    def fetch(self, store: Store) -> list[Document]:
        docs = self._all()
        cursor = store.get_state(self.name).get("cursor", 0)
        chunk = docs[cursor : cursor + self.batch]
        store.set_state(self.name, {"cursor": cursor + len(chunk), "total": len(docs)})
        return chunk

    def remaining(self, store: Store) -> int:
        st = store.get_state(self.name)
        return max(0, st.get("total", len(self._all())) - st.get("cursor", 0))

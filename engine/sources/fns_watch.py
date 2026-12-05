"""Мониторинг статуса компаний МСП в ФНС («Прозрачный бизнес», pb.nalog.ru).

Для компаний watchlist (МСП, уже найденные движком) раз в сутки сверяется статус ЮЛ.
Переход в «ликвидацию», «реорганизацию», «банкротство» или «предстоящее исключение»
даёт структурное событие с ИНН из официального источника (source=fns, source_type=registry).
"""
from __future__ import annotations

from ..models import Document, now_iso
from ..store import Store
from .base import Source
from .fns import FnsClient, status_from_text

STATUS_EVENT = {
    "liquidating": ("LIQUIDATION", "находится в стадии ликвидации"),
    "liquidated": ("LIQUIDATION", "деятельность прекращена"),
    "bankruptcy": ("BANKRUPTCY", "в процессе банкротства"),
    "reorganizing": ("CAPITAL_SPLIT", "находится в процессе реорганизации"),
    "exclusion_pending": ("LIQUIDATION", "предстоит исключение из ЕГРЮЛ как недействующего"),
}


class FnsStatusSource(Source):
    def __init__(self, name: str = "fns", client: FnsClient | None = None, per_poll: int = 30) -> None:
        self.name = name
        self.client = client
        self.per_poll = per_poll

    def fetch(self, store: Store) -> list[Document]:
        client = self.client or FnsClient(store)
        state = store.get_state(self.name)
        known: dict = state.setdefault("status", {})
        watch = [c for c in store.msp_companies() if len(c["inn"]) == 10]  # статус ЮЛ; у ИП его нет
        if not watch:
            return []
        cursor = state.get("cursor", 0) % len(watch)
        batch = (watch[cursor:] + watch[:cursor])[: self.per_poll]
        state["cursor"] = cursor
        docs = []
        for c in batch:
            try:
                card = client.pb_card(c["inn"]) or {}
            except Exception as exc:
                state["last_error"] = f"{type(exc).__name__}: {exc}"[:200]
                break  # капча/недоступность — не долбим сервис дальше в этом проходе
            status = "liquidated" if card.get("liquidated") else status_from_text(card.get("status_text"))
            state["cursor"] += 1
            if status == "unknown":
                continue
            prev = known.get(c["inn"])
            known[c["inn"]] = status
            if status == prev or status not in STATUS_EVENT:
                continue
            etype, phrase = STATUS_EVENT[status]
            docs.append(Document(
                source="fns", source_type="registry", published_at=now_iso(),
                url=f"https://pb.nalog.ru/search.html#t={c['inn']}",
                title=f"{c['name']} {phrase} (сведения ФНС)",
                text=f"По данным сервиса ФНС «Прозрачный бизнес» {c['name']} (ИНН {c['inn']}): "
                     f"{card.get('status_text') or phrase}.",
                meta={"event_type": etype, "inn": c["inn"], "ref": f"fns-status:{c['inn']}:{status}"},
            ))
        store.set_state(self.name, state)
        return docs

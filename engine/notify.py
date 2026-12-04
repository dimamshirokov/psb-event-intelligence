"""Уведомления о новых записях потока: консоль, JSONL, вебхук, Telegram, SSE для дашборда."""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import urllib.request
from pathlib import Path

log = logging.getLogger("engine.notify")


class Broker:
    """In-process pub/sub для Server-Sent Events: каждый клиент дашборда получает свою очередь."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, kind: str, payload: dict) -> None:
        with self._lock:
            for q in self._subs:
                try:
                    q.put_nowait((kind, payload))
                except queue.Full:
                    pass


def _headline(rec: dict) -> str:
    ev = rec["event"]
    names = "; ".join(t["name"] for t in rec["triggers"])
    if rec["record_type"] == "retraction":
        return f"ОТЗЫВ сигнала | ИНН {rec['inn']} | {ev['label']} — событие опровергнуто"
    return f"ИНН {rec['inn']} | {rec['company'].get('name') or ''} | {ev['label']} → {names}"


class ConsoleNotifier:
    COLORS = {"product": "\033[92m", "risk": "\033[91m", "retraction": "\033[93m"}

    def __call__(self, rec: dict) -> None:
        kind = "retraction" if rec["record_type"] == "retraction" else (
            "risk" if any(t["kind"] == "risk" for t in rec["triggers"]) else "product")
        print(f"{self.COLORS[kind]}● {_headline(rec)}\033[0m", flush=True)


class JsonlNotifier:
    """Основной машинный выход: одна JSON-запись на строку (удобно для Kafka/ETL)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def __call__(self, rec: dict) -> None:
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _post_json(url: str, payload: dict) -> None:
    req = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=5).close()
    except Exception as exc:  # уведомление не должно ронять конвейер
        log.warning("notify %s failed: %s", url.split("/bot")[0], exc)


class WebhookNotifier:
    def __init__(self, url: str) -> None:
        self.url = url

    def __call__(self, rec: dict) -> None:
        threading.Thread(target=_post_json, args=(self.url, rec), daemon=True).start()


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str) -> None:
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id

    def __call__(self, rec: dict) -> None:
        ev = rec["event"]
        lines = [_headline(rec), "", ev["description"][:300]]
        lines += [f"• {t['name']} ({t['rule_id']}): {t['why']}" for t in rec["triggers"]]
        lines += [s["url"] for s in ev["sources"] if s.get("url")][:2]
        payload = {"chat_id": self.chat_id, "text": "\n".join(lines), "disable_web_page_preview": True}
        threading.Thread(target=_post_json, args=(self.url, payload), daemon=True).start()


def default_notifiers(settings: dict, broker: Broker | None = None, console: bool = True) -> list:
    cfg = settings["notify"]
    out: list = [JsonlNotifier(cfg["jsonl_path"])]
    if console:
        out.append(ConsoleNotifier())
    if os.environ.get(cfg["webhook_url_env"]):
        out.append(WebhookNotifier(os.environ[cfg["webhook_url_env"]]))
    token, chat = os.environ.get(cfg["telegram_token_env"]), os.environ.get(cfg["telegram_chat_env"])
    if token and chat:
        out.append(TelegramNotifier(token, chat))
    if broker:
        out.append(lambda rec: broker.publish("record", rec))
    return out

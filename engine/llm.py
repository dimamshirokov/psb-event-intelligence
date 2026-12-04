"""Клиент LLM для стадии «фильтр + парсер»: OpenAI-совместимый /chat/completions на stdlib.

Настройка переменными окружения:
    LLM_BASE_URL  — например http://localhost:11434/v1 (Ollama), https://<vllm>/v1, шлюз YandexGPT
    LLM_API_KEY   — ключ (для Ollama не нужен)
    LLM_MODEL     — имя модели, например qwen2.5:7b-instruct

Ответ модели — только JSON по схеме ниже; он строго проверяется. При невалидном ответе
делается одна повторная попытка, затем парсер переходит на правила (config/events.json).
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

from .sources.base import ssl_context

COMPANY_TYPES = ("ООО", "АО", "ПАО", "ЗАО", "ОАО", "НАО", "ИП", "ГУП", "МУП", "АНО", "НКО", "ФГУП", "КФХ", "другое")
ROLES = ("subject", "object")

SYSTEM_PROMPT = """Ты — аналитик банка. Из новости на русском языке извлеки значимые события, которые \
произошли с конкретными российскими компаниями (юрлицами или ИП). Нерелевантные новости (политика, спорт, \
макроэкономика без конкретной компании) — relevant=false и пустой список событий.

Допустимые типы событий (event_type):
{types}

Для каждого события верни объект:
- company_name: название компании без организационно-правовой формы и без кавычек (например «Ромашка»);
- company_type: одно из {company_types} или null;
- role: "subject", если компания совершает действие (открыла, выиграла, подала иск, заключила), \
"object", если действие направлено на компанию (иск к компании, блокировка счетов компании, компания — заказчик);
- location: регион или город, если указан в тексте, иначе null;
- inn: ИНН из текста (10 или 12 цифр) или null — никогда не придумывай ИНН;
- event_type: один из типов выше;
- event_date: дата события в формате YYYY-MM-DD, если указана, иначе null;
- amount: сумма в рублях числом или null;
- quote: ДОСЛОВНАЯ цитата из текста (одно предложение), подтверждающая событие — копируй символ в символ;
- confidence: уверенность от 0 до 1;
- negated: true, если текст опровергает событие (опроверг, расторг, не планирует);
- hedged: true, если формулировка неуверенная (по данным источников, может, планирует).

Отвечай ТОЛЬКО JSON без пояснений и без markdown:
{{"relevant": true|false, "events": [ ... ]}}"""


class LLMError(RuntimeError):
    pass


def config_from_env() -> dict | None:
    base = os.environ.get("LLM_BASE_URL")
    model = os.environ.get("LLM_MODEL")
    if not base or not model:
        return None
    return {"base_url": base.rstrip("/"), "model": model, "api_key": os.environ.get("LLM_API_KEY", "")}


def _post(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **headers})
    ctx = ssl_context() if url.startswith("https") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8"))


def _extract_json(content: str) -> dict:
    content = content.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", content, re.S)  # модели иногда оборачивают в markdown
    if m:
        content = m.group(1).strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError as exc:
        raise LLMError(f"ответ не JSON: {exc}") from exc


def validate(data: dict, event_types: set[str]) -> list[dict]:
    """Строгая проверка схемы ответа. Возвращает нормализованный список событий."""
    if not isinstance(data, dict) or not isinstance(data.get("relevant"), bool) or not isinstance(data.get("events"), list):
        raise LLMError("ожидался объект {relevant: bool, events: list}")
    out = []
    for i, e in enumerate(data["events"]):
        def need(key, types, allow_none=False):
            v = e.get(key) if isinstance(e, dict) else None
            if v is None and allow_none:
                return None
            if not isinstance(v, types) or isinstance(v, bool):  # bool — подкласс int, его отсекаем
                raise LLMError(f"events[{i}].{key}: неверный тип ({v!r})")
            return v

        name = need("company_name", str).strip().strip("«»\"")
        etype = need("event_type", str)
        if etype not in event_types:
            raise LLMError(f"events[{i}].event_type: неизвестный тип {etype}")
        ctype = need("company_type", str, True)
        if ctype is not None and ctype not in COMPANY_TYPES:
            ctype = "другое"
        role = need("role", str)
        if role not in ROLES:
            raise LLMError(f"events[{i}].role: {role}")
        inn = need("inn", str, True)
        if inn is not None and not re.fullmatch(r"\d{10}|\d{12}", inn):
            inn = None
        date = need("event_date", str, True)
        if date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            date = None
        amount = need("amount", (int, float), True)
        quote = need("quote", str).strip()
        conf = need("confidence", (int, float))
        if not name or not quote or not 0 <= conf <= 1:
            raise LLMError(f"events[{i}]: пустое название/цитата или confidence вне [0,1]")
        out.append({
            "company_name": name, "company_type": ctype, "role": role, "location": need("location", str, True),
            "inn": inn, "event_type": etype, "event_date": date, "amount": float(amount) if amount else None,
            "quote": quote, "confidence": float(conf), "negated": bool(e.get("negated")), "hedged": bool(e.get("hedged")),
        })
    if not data["relevant"] and out:
        raise LLMError("relevant=false, но есть события")
    return out


class LLMClient:
    def __init__(self, base_url: str, model: str, api_key: str = "", timeout: int = 60, post=_post) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.post = post
        self.calls = 0

    @classmethod
    def from_env(cls) -> "LLMClient | None":
        cfg = config_from_env()
        return cls(cfg["base_url"], cfg["model"], cfg["api_key"]) if cfg else None

    def extract(self, title: str, text: str, catalog: dict[str, str]) -> list[dict]:
        """События из новости по каталогу {тип: описание}. Исключение LLMError — если дважды не вышло."""
        system = SYSTEM_PROMPT.format(types="\n".join(f"- {t}: {d}" for t, d in catalog.items()),
                                      company_types=", ".join(COMPANY_TYPES))
        user = f"Заголовок: {title}\n\nТекст: {text or '(только заголовок)'}"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        last: Exception | None = None
        for _ in range(2):  # одна повторная попытка
            self.calls += 1
            try:
                resp = self.post(self.url, {
                    "model": self.model, "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                }, headers, self.timeout)
                content = resp["choices"][0]["message"]["content"]
                return validate(_extract_json(content), set(catalog))
            except (LLMError, KeyError, IndexError, TypeError, ValueError, OSError) as exc:
                last = exc
        raise LLMError(f"LLM не дал валидный ответ: {last}")

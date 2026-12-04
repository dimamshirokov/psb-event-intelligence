"""4. Валидатор: company_events(mapped) → validated, is_valid + validation_reason.

Проверки (по схеме организаторов):
* существует ли компания?      — запись в реестре МСП ФНС / ЕГРЮЛ (ОГРН);
* активна ли она?              — статус ЕГРЮЛ / «Прозрачного бизнеса»: прекратившая деятельность не проходит;
* нет ли противоречивых событий? — опровержение снимает событие и отзывает выданные триггеры,
                                  повтор того же события — дубль, второй источник повышает уверенность;
* есть ли цитата?              — цитата обязана дословно (с точностью до пробелов и кавычек) найтись
                                  в тексте сырой новости.
Уверенность — noisy-OR по независимым источникам: 1 − Π(1 − доверие). Ниже порога — событие
ждёт подтверждения (is_valid = 0, awaiting = 1) и станет валидным, если придёт второй источник.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from ..extract import source_text
from ..models import now_iso
from . import Context
from .output import emit

log = logging.getLogger("engine.validator")
_QUOTES = str.maketrans({"«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "ё": "е", " ": " "})


def _canon(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower().translate(_QUOTES)).strip(" .")


def _ru(x: float) -> str:
    """0.5 → «0,50» (как в интерфейсе)."""
    return f"{x:.2f}".replace(".", ",")


def quote_found(quote: str, raw_text: str) -> bool:
    q = _canon(quote)
    return len(q) >= 10 and q in _canon(raw_text)


def _day(iso: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((iso or "")[:10])
    except ValueError:
        return None


class Validator:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.store = ctx.store
        cfg = ctx.settings["verification"]
        self.trust_by_source = cfg["trust_by_source"]
        self.trust_by_type = cfg["trust_by_source_type"]
        self.hedge = cfg["hedge_factor"]
        self.threshold = cfg["confirm_threshold"]
        self.window = cfg["dedup_window_days"]
        self.official = set(cfg["official_source_types"])

    def trust(self, row: dict) -> float:
        t = self.trust_by_source.get(row["source"], self.trust_by_type.get(row["source_type"], 0.4))
        if row["hedged"]:
            t *= self.hedge
        if row["parser"] in ("llm", "gigachat", "local") and row["confidence"] is not None:
            t *= max(0.5, float(row["confidence"]))  # LLM не уверена в разборе → ниже доверие
        return round(t, 3)

    @staticmethod
    def noisy_or(sources: list[dict]) -> float:
        best: dict[str, float] = {}  # один и тот же источник дважды — не независимое подтверждение
        for s in sources:
            best[s["source"]] = max(best.get(s["source"], 0.0), s["trust"])
        miss = 1.0
        for t in best.values():
            miss *= 1.0 - t
        return round(1.0 - miss, 3)

    def related(self, row: dict) -> list[dict]:
        """Тот же ИНН и тип события в окне дедупликации (разные номера закупок/дел — разные события)."""
        out = []
        d0 = _day(row["event_date"])
        for e in self.store.rows("SELECT * FROM company_events WHERE inn=? AND event_type=? AND status='validated'"
                                 " AND id<>? ORDER BY created_at, rowid", (row["inn"], row["event_type"], row["id"])):
            d1 = _day(e["event_date"])
            if d0 and d1 and abs((d0 - d1).days) > self.window:
                continue
            if row["ref"] and e["ref"] and row["ref"] != e["ref"]:
                continue
            out.append(e)
        return out

    def finish(self, row: dict, valid: bool, reasons: list[str], code: str, detail: dict | None = None,
               **extra) -> None:
        """Итог валидатора: машинный код причины (reason_code) и понятное объяснение (validation_reason)."""
        self.store.update("company_events", row["id"], status="validated", is_valid=valid,
                          validation_reason="; ".join(reasons), reason_code=code, reason_detail=detail, **extra)
        self.ctx.count("validated_valid" if valid else "validated_invalid")
        if self.ctx.on_event:
            self.ctx.on_event(row["id"])

    def retract(self, e: dict, why: str, by: str) -> None:
        """Опровергнутое событие: снять валидность и отозвать уже выданные триггеры."""
        self.store.update("company_events", e["id"], is_valid=False, awaiting=False, reason_code="retracted",
                          related_event_id=by, reason_detail={"by": by},
                          validation_reason=(e["validation_reason"] or "") + f"; опровергнуто: {why}")
        active = self.store.rows("SELECT * FROM triggers WHERE event_id=? AND status='active'", (e["id"],))
        if active:
            self.store._x("UPDATE triggers SET status='retracted' WHERE event_id=?", (e["id"],))
            emit(self.ctx, e["id"], "retraction")
            self.ctx.count("triggers_retracted", len(active))

    def validate(self, row: dict) -> None:
        if not row["inn"]:  # родитель отраслевого события: проверяются дочерние записи
            return self.finish(row, True, ["Групповое отраслевое событие, проверяются записи по компаниям"],
                               "industry_group")
        reasons: list[str] = []
        c = self.store.company(row["inn"]) or {}
        # 1. существует ли компания
        if not c:
            return self.finish(row, False, [f"ИНН {row['inn']} не найден в реестре МСП и ЕГРЮЛ"], "company_missing")
        where = "реестре МСП ФНС" if (c.get("origin") or "registry").startswith("registry") else "ЕГРЮЛ"
        reasons.append(f"Компания существует: {c.get('name')} в {where}" + (f", ОГРН {c['ogrn']}" if c.get("ogrn") else ""))
        # 2. активна ли она
        status = c.get("status") or "active"
        if status == "liquidated":
            return self.finish(row, False, reasons + ["Деятельность компании прекращена"], "company_inactive")
        reasons.append("Компания действующая" if status == "active" else f"Статус компании: {status}")
        # 3. есть ли цитата
        raw = self.store.rows("SELECT title, text FROM raw_news WHERE id=?", (row["raw_id"],))
        raw_text = source_text(raw[0]["title"] or "", raw[0]["text"] or "") if raw else ""
        if not (row["quote"] or "").strip():
            return self.finish(row, False, reasons + ["Нет цитаты из источника"], "quote_missing")
        if not quote_found(row["quote"], raw_text):
            return self.finish(row, False, reasons + ["Цитата не найдена в тексте источника"], "quote_not_found")
        reasons.append("Цитата найдена в источнике")
        # 4. противоречивые события
        src = {"source": row["source"], "url": row["url"], "raw_id": row["raw_id"], "trust": self.trust(row)}
        related = self.related(row)
        if row["negated"]:
            for e in [e for e in related if e["is_valid"] or e["awaiting"]]:
                self.retract(e, f"{row['source']}, {row['event_date'] or ''}: {row['title']}", row["id"])
            return self.finish(row, False, reasons + [f"Источник {row['source']} опровергает событие"], "denied",
                               sources=[src], confidence=0.0)
        denial = next((e for e in related if e["negated"]), None)
        if denial and row["source_type"] not in self.official:
            return self.finish(row, False, reasons + ["Противоречит более раннему опровержению"], "contradicts_denial",
                               related_event_id=denial["id"])
        alive = [e for e in related if e["is_valid"] or e["awaiting"]]
        if alive:
            base = alive[0]
            sources = json.loads(base["sources"] or "[]")
            if any(s.get("raw_id") == row["raw_id"] for s in sources):
                return self.finish(row, False, reasons + [f"Дубль события {base['id']} из того же документа"],
                                   "duplicate", related_event_id=base["id"])
            sources.append(src)
            conf = self.noisy_or(sources)
            fields = {"sources": sources, "confidence": conf}
            note = f"подтверждено источником {row['source']}, уверенность {conf:.2f}"
            if base["awaiting"] and conf >= self.threshold:
                fields.update(is_valid=True, awaiting=False, reason_code="valid",
                              reason_detail={"score": conf, "threshold": self.threshold})
                note = f"Подтверждено вторым источником ({row['source']}), уверенность {conf:.2f}"
            self.store.update("company_events", base["id"],
                              validation_reason=(base["validation_reason"] or "") + "; " + note, **fields)
            return self.finish(row, False, reasons + [f"Дубль: то же событие, что {base['id']} ({base['source']})"],
                               "duplicate", related_event_id=base["id"])
        # 5. уверенность одного источника
        conf = self.noisy_or([src])
        if conf >= self.threshold:
            kind = "официальный источник" if row["source_type"] in self.official else "источник"
            if row["event_type"] == "LIQUIDATION" and status == "active":  # статус для блокировки офферов
                c["status"] = "liquidating"
                self.store.upsert_companies([c])
            return self.finish(row, True, reasons + [f"{kind} {row['source']}, уверенность {conf:.2f}"], "valid",
                               {"score": conf, "threshold": self.threshold},
                               sources=[src], confidence=conf, awaiting=False)
        why = "неуверенная формулировка, " if row["hedged"] else ""
        return self.finish(row, False, reasons + [f"Ждёт подтверждения: {why}уверенность {_ru(conf)} при пороге "
                                                  f"{_ru(self.threshold)}"], "awaiting_confirmation",
                           {"score": conf, "threshold": self.threshold, "hedged": bool(row["hedged"])},
                           sources=[src], confidence=conf, awaiting=True)


def run(ctx: Context, limit: int = 500) -> int:
    v = Validator(ctx)
    rows = ctx.store.rows("SELECT * FROM company_events WHERE status='mapped' ORDER BY created_at, rowid LIMIT ?",
                          (limit,))
    for row in rows:
        try:
            v.validate(row)
        except Exception:
            ctx.count("validator_errors")
            log.exception("валидатор: ошибка на %s", row["id"])
            ctx.store.update("company_events", row["id"], status="validated", is_valid=False,
                             reason_code="validator_error", validation_reason=f"ошибка валидатора ({now_iso()})")
    return len(rows)

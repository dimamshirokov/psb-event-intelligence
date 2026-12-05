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

from ..extract import current_expansion_evidence, source_text
from ..models import MOSCOW, now_iso, short_hash
from ..textutil import find_amount, inn_is_valid, norm_company
from ..llm import LLM_PARSERS
from . import Context
from .output import emit

log = logging.getLogger("engine.validator")
_QUOTES = str.maketrans({"«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "ё": "е", " ": " "})


def _canon(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").lower().translate(_QUOTES)).strip(" .")


def _ru(x: float) -> str:
    """0.5 → «0,50» (как в интерфейсе)."""
    return f"{x:.2f}".replace(".", ",")


def ctx_polarity(ctx, event_type: str) -> str:
    return ctx.catalog.polarity(event_type)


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
        self.retractions = []
        self.ctx = ctx
        self.store = ctx.store
        cfg = ctx.settings["verification"]
        self.trust_by_source = cfg["trust_by_source"]
        self.trust_by_type = cfg["trust_by_source_type"]
        self.hedge = cfg["hedge_factor"]
        self.threshold = cfg["confirm_threshold"]
        self.window = cfg["dedup_window_days"]
        self.official = set(cfg["official_source_types"])
        self.cfg = cfg

    def trust(self, row: dict) -> float:
        t = self.trust_by_source.get(row["source"], self.trust_by_type.get(row["source_type"], 0.4))
        t = self.cfg.get("event_source_weights", {}).get(row["event_type"], {}).get(row["source_type"], t)
        if row["hedged"]:
            t *= self.hedge
        return round(t, 3)

    @staticmethod
    def noisy_or(sources: list[dict]) -> float:
        # Одинаковая цитата, URL первоисточника или один издатель образуют одно подтверждение.
        groups = []
        for s in sources:
            keys = {(k, s[k]) for k in ("source", "origin", "content", "publisher") if s.get(k)}
            weight = s["trust"]
            for prior, trust in list(groups):
                if keys & prior:
                    groups.remove((prior, trust))
                    keys |= prior
                    weight = max(weight, trust)
            groups.append((keys, weight))
        miss = 1.0
        for _, weight in groups:
            miss *= 1.0 - weight
        return round(1.0 - miss, 3)

    def related(self, row: dict) -> list[dict]:
        """Тот же ИНН и тип события в окне дедупликации (разные номера закупок/дел — разные события)."""
        out = []
        d0 = _day(row["event_date"])
        event_types = (row["event_type"],)
        contracts = {"NEW_CONTRACT", "TENDER_WIN", "CONSTRUCTION_TENDER_WIN"}
        signed = row["source_type"] == "procurement" and row["ref"] and row["event_type"] in contracts
        if signed:
            event_types = tuple(sorted(contracts))
        marks = ",".join("?" for _ in event_types)
        for e in self.store.rows(f"SELECT * FROM company_events WHERE inn=? AND event_type IN ({marks}) AND status='validated'"
                                 " AND id<>? ORDER BY created_at, rowid", (row["inn"], *event_types, row["id"])):
            if e["event_type"] != row["event_type"] and e["source_type"] != "procurement":
                continue
            d1 = _day(e["event_date"])
            if d0 and d1 and abs((d0 - d1).days) > self.window:
                continue
            if row["ref"] or e["ref"]:
                same = bool(row["ref"] and str(row["ref"]).casefold() == str(e["ref"]).casefold())
            else:
                same = _canon(row["quote"]) == _canon(e["quote"])
            if same:
                out.append(e)
        return out

    def finish(self, row: dict, valid: bool, reasons: list[str], code: str, detail: dict | None = None,
               **extra) -> None:
        """Итог валидатора: машинный код причины (reason_code) и понятное объяснение (validation_reason)."""
        state = "validated" if valid else {
            "duplicate":"duplicate", "awaiting_confirmation":"needs_verification",
            "contradicts_denial":"conflicting", "conflict":"conflicting",
            "uncertain":"needs_verification"
        }.get(code, "rejected")
        self.store.update("company_events", row["id"], status="validated", is_valid=valid,
                          validation_status=state, validated_at=now_iso(),
                          validation_reason="; ".join(reasons), reason_code=code, reason_detail=detail, **extra)
        self.ctx.count("validated_valid" if valid else "validated_invalid")
        if self.ctx.on_event:
            self.ctx.on_event(row["id"])

    def retract(self, e: dict, why: str, by: str) -> None:
        """Опровергнутое событие: снять валидность и отозвать уже выданные триггеры."""
        self.store.update("company_events", e["id"], is_valid=False, awaiting=False, reason_code="retracted",
                          validation_status="conflicting", contradictory_sources=[by],
                          related_event_id=by, reason_detail={"by": by},
                          validation_reason=(e["validation_reason"] or "") + f"; опровергнуто: {why}")
        active = self.store.rows("SELECT * FROM triggers WHERE event_id=? AND status='active'", (e["id"],))
        if active:
            self.store._x("UPDATE triggers SET status='retracted' WHERE event_id=?", (e["id"],))
            self.retractions.append(e["id"])
            self.ctx.count("triggers_retracted", len(active))

    def validate(self, row: dict) -> None:
        if not row["inn"]:  # родитель отраслевого события: проверяются дочерние записи
            return self.finish(row, True, ["Групповое отраслевое событие, проверяются записи по компаниям"],
                               "industry_group")
        reasons: list[str] = []
        c = self.store.company(row["inn"]) or {}
        # 1. существует ли компания
        historical = row["event_type"] in {"LIQUIDATION","BANKRUPTCY"} and c.get("was_msp")
        if not c or not inn_is_valid(row["inn"]) or not (c.get("is_msp") or historical):
            return self.finish(row, False, [f"ИНН {row['inn']} не найден в реестре МСП и ЕГРЮЛ"], "company_missing")
        where = "реестре МСП ФНС" if (c.get("origin") or "registry").startswith("registry") else "ЕГРЮЛ"
        reasons.append(f"Компания существует: {c.get('name')} в {where}" + (f", ОГРН {c['ogrn']}" if c.get("ogrn") else ""))
        # 2. активна ли она
        status = c.get("status") or "active"
        if status == "liquidated" and row["event_type"] not in {"LIQUIDATION","BANKRUPTCY"}:
            return self.finish(row, False, reasons + ["Деятельность компании прекращена"], "company_inactive")
        reasons.append("Компания действующая" if status == "active" else f"Статус компании: {status}")
        # 3. есть ли цитата
        raw = self.store.rows("SELECT title, text, meta, published_at FROM raw_news WHERE id=?", (row["raw_id"],))
        raw_text = source_text(raw[0]["title"] or "", raw[0]["text"] or "") if raw else ""
        if not (row["quote"] or "").strip():
            return self.finish(row, False, reasons + ["Нет цитаты из источника"], "quote_missing")
        if not quote_found(row["quote"], raw_text):
            return self.finish(row, False, reasons + ["Цитата не найдена в тексте источника"], "quote_not_found")
        reasons.append("Цитата найдена в источнике")
        attrs = row.get("attributes")
        attrs = json.loads(attrs) if isinstance(attrs, str) and attrs else (attrs or {})
        if (row["parser"] != "structured" and attrs.get("actor_grounded") is False and not attrs.get("brand")
                and not row.get("parent_id") and row["event_type"] != "INDUSTRY_SUPPORT"
                and ctx_polarity(self.ctx, row["event_type"]) == "sales"):
            # компания есть в тексте, но цитата о другом: «Тирзепатид вышел на рынок» не новый канал аптечной сети
            return self.finish(row, False, reasons + ["Компания не упомянута в цитате, подтверждающей событие"],
                               "actor_not_in_quote")
        # 4. противоречивые события
        src = {"source":row["source"], "url":row["url"], "raw_id":row["raw_id"], "trust":self.trust(row),
               "content":short_hash(_canon(row["quote"])), "origin":row["origin_key"] or row["url"],
               "publisher":self.cfg.get("source_groups", {}).get(row["source"])}
        if row["assertion"] in {"rumor", "forecast", "assumption"}:
            return self.finish(row, False, reasons + ["Нужна фактическая публикация"], "uncertain", sources=[src])
        metadata = json.loads(raw[0]["meta"] or "{}") if raw else {}
        if metadata.get("publication_date_unknown"):
            return self.finish(row,False,reasons + ["В ленте отсутствует дата публикации"],"uncertain",sources=[src])
        if (row["event_type"] == "BRANCH_OPENING" and row["parser"] != "structured"
                and not current_expansion_evidence(row["quote"], raw[0]["published_at"] or "")):
            return self.finish(row, False, reasons + ["Цитата описывает давнее событие или общую оценку"],
                               "uncertain", sources=[src])
        when = _day(row["event_date"])
        age = (datetime.now(MOSCOW).date() - when.date()).days if when else None
        if age is None or age > self.cfg["max_event_age_days"] or (age < 0 and row["assertion"] == "fact"):
            return self.finish(row, False, reasons + ["Дата события требует проверки"], "uncertain", sources=[src])
        if row["parser"] in LLM_PARSERS:
            if row["amount"] is not None and find_amount(row["quote"]) != row["amount"]:
                return self.finish(row, False, reasons + ["Сумма из модели не подтверждена цитатой"], "uncertain", sources=[src])
            if norm_company(row["company_name"] or "") not in norm_company(raw_text):
                return self.finish(row, False, reasons + ["Не подтверждена принадлежность события компании"], "uncertain", sources=[src])
        if row["assertion"] == "plan" and row["source_type"] not in {"company_press","registry","government"}:
            return self.finish(row, False, reasons + ["План требует первичного источника"], "uncertain", sources=[src])
        related = self.related(row)
        if row["negated"] or row["assertion"] == "cancelled":
            if src["trust"] < self.threshold:
                return self.finish(row, False, reasons + ["Опровержение требует независимого подтверждения"], "uncertain", sources=[src])
            for e in [e for e in related if e["is_valid"] or e["awaiting"]]:
                self.retract(e, f"{row['source']}, {row['event_date'] or ''}: {row['title']}", row["id"])
            return self.finish(row, False, reasons + [f"Источник {row['source']} опровергает событие"], "denied",
                               sources=[src], confidence=0.0)
        denial = next((e for e in related if e["reason_code"] == "denied"), None)
        if denial:
            return self.finish(row, False, reasons + ["Противоречит более раннему опровержению"], "contradicts_denial",
                               related_event_id=denial["id"], contradictory_sources=[denial["id"]])
        conflicts = [e for e in related if e["validation_status"] == "conflicting" or
                     (row["amount"] is not None and e["amount"] is not None and row["amount"] != e["amount"])]
        if conflicts:
            for e in conflicts:
                if e["is_valid"]:
                    self.retract(e, "расхождение сведений по одному событию", row["id"])
            return self.finish(row, False, reasons + ["Противоречие по идентификатору события"],
                               "conflict", contradictory_sources=[e["id"] for e in conflicts], sources=[src])
        alive = [e for e in related if (e["is_valid"] or e["awaiting"])
                 and (e["assertion"] or "fact") == (row["assertion"] or "fact")]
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
                fields.update(is_valid=True, validation_status="validated", validated_at=now_iso(), awaiting=False, reason_code="valid",
                              reason_detail={"score": conf, "threshold": self.threshold})
                note = f"Подтверждено вторым источником ({row['source']}), уверенность {conf:.2f}"
            self.store.update("company_events", base["id"],
                              validation_reason=(base["validation_reason"] or "") + "; " + note, **fields)
            if conf != base["confidence"]:
                self.store._x("UPDATE triggers SET scored_on=NULL WHERE event_id=? AND status='active'", (base["id"],))
            return self.finish(row, False, reasons + [f"Дубль: то же событие, что {base['id']} ({base['source']})"],
                               "duplicate", related_event_id=base["id"])
        # 5. уверенность одного источника
        conf = self.noisy_or([src])
        if conf >= self.threshold:
            kind = "официальный источник" if row["source_type"] in self.official else "источник"
            if row["event_type"] == "LIQUIDATION" and row["source_type"] in self.official and status == "active":  # статус для блокировки офферов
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
            v.retractions.clear()
            with ctx.store.transaction():
                v.validate(row)
            for event_id in v.retractions:
                emit(ctx, event_id, "retraction")
        except Exception:
            ctx.count("validator_errors")
            log.exception("валидатор: ошибка на %s", row["id"])
            ctx.store.update("company_events", row["id"], status="validated", is_valid=False,
                             reason_code="validator_error", validation_reason=f"ошибка валидатора ({now_iso()})")
    return len(rows)

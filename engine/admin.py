"""Административный срез (ТЗ 2.0, раздел 7): раздельные воронки продаж и рисков, очереди, источники,
версии правил и моделей, журнал решений, коэффициенты скоринга с происхождением. Доступ — только по токену
PSB_ADMIN_TOKEN в заголовке X-PSB-Admin-Token; без заданного токена административный API выключен.
Секреты (ключи провайдеров) в ответ не попадают."""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def authorized(headers) -> tuple[bool, str]:
    expected = os.getenv("PSB_ADMIN_TOKEN", "")
    if not expected:
        return False, "административный API выключен: не задан PSB_ADMIN_TOKEN"
    given = headers.get("X-PSB-Admin-Token", "")
    return (True, "") if hmac.compare_digest(given.encode(), expected.encode()) else (False, "неверный токен")


def _sha(path: str) -> str:
    return hashlib.sha256((ROOT / path).read_bytes()).hexdigest()[:12]


def versions() -> dict:
    from .event_intelligence import VERSION as RADAR
    from .llm import PROMPT_VERSION
    from .oss import versions as oss

    return {"rules.yaml": _sha("config/rules.yaml"), "events.yaml": _sha("config/events.yaml"),
            "scoring.yaml": _sha("config/scoring.yaml"), "scenarios.yaml": _sha("config/scenarios.yaml"),
            "weak_signals.yaml": _sha("config/weak_signals.yaml"), "radar": RADAR, "prompt": PROMPT_VERSION,
            "libraries": oss()}


def scoring_coefficients() -> dict:
    from .scoring import load

    cfg, version = load()
    return {"config_version": version, "origin": "expert",
            "note": ("Все коэффициенты — экспертные значения прототипа, измеренных на размеченных данных нет. "
                     "Score не вероятность покупки и не решение по кредиту; риск и продажа считаются раздельно."),
            "values": cfg}


def overview(store, limit: int = 50) -> dict:
    from .source_registry import registry

    q = store.rows
    funnel = {kind: q("""SELECT t.status, COUNT(*) n FROM triggers t WHERE t.kind=? GROUP BY 1""", (kind,))
              for kind in ("product", "risk")}
    queues = {"intelligence": q("SELECT COUNT(*) n FROM intelligence_queue")[0]["n"],
              "verification": q("SELECT state, COUNT(*) n FROM verification_tasks GROUP BY 1"),
              "raw_unprocessed": q("SELECT COUNT(*) n FROM raw_news WHERE status IS NULL OR status='new'")[0]["n"]}
    reasons = q("""SELECT COALESCE(reason_code, status) reason, COUNT(*) n FROM company_events
                   WHERE is_valid=0 OR status='not_found' GROUP BY 1 ORDER BY n DESC LIMIT 20""")
    journal = q("""SELECT h.hypothesis_id, y.scenario, y.inn, h.state, h.opportunity, h.recorded_at
                   FROM hypothesis_history h JOIN hypotheses y ON y.id=h.hypothesis_id
                   ORDER BY h.id DESC LIMIT ?""", (limit,))
    return {"versions": versions(), "funnel": funnel, "queues": queues, "rejection_reasons": reasons,
            "decision_journal": journal, "sources": registry(store), "scoring": scoring_coefficients()}

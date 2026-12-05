"""Общие настройки Scheduler, источников, валидации и ранжирования."""

import json
import re
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parents[1] / "config"


@lru_cache(maxsize=1)
def industry_patterns():
    mapping = json.loads((CONFIG / "industries.json").read_text(encoding="utf-8"))
    return [(re.compile(key), value) for key, value in mapping.items() if not key.startswith("_")]


@lru_cache(maxsize=1)
def settings():
    def read(name):
        return yaml.safe_load((CONFIG / name).read_text(encoding="utf-8"))

    cfg = read("engine.yaml")
    validate(cfg, read("events.yaml"), read("rules.yaml"), read("sources.yaml"))
    return cfg


def validate(cfg, catalog, rules, sources):
    types = {event["type"] for event in catalog["events"]}
    triggers = rules["triggers"]
    if len(types) != len(catalog["events"]) or set(triggers) - types:
        raise ValueError(
            "config/events.yaml: повторяющиеся или неизвестные типы событий"
        )
    known_ids = set()
    for event, details in rules["details"].items():
        if event not in triggers or set(details) - set(triggers[event]):
            raise ValueError(
                f"config/rules.yaml: неизвестная пара событие/триггер для {event}"
            )
        known_ids.update(d["id"] for d in details.values())
    if set(rules["risk"]) - {t for names in triggers.values() for t in names}:
        raise ValueError("config/rules.yaml: риск отсутствует в таблице триггеров")
    verification = cfg["verification"]
    weights = [
        verification["confirm_threshold"],
        verification["hedge_factor"],
        *verification["trust_by_source"].values(),
        *verification["trust_by_source_type"].values(),
    ]
    for event, values in verification["event_source_weights"].items():
        if event not in types:
            raise ValueError(f"Неизвестный тип события {event}")
        weights.extend(values.values())
    if not all(0 <= w <= 1 for w in weights):
        raise ValueError("Доверие и пороги должны принадлежать [0, 1]")
    rank = cfg["ranking"]
    if (
        rank["debt_reference_rub"] <= 0
        or not 0 <= rank["debt_min_relevance_factor"] <= 1
    ):
        raise ValueError(
            "config/engine.yaml: неверные параметры значимости задолженности"
        )
    if set(rank["weights_by_rule"]) - known_ids or not all(
        0 < w <= 100
        for w in [*rank["weights_by_rule"].values(), *rank["base_weight"].values()]
    ):
        raise ValueError("config/engine.yaml: неверные веса правил")
    if not 0 < cfg["resolver"]["name_similarity"] <= 1:
        raise ValueError("config/engine.yaml: неверный порог сходства названий")
    if any(set(group["types"]) - types for group in cfg["company_hypotheses"]):
        raise ValueError(
            "config/engine.yaml: неизвестное событие в гипотезе по компании"
        )
    intervals = [s["interval_seconds"] for s in sources["sources"]]
    if (
        min(
            *intervals,
            *cfg["pipeline"]["stage_limits"].values(),
            *rank["source_valid_days"].values(),
            cfg["llm"]["companies_per_poll"],
            cfg["llm"]["poll_seconds"],
            cfg["llm"]["retry_seconds"],
            cfg["pipeline"]["workers"],
            cfg["pipeline"]["batch_size"],
            rank["half_life_days"],
            rank["valid_days"],
            cfg["scheduler"]["stage_interval"],
        )
        <= 0
    ):
        raise ValueError("Размеры порций и интервалы должны быть положительными")

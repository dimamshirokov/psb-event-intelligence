"""Экспериментальный адаптер BERTrend (rte-france/BERTrend, MPL-2.0) в теневом режиме (ТЗ 2.0, 4.3).

Запускается отдельно от движка, в своём окружении `.venv-bertrend` (torch, BERTopic, UMAP, HDBSCAN не входят
в основной путь), по своему расписанию; результаты пишутся в файл и не влияют на рекомендации. Используется
публичный API установленной версии: BERTopicModel, BERTrend.train_topic_models, calculate_signal_popularity,
classify_signals (шум / слабые / сильные сигналы по квантилям Q1/Q3 популярности), group_by_days, EmbeddingService.

Модель эмбеддингов — sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 (Apache-2.0, поддерживает
русский), ревизия закреплена. Банковская модель не обучается. Найденные кластеры — кандидаты тем, а не
подтверждённые тренды; рядом показывается пересечение с темами config/weak_signals.yaml.

    HF_HOME=.cache/hf BERTREND_BASE_DIR=output/bertrend \\
      .venv-bertrend/bin/python experiments/bertrend_shadow.py --db <копия корпуса> --out output/bertrend/shadow.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
SEED = 42


def _texts(value):
    """Тексты из ячейки Documents: вложенные списки и пары (период, документы) разной формы."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _texts(item)
    elif hasattr(value, "tolist"):
        yield from _texts(value.tolist())


def load_corpus(db_path: str, min_chars: int):
    import pandas as pd

    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = db.execute("""SELECT id, source, url, title, text, substr(published_at,1,10) FROM raw_news
                         WHERE source_type IN ('news','company_press','government') AND published_at IS NOT NULL""").fetchall()
    data = [{"document_id": r[0], "source": r[1], "url": r[2], "title": r[3],
             "text": f"{r[3]}. {(r[4] or '')[:1500]}", "timestamp": r[5]} for r in rows]
    df = pd.DataFrame(data)
    return df[df["text"].str.len() >= min_chars].reset_index(drop=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--granularity", type=int, default=2, help="дней в одном периоде BERTrend")
    parser.add_argument("--window", type=int, default=6, help="ретроспективное окно классификации, дней")
    parser.add_argument("--min-chars", type=int, default=80)
    args = parser.parse_args(argv)

    random.seed(SEED)
    import numpy as np
    import torch
    from importlib import metadata

    np.random.seed(SEED)
    torch.manual_seed(SEED)
    from bertrend.BERTopicModel import BERTopicModel
    from bertrend.BERTrend import BERTrend
    from bertrend.utils.data_loading import group_by_days
    from sentence_transformers import SentenceTransformer

    started = time.time()
    df = load_corpus(args.db, args.min_chars)
    cache = ROOT / "output" / "bertrend" / "embeddings.npy"
    ids = ROOT / "output" / "bertrend" / "embeddings.ids.json"
    if cache.exists() and ids.exists() and json.loads(ids.read_text()) == df["document_id"].tolist():
        embeddings = np.load(cache)  # тот же корпус и модель — повтор без пересчёта
    else:
        encoder = SentenceTransformer(MODEL, revision=REVISION, device="cpu")
        embeddings = encoder.encode(df["text"].tolist(), batch_size=32, show_progress_bar=False, normalize_embeddings=True)
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.save(cache, embeddings)
        ids.write_text(json.dumps(df["document_id"].tolist()))
    embed_seconds = time.time() - started

    topic_model = BERTopicModel({
        "vectorizer_model": {"min_df": 2, "stop_words": None},
        "umap_model": {"n_neighbors": 10, "n_components": 5, "random_state": SEED},
        "hdbscan_model": {"min_cluster_size": 5, "min_samples": 3},
    })
    # Встроенные стоп-слова BERTrend есть только для французского и английского: подставляем русский список
    # NLTK (тот же пакет, что BERTrend уже использует) и пересобираем модели BERTopic с этим словарём.
    from nltk.corpus import stopwords

    topic_model.config["vectorizer_model"]["stop_words"] = stopwords.words("russian")
    topic_model._initialize_models()
    bertrend = BERTrend(topic_model=topic_model)
    grouped = group_by_days(df.copy(), day_granularity=args.granularity)
    # BERTrend индексирует эмбеддинги по позициям исходной таблицы
    models_path = ROOT / "output" / "bertrend" / "models"
    models_path.mkdir(parents=True, exist_ok=True)
    bertrend.train_topic_models(grouped_data=grouped, embedding_model=MODEL, embeddings=embeddings,
                                bertrend_models_path=models_path, save_topic_models=False)
    bertrend.calculate_signal_popularity()
    current = df["timestamp"].max()
    import pandas as pd

    noise, weak, strong = bertrend.classify_signals(window_size=args.window, current_date=pd.Timestamp(current))

    sys.path.insert(0, str(ROOT))
    from engine.weak_signals import topic_hits  # сравнение с известными YAML-темами на том же корпусе

    by_id = {r["document_id"]: r for r in df.to_dict("records")}
    text_to_id = {r["text"]: r["document_id"] for r in df.to_dict("records")}

    def describe(frame, label):
        out = []
        for _, row in frame.iterrows():
            topic = int(row["Topic"])
            cell = (bertrend.merged_df.loc[bertrend.merged_df["Topic"] == topic, "Documents"].iloc[0]
                    if topic in set(bertrend.merged_df["Topic"]) else [])
            docs = list(_texts(cell))
            ids = [text_to_id[d] for d in docs if d in text_to_id]
            yaml_overlap = {}
            for doc_id in ids:
                for name, hit in topic_hits(by_id[doc_id]["title"], by_id[doc_id]["text"]).items():
                    if hit["state"] != "negated":
                        yaml_overlap[name] = yaml_overlap.get(name, 0) + 1
            sizes = bertrend.topic_sizes.get(topic, {})
            out.append({"class": label, "topic_id": topic, "representation": row.get("Representation"),
                        "documents": len(set(ids)), "sources": sorted({by_id[i]["source"] for i in ids}),
                        "first_seen": str(min(sizes.get("Timestamps", [None]) or [None])),
                        "popularity": [round(float(p), 4) for p in sizes.get("Popularity", [])][-8:],
                        "timestamps": [str(t)[:10] for t in sizes.get("Timestamps", [])][-8:],
                        "examples": [{"title": by_id[i]["title"], "url": by_id[i]["url"]} for i in list(dict.fromkeys(ids))[:3]],
                        "yaml_topics_overlap": yaml_overlap})
        return out

    result = {
        "mode": "shadow", "library": {k: metadata.version(k) for k in ("bertrend", "bertopic", "sentence-transformers", "torch")},
        "embedding_model": {"name": MODEL, "revision": REVISION, "license": "Apache-2.0"}, "seed": SEED,
        "corpus": {"documents": len(df), "periods": len(grouped), "granularity_days": args.granularity,
                   "from": df["timestamp"].min(), "to": current},
        "window_days": args.window, "seconds": {"embedding": round(embed_seconds, 1), "total": round(time.time() - started, 1)},
        "topics_total": int(len(bertrend.merged_df)) if bertrend.merged_df is not None else 0,
        "signals": describe(strong, "strong") + describe(weak, "weak") + describe(noise, "noise"),
        "note": "Кластеры BERTrend — кандидаты тем; не подтверждённые тренды и не основание для рекомендаций.",
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str))
    print(json.dumps({k: v for k, v in result.items() if k != "signals"}, ensure_ascii=False, default=str))
    print({c: sum(s["class"] == c for s in result["signals"]) for c in ("strong", "weak", "noise")})


if __name__ == "__main__":
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    main()

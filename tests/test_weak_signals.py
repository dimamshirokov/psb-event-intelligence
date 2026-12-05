"""Тематический корпус слабых сигналов (ТЗ 2.0, 4.1): формулы долей, роста и ускорения на детерминированном
корпусе, new_topic при нулевой базе, недостаток данных, сопоставимость источников, перепечатки, as-of."""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from engine import weak_signals
from engine.models import Document
from engine.store import Store

AS_OF = date(2026, 12, 5)
OPEN = "ООО «Север» открыло новый производственный цех в Вологде."
NOISE = "Совет директоров обсудил итоги квартала и кадровые вопросы."


class WeakSignalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "ws.db")
        self.cfg = dict(weak_signals.load())
        self.cfg.update(min_total_per_window=4, min_topic_current=1)
        self.n = 0

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def add(self, days_ago, text, source="a", title=None, fetched_late=False, origin=None):
        self.n += 1
        day = (AS_OF - timedelta(days=days_ago)).isoformat()
        meta = {"origin_url": origin} if origin else {}
        doc = Document(source, "news", title or f"Новость {self.n}", text, f"https://{source}.ru/{self.n}", day, meta)
        self.store.add_raw(doc)
        fetched = (AS_OF + timedelta(days=1)).isoformat() if fetched_late else day
        self.store._x("UPDATE raw_news SET fetched_at=? WHERE id=?", (fetched + " 10:00:00", doc.id))

    def fill(self, window, topic_docs, total, source="a"):
        start = 7 * window
        for i in range(total):
            self.add(start + i % 7, OPEN if i < topic_docs else NOISE, source)

    def topic(self, snap, name="production_launch"):
        return next(t for t in snap["topics"] if t["topic"] == name)

    def test_share_growth_and_acceleration(self):
        self.fill(0, 4, 8)   # R0 = 0.5
        self.fill(1, 2, 8)   # R1 = 0.25
        self.fill(2, 2, 8)   # R2 = 0.25
        row = self.topic(weak_signals.corpus_dynamics(self.store, AS_OF.isoformat(), self.cfg))
        self.assertEqual(row["topic_docs"], [4, 2, 2])
        self.assertEqual(row["total_docs"], [8, 8, 8])
        self.assertEqual(row["share"], [0.5, 0.25, 0.25])
        self.assertEqual(row["growth"], 2.0)
        self.assertEqual(row["acceleration"], 0.25)  # 0.5 − 2·0.25 + 0.25
        self.assertEqual(row["status"], "accelerating")
        self.assertEqual(row["windows"][0], {"start": "2026-11-29", "end": "2026-12-05"})

    def test_zero_base_is_new_topic_not_infinite_growth(self):
        self.fill(0, 3, 8)
        self.fill(1, 0, 8)
        self.fill(2, 0, 8)
        row = self.topic(weak_signals.corpus_dynamics(self.store, AS_OF.isoformat(), self.cfg))
        self.assertEqual(row["status"], "new_topic")
        self.assertIsNone(row["growth"])

    def test_small_window_is_insufficient_data(self):
        self.fill(0, 3, 8)
        self.fill(1, 1, 2)
        self.fill(2, 1, 8)
        row = self.topic(weak_signals.corpus_dynamics(self.store, AS_OF.isoformat(), self.cfg))
        self.assertEqual(row["status"], "insufficient_data")
        self.assertIsNone(row["growth"])

    def test_new_source_is_not_counted_as_trend(self):
        for w in range(3):
            self.fill(w, 1, 8, source="a")
        self.fill(0, 8, 8, source="newcomer")  # источник есть только в текущем окне
        snap = weak_signals.corpus_dynamics(self.store, AS_OF.isoformat(), self.cfg)
        self.assertEqual(snap["comparable_sources"], ["a"])
        self.assertEqual(self.topic(snap)["topic_docs"], [1, 1, 1])

    def test_reprints_count_once_and_future_documents_are_excluded(self):
        for w in range(3):
            self.fill(w, 0, 8)
        self.add(1, OPEN, origin="https://press.example/1", title="Открыт цех")
        self.add(1, OPEN, origin="https://press.example/1", title="Открыт цех (перепечатка)")
        self.add(1, OPEN, title="Открыт цех")  # тот же заголовок без адреса первоисточника
        self.add(1, OPEN, fetched_late=True, title="Получено после даты среза")
        row = self.topic(weak_signals.corpus_dynamics(self.store, AS_OF.isoformat(), self.cfg))
        self.assertEqual(row["topic_docs"][0], 1)

    def test_negated_and_planned_mentions(self):
        hits = weak_signals.topic_hits("", "Компания не стала открывать магазин.")
        self.assertEqual(hits["outlet_opening"]["state"], "negated")
        hits = weak_signals.topic_hits("", "Компания планирует открыть кафе в следующем году.")
        self.assertEqual(hits["outlet_opening"]["state"], "planned")
        hits = weak_signals.topic_hits("", "Открытие производства отложено.")
        self.assertEqual(hits["production_launch"]["state"], "negated")

    def test_record_keeps_history_per_date(self):
        for w in range(3):
            self.fill(w, 1, 8)
        weak_signals.record(self.store, AS_OF.isoformat(), self.cfg)
        weak_signals.record(self.store, AS_OF.isoformat(), self.cfg)  # повтор — без дублей
        weak_signals.record(self.store, (AS_OF - timedelta(days=1)).isoformat(), self.cfg)
        rows = self.store.rows("SELECT as_of FROM trend_snapshots WHERE topic='corpus:production_launch' ORDER BY as_of")
        self.assertEqual([r["as_of"] for r in rows], ["2026-12-04", "2026-12-05"])


if __name__ == "__main__":
    unittest.main()

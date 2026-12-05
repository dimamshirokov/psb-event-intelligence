"""River ADWIN как необязательный адаптер рядов (ТЗ 2.0, 4.2): реальный вызов библиотеки на
детерминированных рядах, недостаток истории, пропуск ≠ 0, повтор точки без дубля, простой baseline."""
import tempfile
import unittest
from pathlib import Path

from engine.oss import drift
from engine.store import Store


class DriftTest(unittest.TestCase):
    @unittest.skipUnless(drift.available(), "river не установлена")
    def test_adwin_detects_step_and_ignores_flat_series(self):
        flat = drift.adwin([5.0] * 30)
        self.assertEqual(flat["status"], "no_change")
        step = drift.adwin([5.0] * 15 + [20.0] * 15)
        self.assertEqual(step["status"], "change_detected")
        self.assertEqual(step["direction"], "up")
        self.assertGreaterEqual(step["change_points"][0], 15)  # не раньше фактического изменения
        self.assertTrue(step["library"].startswith("river "))
        self.assertEqual(drift.adwin([5.0] * 15 + [20.0] * 15), step)  # повтор ряда детерминирован

    @unittest.skipUnless(drift.available(), "river не установлена")
    def test_short_series_is_insufficient_history(self):
        self.assertEqual(drift.adwin([3, 4, 5])["status"], "insufficient_history")

    def test_baseline_needs_two_windows(self):
        self.assertEqual(drift.baseline([1, 2, 3])["status"], "insufficient_history")
        self.assertEqual(drift.baseline([5, 5, 5, 12, 12, 12])["status"], "change_detected")
        self.assertEqual(drift.baseline([5, 6, 5, 5, 6, 5])["status"], "no_change")

    def test_observations_store_only_complete_points_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "d.db")
            drift.observe(store, "7700000000", "active_vacancies", "2026-12-01T00:00:00", 4, "work_russia", "полный снимок")
            drift.observe(store, "7700000000", "active_vacancies", "2026-12-01T00:00:00", 4, "work_russia", "полный снимок")
            drift.observe(store, "7700000000", "active_vacancies", "2026-12-03T00:00:00", 6, "work_russia", "полный снимок")
            result = drift.assess(store, "7700000000", "active_vacancies")
            store.db.close()
        self.assertEqual(result["points"], 2)  # пропущенный 2 декабря не превращён в ноль
        self.assertEqual(result["period"], ["2026-12-01T00:00:00", "2026-12-03T00:00:00"])
        self.assertEqual(result["baseline"]["status"], "insufficient_history")


if __name__ == "__main__":
    unittest.main()

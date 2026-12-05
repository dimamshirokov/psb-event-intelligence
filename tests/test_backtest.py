"""Историческая проверка (ТЗ 2.0, раздел 8): только документы до среза, pending не отрицателен, N/A при нуле."""
import sqlite3
import unittest

from benchmarks.backtest import backtest


def db(rows):
    con = sqlite3.connect(":memory:")
    con.executescript("""CREATE TABLE raw_news(id TEXT, published_at TEXT, fetched_at TEXT, url TEXT);
        CREATE TABLE company_events(id TEXT, inn TEXT, event_type TEXT, raw_id TEXT, event_date TEXT,
                                    is_valid INT, parent_id TEXT);""")
    for i, (inn, kind, fetched) in enumerate(rows):
        con.execute("INSERT INTO raw_news VALUES (?,?,?,?)", (f"r{i}", fetched, fetched + " 09:00:00", f"https://x/{i}"))
        con.execute("INSERT INTO company_events VALUES (?,?,?,?,?,1,NULL)", (f"e{i}", inn, kind, f"r{i}", fetched))
    return con


class BacktestTest(unittest.TestCase):
    def test_confirmation_refutation_pending_and_as_of(self):
        con = db([("1", "BRANCH_OPENING", "2026-11-01"), ("1", "EQUIPMENT_PURCHASE", "2026-11-10"),
                  ("2", "NEW_CONTRACT", "2026-11-02"), ("2", "CONTRACT_TERMINATION", "2026-11-12"),
                  ("3", "BRANCH_OPENING", "2026-11-03"),
                  ("4", "BRANCH_OPENING", "2026-11-08")])  # после среза — не гипотеза
        result = backtest(con, "2026-11-05", 20)
        by = {h["inn"]: h for h in result["items"]}
        self.assertEqual(set(by), {"1", "2", "3"})
        self.assertEqual(by["1"]["status"], "confirmed")
        self.assertEqual(by["1"]["lead_time_days"], 9)
        self.assertEqual(by["2"]["status"], "refuted")
        self.assertEqual(by["3"]["status"], "pending")
        self.assertEqual(result["confirmation_rate_among_resolved"], 0.5)  # pending не в знаменателе
        self.assertFalse(result["horizon_covered_by_data"])
        self.assertTrue(all(h["simulation"] for h in result["items"]))

    def test_no_hypotheses_gives_na(self):
        result = backtest(db([("1", "BRANCH_OPENING", "2026-12-01")]), "2026-11-01", 5)
        self.assertEqual(result["hypotheses"], 0)
        self.assertIsNone(result["confirmation_rate_among_resolved"])


if __name__ == "__main__":
    unittest.main()

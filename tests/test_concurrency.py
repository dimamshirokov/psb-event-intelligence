"""Конкурентный доступ к одной БД: потоки HTTP-чтения, опросчик-писатель, второй процесс."""
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.__main__ import InstanceLock  # noqa: E402
from engine.models import Document  # noqa: E402
from engine.store import Store  # noqa: E402


class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "c.db"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_parallel_reads_and_writes(self):
        other = Store(self.path)  # отдельное соединение, как у второго процесса над той же БД
        errors: list[BaseException] = []

        def writer(store, prefix):
            try:
                for i in range(150):
                    store.add_raw(Document(source="t", source_type="news", title=f"{prefix}{i}"))
                    store.insert("company_events", {"id": f"ce_{prefix}{i}", "inn": "7804144573",
                                                    "event_type": "NEW_CONTRACT", "status": "pending"})
                    store.update("company_events", f"ce_{prefix}{i}", status="mapped")
                    store.upsert_companies([{"inn": f"{prefix}{i:04d}", "name": "X", "norm_name": "x"}])
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def reader():
            try:
                for _ in range(300):
                    self.store.doc_counts()
                    self.store.count_companies()
                    self.store.status_counts("company_events")
                    self.store.rows("SELECT * FROM raw_news ORDER BY rowid DESC LIMIT 50")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(self.store, "a")),
                   threading.Thread(target=writer, args=(other, "b"))]
        threads += [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        other.close()
        self.assertEqual(errors, [])
        self.assertEqual(sum(self.store.doc_counts().values()), 300)
        self.assertEqual(self.store.count_companies(), 300)

    def test_second_instance_refused(self):
        lock = InstanceLock(self.path)
        lock.acquire()
        try:
            res = subprocess.run([sys.executable, "-m", "engine", "--db", str(self.path), "--offline",
                                  "run", "--sources", "none"], cwd=ROOT, capture_output=True, text=True, timeout=60)
        finally:
            lock.fh.close()
        self.assertEqual(res.returncode, 1)
        self.assertIn("уже запущен", res.stderr)


if __name__ == "__main__":
    unittest.main()

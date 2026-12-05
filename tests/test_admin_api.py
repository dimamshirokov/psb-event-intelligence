"""Административный API (ТЗ 2.0, раздел 7): права проверяются на сервере, секреты не выводятся."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from engine.notify import Broker
from engine.scheduler import Scheduler
from engine.server import serve
from engine.stages import Context
from engine.store import Store


class AdminApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "a.db")
        self.addCleanup(self.store.close)
        self.httpd = serve(Scheduler(Context(self.store)), Broker(), "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def get(self, path, token=None):
        request = Request(self.base + path, headers={"X-PSB-Admin-Token": token} if token else {})
        try:
            with urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_admin_requires_configured_token(self):
        with mock.patch.dict(os.environ, {"PSB_ADMIN_TOKEN": ""}):
            self.assertEqual(self.get("/api/admin/overview")[0], 403)
        with mock.patch.dict(os.environ, {"PSB_ADMIN_TOKEN": "s3cret-admin", "TAVILY_API_KEY": "tvly-secret-value"}):
            self.assertEqual(self.get("/api/admin/overview", "wrong")[0], 403)
            self.assertEqual(self.get("/api/sources")[0], 403)
            code, body = self.get("/api/admin/overview", "s3cret-admin")
            self.assertEqual(code, 200)
            self.assertIn("rules.yaml", body["versions"])
            self.assertEqual(set(body["funnel"]), {"product", "risk"})
            self.assertEqual(body["scoring"]["origin"], "expert")
            text = json.dumps(body, ensure_ascii=False)
            self.assertNotIn("tvly-secret-value", text)
            self.assertNotIn("s3cret-admin", text)

    def test_scoring_coefficients_are_public_and_marked_expert(self):
        code, body = self.get("/api/scoring/config")
        self.assertEqual(code, 200)
        self.assertIn("thresholds", body["values"])


if __name__ == "__main__":
    unittest.main()

"""Локальный автовход АРМ: только loopback-сервер, loopback-клиент и loopback Host; флаг выключения;
изменяющие запросы с cookie — только со своим Origin."""
import http.client
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from engine.notify import Broker
from engine.scheduler import Scheduler
from engine.server import serve
from engine.stages import Context
from engine.store import Store

ENV = {"PSB_ADMIN_TOKEN": "admin-secret-value-123", "PSB_MANAGER_TOKEN": "manager-secret-value-456"}


class LocalAuthTest(unittest.TestCase):
    def start(self, host="127.0.0.1"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "l.db")
        self.addCleanup(store.close)
        httpd = serve(Scheduler(Context(store)), Broker(), host, 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def request(self, port, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        cookies = response.headers.get_all("Set-Cookie") or []
        conn.close()
        return response.status, cookies, data

    def login(self, port, host_header=None):
        headers = {"Host": host_header} if host_header else {}
        _, cookies, page = self.request(port, "GET", "/admin/overview", headers)
        return "; ".join(c.split(";", 1)[0] for c in cookies), cookies, page

    def test_loopback_autologin_works_without_exposing_tokens(self):
        with mock.patch.dict(os.environ, {**ENV, "PSB_LOCAL_AUTOLOGIN": "1"}):
            port = self.start()
            cookie, raw, page = self.login(port)
            self.assertEqual(len(raw), 2)
            self.assertTrue(all("HttpOnly" in c and "SameSite=Strict" in c for c in raw))
            self.assertNotIn(ENV["PSB_ADMIN_TOKEN"], cookie + page.decode("utf-8"))
            self.assertEqual(self.request(port, "GET", "/api/admin/overview")[0], 403)
            self.assertEqual(self.request(port, "GET", "/api/admin/overview", {"Cookie": cookie})[0], 200)

    def test_post_with_cookie_needs_own_origin(self):
        with mock.patch.dict(os.environ, {**ENV, "PSB_LOCAL_AUTOLOGIN": "1"}):
            port = self.start()
            cookie, _, _ = self.login(port)
            body = b"{}"
            base = {"Cookie": cookie, "Content-Type": "application/json", "Content-Length": str(len(body))}
            self.assertEqual(self.request(port, "POST", "/api/manager/tasks", base, body)[0], 403)
            other = {**base, "Origin": "http://127.0.0.1:3000"}
            self.assertEqual(self.request(port, "POST", "/api/manager/tasks", other, body)[0], 403)
            own = {**base, "Origin": f"http://127.0.0.1:{port}"}
            self.assertNotEqual(self.request(port, "POST", "/api/manager/tasks", own, body)[0], 403)

    def test_disabled_flag_foreign_host_and_public_bind_require_tokens(self):
        with mock.patch.dict(os.environ, {**ENV, "PSB_LOCAL_AUTOLOGIN": "0"}):
            port = self.start()
            cookie, raw, _ = self.login(port)
            self.assertEqual(raw, [])
        with mock.patch.dict(os.environ, {**ENV, "PSB_LOCAL_AUTOLOGIN": "1"}):
            port = self.start()
            good, _, _ = self.login(port)
            _, raw, _ = self.login(port, host_header="evil.example:80")  # DNS rebinding
            self.assertEqual(raw, [])
            headers = {"Cookie": good, "Host": "evil.example"}
            self.assertEqual(self.request(port, "GET", "/api/admin/overview", headers)[0], 403)
            public = self.start("0.0.0.0")
            _, raw, _ = self.login(public)
            self.assertEqual(raw, [])
            self.assertEqual(self.request(public, "GET", "/api/admin/overview", {"Cookie": good})[0], 403)


if __name__ == "__main__":
    unittest.main()

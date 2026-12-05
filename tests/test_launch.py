"""Запуск: менеджерская часть — главный дашборд, прежние адреса АРМ менеджера ведут на него;
браузер открывает две вкладки и выключается флагом --no-browser или PSB_NO_BROWSER=1."""
import http.client
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from engine import __main__ as cli
from engine.notify import Broker
from engine.scheduler import Scheduler
from engine.server import serve
from engine.stages import Context
from engine.store import Store


class ManagerRedirectTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "r.db")
        self.addCleanup(store.close)
        httpd = serve(Scheduler(Context(store)), Broker(), "127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        self.port = httpd.server_address[1]

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", path)
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status, response.getheader("Location")

    def test_manager_pages_redirect_to_dashboard(self):
        for path in ("/manager", "/manager/", "/manager/desk", "/manager/risks?region=x"):
            self.assertEqual(self.get(path), (302, "/"), path)

    def test_dashboard_admin_and_manager_api_are_not_redirected(self):
        self.assertEqual(self.get("/")[0], 200)
        self.assertEqual(self.get("/admin/overview")[0], 200)
        self.assertNotEqual(self.get("/api/manager/opportunities")[0], 302)


class BrowserLaunchTest(unittest.TestCase):
    def test_urls_open_manager_and_admin_on_loopback(self):
        self.assertEqual(cli.browser_urls("127.0.0.1", 8000),
                         ["http://127.0.0.1:8000/", "http://127.0.0.1:8000/admin/overview"])
        self.assertEqual(cli.browser_urls("0.0.0.0", 8001)[1], "http://127.0.0.1:8001/admin/overview")

    def test_no_browser_flag_and_env_disable_opening(self):
        with mock.patch.dict(os.environ, {"PSB_NO_BROWSER": ""}):
            self.assertFalse(cli.should_open_browser(True))
        with mock.patch.dict(os.environ, {"PSB_NO_BROWSER": "1"}):
            self.assertFalse(cli.should_open_browser(False))

    def test_both_tabs_are_opened(self):
        with mock.patch.object(cli.webbrowser, "open") as opened:
            cli.open_workspaces("127.0.0.1", 8000)
        self.assertEqual([c.args[0] for c in opened.call_args_list],
                         ["http://127.0.0.1:8000/", "http://127.0.0.1:8000/admin/overview"])


if __name__ == "__main__":
    unittest.main()

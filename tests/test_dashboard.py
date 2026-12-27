"""Run with python3 -m unittest discover -s tests. No live services required."""

import http.client
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dashboard", ROOT / "ada-dashboard.py")
dashboard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)


class DashboardCommandTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        # Capture the launch arguments without binding a fixed port.
        python = Path(home.name) / "python3"
        python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        python.chmod(0o755)
        self.env = dict(os.environ, HOME=home.name, PATH=home.name + os.pathsep + os.environ["PATH"])

    def launch(self, *args):
        return subprocess.run(
            [str(ROOT / "ada"), "dashboard", *args], env=self.env,
            text=True, capture_output=True, timeout=5,
        )

    def test_invalid_ports_fail_before_launch(self):
        for flag in ("-p", "--port"):
            for value in ([], [""], ["--port"], ["abc"], ["-1"], ["0"], ["65536"], ["999999999999999999999"]):
                with self.subTest(flag=flag, value=value):
                    result = self.launch(flag, *value)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("error:", result.stderr)
                    self.assertIn("port", result.stderr)
                    self.assertNotIn("unbound variable", result.stderr)

    def test_default_and_valid_ports(self):
        for args, port in (([], 7070), (["-p", "1"], 1), (["--port", "08080"], 8080), (["-p", "65535"], 65535)):
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [str(ROOT / "ada-dashboard.py"), str(port)])

    def test_local_server_binding(self):
        with patch.object(sys, "argv", ["ada-dashboard.py"]), \
             patch.object(dashboard.http.server, "ThreadingHTTPServer") as server, \
             patch("builtins.print"):
            dashboard.main()
        server.assert_called_once_with(("127.0.0.1", 7070), dashboard.DashboardHandler)


class DashboardAPITests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.logs = self.home / "logs"
        self.temp = self.home / "tmp"
        self.services = self.home / "services.json"
        for directory in (self.logs, self.temp, self.home / "state", self.home / "pids"):
            directory.mkdir()
        config = patch.multiple(dashboard, ADA_HOME=str(self.home), SERVICES_JSON=str(self.services),
                                LOG_DIRS=[str(self.logs), str(self.temp)])
        config.start()
        self.addCleanup(config.stop)
        self.server = dashboard.http.server.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def get(self, endpoint, expected=200, headers=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        try:
            conn.request("GET", endpoint, headers=headers or {})
            response = conn.getresponse()
            self.assertEqual(response.status, expected)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return json.load(response)
        finally:
            conn.close()

    def tail(self, path, expected=200):
        return self.get("/api/logs/tail?" + urlencode({"path": str(path)}), expected)

    def test_log_listing_and_tail(self):
        log = self.logs / 'service "one".log'
        lines = [f"entry {i}\n" for i in range(100)]
        log.write_text("".join(lines))
        temporary = self.temp / "task.log"
        temporary.write_bytes(b"task\xff")
        listing = self.get("/api/logs")
        self.assertCountEqual([item["path"] for item in listing], [str(log), str(temporary)])
        self.assertEqual(self.tail(log)["content"], "".join(lines[-80:]))
        self.assertEqual(self.tail(temporary)["content"], "task\ufffd")
        log.write_bytes(b"x" * (dashboard.LOG_TAIL_BYTES + 1))
        self.assertEqual(len(self.tail(log)["content"]), dashboard.LOG_TAIL_BYTES)

    def test_listing_and_tail_use_the_same_directory_and_file_rules(self):
        sibling = self.home / "tmp-other"
        sibling.mkdir()
        outside = sibling / "other.log"
        outside.write_text("outside")
        nested = self.temp / "nested"
        nested.mkdir()
        (nested / "nested.log").touch()
        (self.temp / "linked.log").symlink_to(outside)
        os.link(outside, self.temp / "hardlink.log")
        os.mkfifo(self.temp / "pipe.log")
        (self.logs / "dir.log").mkdir()
        (self.logs / "service.txt").touch()
        (self.logs / ".hidden.log").touch()
        self.assertEqual(self.get("/api/logs"), [])
        for path in (outside, self.temp / ".." / "tmp-other" / outside.name,
                     nested / "nested.log", self.temp / "linked.log", self.temp / "hardlink.log",
                     self.temp / "pipe.log", self.logs / "dir.log", self.logs / "service.txt",
                     self.logs / ".hidden.log", self.logs / "invalid\x00.log"):
            with self.subTest(path=path):
                self.assertEqual(self.tail(path, 403), {"error": "access denied"})

    def test_missing_rotated_and_foreign_logs(self):
        self.get("/api/logs/tail", 400)
        log = self.logs / "service.log"
        log.touch()
        self.assertEqual(len(self.get("/api/logs")), 1)
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self.assertEqual(self.get("/api/logs"), [])
            self.tail(log, 403)
        log.unlink()
        self.tail(log, 404)
        log.symlink_to(self.services)
        self.tail(log, 403)

    def test_local_host_only(self):
        self.get("/api/logs", 403, headers={"Host": "example.invalid"})
        self.get("/api/logs", headers={"Host": f"localhost:{self.server.server_port}"})

    def test_service_status(self):
        self.services.write_text(json.dumps([
            {"name": "up"}, {"name": "down"}, {"name": "off", "enabled": False}, {"name": "loop"},
        ]))
        (self.home / "pids/up.pid").write_text(str(os.getpid()))
        (self.home / "state/up.json").write_text(json.dumps({"started_at": int(time.time()) - 10}))
        (self.home / "state/loop.json").write_text('{"crash_loop": true, "restart_count": 6}')
        (self.home / "pids/down.pid").write_text("invalid")
        (self.logs / "up.log").touch()
        services = self.get("/api/services")
        self.assertEqual([s["status"] for s in services], ["running", "stopped", "disabled", "crash-loop"])
        self.assertTrue(services[0]["has_log"])
        self.assertGreaterEqual(services[0]["uptime"], 10)
        self.assertEqual(services[-1]["restart_count"], 6)

    def test_tasks_filter(self):
        tasks = {"tasks": [{"id": 1, "status": "completed"}]}
        with patch.object(dashboard, "get_ats_tasks", return_value=tasks) as fetch:
            self.get("/api/tasks?limit=abc", 400)
            self.assertEqual(self.get("/api/tasks?status=completed&limit=5"), tasks)
            fetch.assert_called_once_with(limit=5, status="completed")


if __name__ == "__main__":
    unittest.main()

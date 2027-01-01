"""Unit tests for serve.py (no browser needed).

    py -m unittest discover -s tests -v      (from the project folder)

Every test uses a temporary APPDATA, so real HoMo CFD / CFD-Tool settings
are never read or written.
"""

import http.client
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import cluster  # noqa: E402
import fixture  # noqa: E402
from test_cluster import FakeWinScp  # noqa: E402

spec = importlib.util.spec_from_file_location("serve", HERE.parent / "serve.py")
serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serve)


class ServeTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="homo-cfd-serve-"))
        self.saved_appdata = os.environ.get("APPDATA")
        os.environ["APPDATA"] = str(self.temp / "appdata")
        self.working_dir = fixture.build(self.temp)

    def tearDown(self):
        if self.saved_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self.saved_appdata
        shutil.rmtree(self.temp, ignore_errors=True)

    def write_cfd_tool_setting(self, value):
        folder = self.temp / "appdata" / "CFD-Tool" / "resources"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "workingDir").write_text(value + "\n", encoding="utf-8")


class WorkingDirectoryTests(ServeTestCase):
    def test_nothing_configured(self):
        self.assertEqual(serve.find_working_dir(None), (None, None))

    def test_cfd_tool_setting_is_used(self):
        self.write_cfd_tool_setting(str(self.working_dir))
        path, source = serve.find_working_dir(None)
        self.assertEqual((path, source), (self.working_dir.absolute(), "CFD-Tool"))
        self.assertEqual(serve.results_folder(path), self.working_dir.absolute() / "finished")

    def test_homo_setting_beats_cfd_tool(self):
        self.write_cfd_tool_setting(str(self.working_dir))
        other = self.working_dir / "finished" / "caseA"
        serve.write_settings({"workingDir": str(other)})
        self.assertEqual(serve.find_working_dir(None), (other.absolute(), "HoMo CFD settings"))

    def test_command_line_beats_saved_settings(self):
        serve.write_settings({"workingDir": str(self.working_dir)})
        other = self.working_dir / "finished"
        self.assertEqual(serve.find_working_dir(str(other)), (other.absolute(), "command line"))

    def test_missing_command_line_folder_stops(self):
        with self.assertRaises(SystemExit):
            serve.find_working_dir(str(self.temp / "missing"))

    def test_stale_saved_setting_falls_through(self):
        serve.write_settings({"workingDir": str(self.temp / "moved-away")})
        self.write_cfd_tool_setting(str(self.working_dir))
        self.assertEqual(serve.find_working_dir(None)[1], "CFD-Tool")

    def test_folder_without_finished_is_the_results_folder(self):
        case = self.working_dir / "finished" / "caseA"
        self.assertEqual(serve.results_folder(case), case)


class ApiTests(ServeTestCase):
    def setUp(self):
        super().setUp()
        serve.Handler.working_dir.set(self.working_dir, "test")
        quiet = type("QuietHandler", (serve.Handler,), {"log_message": lambda *args: None})
        self.server = serve.Server(("127.0.0.1", 0), quiet)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        serve.Handler.working_dir.set(None, None)
        super().tearDown()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    def test_config_reports_finished_folder(self):
        status, data = self.request("GET", "/api/config")
        config = json.loads(data)
        self.assertEqual(status, 200)
        self.assertEqual(config["resultsRoot"], "finished")
        self.assertEqual(config["source"], "test")

    def test_list_and_tree(self):
        status, data = self.request("GET", "/api/list?path=")
        self.assertEqual((status, [entry["name"] for entry in json.loads(data)]), (200, ["caseA", "caseB"]))
        status, data = self.request("GET", "/api/tree?path=caseA")
        tree = json.loads(data)
        self.assertIn("Cp_x-Section", tree["d"])
        self.assertEqual(len(tree["d"]["Cp_x-Section"]["f"]), 12)

    def test_results_tree_opens_from_the_saved_copy(self):
        saved = self.temp / "tree-cache.json"
        serve.Handler.tree_cache = serve.TreeCache(saved)
        self.addCleanup(setattr, serve.Handler, "tree_cache", serve.TreeCache())
        status, data = self.request("GET", "/api/tree?path=&cached=1")
        first = json.loads(data)
        self.assertEqual((status, first["cached"], sorted(first["tree"]["d"])), (200, False, ["caseA", "caseB"]))
        self.assertTrue(saved.exists(), "the first scan saves the copy")
        new_case = self.working_dir / "finished" / "caseC"
        new_case.mkdir()
        serve.Handler.tree_cache = serve.TreeCache(saved)  # a new start: only the copy on disk is known
        status, data = self.request("GET", "/api/tree?path=&cached=1")
        answer = json.loads(data)
        self.assertEqual((answer["cached"], sorted(answer["tree"]["d"])), (True, ["caseA", "caseB"]), "the saved copy, at once")
        status, data = self.request("GET", "/api/tree?path=")
        self.assertEqual(sorted(json.loads(data)["d"]), ["caseA", "caseB", "caseC"], "a plain request scans the disk")
        status, data = self.request("GET", "/api/tree?path=&cached=1")
        self.assertIn("caseC", json.loads(data)["tree"]["d"], "the scan updated the copy")
        status, data = self.request("GET", "/api/tree?path=caseA&cached=1")
        self.assertFalse(json.loads(data)["cached"], "subfolders are always scanned")

    def test_saved_tree_of_another_results_folder_is_ignored(self):
        saved = self.temp / "tree-cache.json"
        saved.write_text(json.dumps({"root": "D:\\elsewhere", "tree": {"d": {"old": {"d": {}, "f": []}}, "f": []}}), encoding="utf-8")
        serve.Handler.tree_cache = serve.TreeCache(saved)
        self.addCleanup(setattr, serve.Handler, "tree_cache", serve.TreeCache())
        status, data = self.request("GET", "/api/tree?path=&cached=1")
        answer = json.loads(data)
        self.assertEqual((answer["cached"], sorted(answer["tree"]["d"])), (False, ["caseA", "caseB"]))

    def test_file_and_conditional_get(self):
        status, data = self.request("GET", "/api/file?path=caseA/plots/Coefficients_49.csv")
        self.assertEqual(status, 200)
        self.assertTrue(data.startswith(b'"Iteration"'))
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/api/file?path=caseA/plots/Coefficients_49.csv")
        modified = connection.getresponse().getheader("Last-Modified")
        connection.close()
        status, _ = self.request("GET", "/api/file?path=caseA/plots/Coefficients_49.csv", headers={"If-Modified-Since": modified})
        self.assertEqual(status, 304)

    def test_residuals_from_the_solver_log(self):
        status, data = self.request("GET", "/api/residuals?path=caseA")
        answer = json.loads(data)
        self.assertEqual(status, 200)
        self.assertEqual(answer["names"], ["Continuity", "X-momentum", "Y-momentum", "Z-momentum", "Tke", "Sdr"], "up to the first monitor")
        self.assertEqual(answer["iterations"], list(range(1, 31)))
        self.assertAlmostEqual(answer["values"][14][5], fixture.solver_residual(15, 5), delta=1e-12)
        self.assertNotIn(b"LICENCE", data)
        self.assertEqual(answer["monitors"]["names"], ["CzA", "CxA"], "the totals, not CzA Front or CzA Frontwing")
        self.assertEqual(answer["monitors"]["values"][29], [fixture.solver_cza(30), -1.25])
        status, data = self.request("GET", "/api/residuals?path=caseA/plots")
        self.assertEqual((status, json.loads(data)["iterations"]), (200, []), "no job log: no residuals")
        status, _ = self.request("GET", "/api/residuals?path=../")
        self.assertEqual(status, 400)

    def test_residuals_of_a_continued_run(self):
        folder = self.temp / "continued"
        folder.mkdir()
        header = f"{'Iteration':>14}{'Continuity':>15}{'Tke':>15}{'CzA':>15}"
        (folder / "run.o1").write_text(f"{header}\n{1:>14}{1.0:>15}{1.0:>15}{-3.0:>15}\n{2:>14}{0.5:>15}{0.5:>15}{-3.0:>15}\n", encoding="utf-8")
        later = folder / "run.o2"
        later.write_text(f"{header}\n{2:>14}{0.4:>15}{0.4:>15}{-3.1:>15}\n{3:>14}{0.2:>15}{0.2:>15}{-3.1:>15}\n", encoding="utf-8")
        os.utime(later, (time.time() + 60, time.time() + 60))
        (folder / "mesh.o0").write_text("Iteration 1 of the mesher\n", encoding="utf-8")
        result = serve.solver_residuals(folder)
        self.assertEqual(result["names"], ["Continuity", "Tke"])
        self.assertEqual(result["iterations"], [1, 2, 3])
        self.assertEqual(result["values"], [[1.0, 1.0], [0.4, 0.4], [0.2, 0.2]], "the later log wins")

    def test_paths_outside_results_are_rejected(self):
        for path in ("../serve.py", "caseA/../../serve.py", "..%2Fserve.py", "%2E%2E/serve.py",
                     "C:/Windows/win.ini", "caseA\\..\\..\\serve.py", ".git", "caseA/.hidden"):
            with self.subTest(path=path):
                status, _ = self.request("GET", f"/api/file?path={path}")
                self.assertEqual(status, 400)

    def test_foreign_host_is_rejected(self):
        status, _ = self.request("GET", "/api/list?path=", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)
        status, _ = self.request("GET", "/api/config", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)

    def test_set_working_dir(self):
        other = self.working_dir / "finished"
        body = json.dumps({"path": str(other)})
        status, data = self.request("POST", "/api/working-dir", body, {"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["workingDir"], str(other.absolute()))
        self.assertEqual(serve.read_settings()["workingDir"], str(other.absolute()))

    def test_set_working_dir_validation(self):
        cases = [
            (json.dumps({"path": str(self.temp / "missing")}), {"Content-Type": "application/json"}, 400),
            (json.dumps({"path": "relative/folder"}), {"Content-Type": "application/json"}, 400),
            ("path=C:/", {"Content-Type": "application/x-www-form-urlencoded"}, 415),
            ("not json", {"Content-Type": "application/json"}, 400),
        ]
        for body, headers, expected in cases:
            with self.subTest(body=body):
                status, _ = self.request("POST", "/api/working-dir", body, headers)
                self.assertEqual(status, expected)
        self.assertNotIn("workingDir", serve.read_settings())

    def test_app_page_is_served(self):
        status, data = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"server-fs.js", data)


class OpenAppTests(unittest.TestCase):
    """--app: an Edge/Chrome app window (no tabs or address bar); a browser tab without either."""

    def setUp(self):
        self.started, self.tabs = [], []
        patches = [
            mock.patch.object(serve.subprocess, "Popen", side_effect=lambda command: self.started.append(command)),
            mock.patch.object(serve.webbrowser, "open", side_effect=lambda url: self.tabs.append(url)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_app_window_in_the_first_browser_found(self):
        chrome = os.path.expandvars(serve.APP_BROWSERS[2])
        with mock.patch.object(serve.os.path, "isfile", side_effect=lambda path: path == chrome):
            serve.open_app("http://127.0.0.1:5173", window=True)
        self.assertEqual((self.started, self.tabs), ([[chrome, "--app=http://127.0.0.1:5173/index.html"]], []),
                         "/index.html: its own taskbar button, not shared with HoMo LTS at 127.0.0.1:5174/")

    def test_tab_without_edge_or_chrome_or_without_app(self):
        with mock.patch.object(serve.os.path, "isfile", return_value=False):
            serve.open_app("http://127.0.0.1:5173", window=True)
        serve.open_app("http://127.0.0.1:5173")
        self.assertEqual((self.started, self.tabs), ([], ["http://127.0.0.1:5173"] * 2))


class BackgroundTests(ApiTests):
    """Without a console HoMo CFD stops itself when idle, or with Quit; never during a transfer."""

    def tearDown(self):
        serve.Handler.downloads.clear()
        super().tearDown()

    def test_idle_rule(self):
        minute = 60
        self.assertFalse(serve.should_stop(0, 29 * minute, busy=False))
        self.assertTrue(serve.should_stop(0, 31 * minute, busy=False))
        self.assertFalse(serve.should_stop(0, 300 * minute, busy=True), "never while a download or upload runs")

    def test_open_windows_keep_it_alive(self):
        serve.Handler.last_seen = 0
        status, data = self.request("GET", "/api/alive")
        self.assertEqual((status, json.loads(data)), (200, {"ok": True}))
        self.assertGreater(serve.Handler.last_seen, 0)

    def test_quit(self):
        stopped = []
        original = serve.Handler.stop_server
        serve.Handler.stop_server = lambda handler: stopped.append(True)
        try:
            download = type("Running", (), {"state": "running"})()
            serve.Handler.downloads["caseC"] = download
            status, data = self.request("POST", "/api/quit", "{}", {"Content-Type": "application/json"})
            self.assertEqual(status, 409)
            self.assertIn("still running", json.loads(data)["error"])
            self.assertEqual(stopped, [])
            download.state = "done"
            status, data = self.request("POST", "/api/quit", "{}", {"Content-Type": "application/json"})
            self.assertEqual((status, json.loads(data), stopped), (200, {"ok": True}, [True]))
        finally:
            serve.Handler.stop_server = original


class ClusterApiTests(ApiTests):
    """/api/cluster with a fake WinSCP: the real sessions and Fritz are never used."""

    def setUp(self):
        super().setUp()
        self.saved_winscp = serve.Handler.winscp
        self.fake = FakeWinScp(0, "Session started.\n/home/vault/g/u/Pipeline\n", sessions=["Fritz", "Other"])
        serve.Handler.winscp = self.fake

    def tearDown(self):
        serve.Handler.download_queue.clear()
        for download in serve.Handler.downloads.values():
            download.cancel()
        serve.Handler.downloads.clear()
        serve.Handler.remote_cases = set()
        serve.Handler.remote_info = {}
        serve.Handler.submitted.clear()
        serve.Handler.submitted_at.clear()
        serve.Handler.creating.clear()
        serve.Handler.winscp = self.saved_winscp
        super().tearDown()

    def post(self, path, value, content_type="application/json"):
        status, data = self.request("POST", path, json.dumps(value), {"Content-Type": content_type})
        return status, json.loads(data) if data.startswith(b"{") else data

    def test_settings_start_empty(self):
        status, data = self.request("GET", "/api/cluster")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"winscp": str(Path("C:/fake/WinSCP.com")), "sessions": ["Fritz", "Other"],
                                            "sessionHosts": {},
                                            "pageant": {"found": True, "running": False}, "session": "", "remoteFolder": "",
                                            "submitSession": "", "templateFolder": "SCRIPT_FABSI"})

    def test_save_keeps_working_dir(self):
        serve.write_settings({"workingDir": str(self.working_dir)})
        status, data = self.post("/api/cluster", {"session": "Fritz", "remoteFolder": "/home/vault/g/u/Pipeline"})
        self.assertEqual((status, data["session"], data["remoteFolder"]), (200, "Fritz", "/home/vault/g/u/Pipeline"))
        saved = serve.read_settings()
        self.assertEqual(saved["cluster"], {"session": "Fritz", "remoteFolder": "/home/vault/g/u/Pipeline",
                                            "submitSession": "", "templateFolder": "SCRIPT_FABSI"})
        self.assertEqual(saved["workingDir"], str(self.working_dir))

    def test_invalid_input_is_rejected(self):
        for body in ({"session": ""}, {"session": 'a"b'}, {"session": "Fritz", "remoteFolder": "Pipeline"}):
            with self.subTest(body=body):
                self.assertEqual(self.post("/api/cluster", body)[0], 400)
                self.assertEqual(self.post("/api/cluster/test", body)[0], 400)
        self.assertEqual(self.post("/api/cluster/test", {"session": "Fritz"}, "text/plain")[0], 415)
        self.assertEqual(self.fake.scripts, [])
        self.assertNotIn("cluster", serve.read_settings())

    def test_connection_test(self):
        status, data = self.post("/api/cluster/test", {"session": "Fritz", "remoteFolder": "/home/vault/g/u/Pipeline"})
        self.assertEqual((status, data["ok"], data["remoteFolder"]), (200, True, "/home/vault/g/u/Pipeline"))
        self.assertIn(cluster.open_command("Fritz"), self.fake.scripts[0])
        self.assertNotIn("cluster", serve.read_settings(), "testing does not save")

    def test_unlock_key_with_pageant(self):
        status, data = self.post("/api/cluster/pageant", {"session": "Fritz"})
        self.assertEqual((status, data), (200, {"started": True}))
        self.assertEqual(self.fake.pageant_keys, [Path("C:/keys/fritz.ppk")])
        status, data = self.post("/api/cluster/pageant", {"session": "Other"})
        self.assertEqual(status, 400)
        self.assertIn("no private key file", data["error"])
        self.assertEqual(self.post("/api/cluster/pageant", {"session": ""})[0], 400)
        self.assertEqual(len(self.fake.pageant_keys), 1)
        status, data = self.request("GET", "/api/cluster")
        self.assertTrue(json.loads(data)["pageant"]["running"])

    def test_without_winscp(self):
        self.fake.installed = False
        status, data = self.post("/api/cluster/test", {"session": "Fritz"})
        self.assertEqual((status, data["ok"]), (200, False))
        self.assertIn("not installed", data["error"])
        self.assertEqual(self.fake.scripts, [])

    def test_foreign_host_is_rejected(self):
        status, _ = self.request("GET", "/api/cluster", headers={"Host": "evil.example"})
        self.assertEqual(status, 403)

    def save_cluster(self):
        serve.write_settings({"cluster": {"session": "Fritz", "remoteFolder": "/home/vault/g/u"}})

    def wait_for_download(self, case):
        for _ in range(200):
            status, data = self.request("GET", "/api/cluster/downloads")
            state = json.loads(data).get(case, {}).get("state")
            if state not in ("running", "queued"):
                return state
            threading.Event().wait(0.05)
        return "running"

    def test_cases_need_saved_settings(self):
        self.assertEqual(self.post("/api/cluster/cases", {})[0], 400)
        self.assertEqual(self.fake.scripts, [])

    def test_cases_with_local_state(self):
        self.save_cluster()
        (self.working_dir / "inProgress" / "caseD").mkdir(parents=True)
        status, data = self.post("/api/cluster/cases", {})
        self.assertEqual((status, data["ok"], data["canDownload"]), (200, True, True))
        by_name = {case["name"]: case for case in data["cases"]}
        self.assertEqual((by_name["caseA"]["state"], by_name["caseA"]["local"]), ("ready", "finished"))
        self.assertEqual((by_name["caseC"]["state"], by_name["caseC"]["local"]), ("ready", None))
        self.assertEqual(by_name["caseD"]["local"], "partial")
        self.assertTrue(by_name["caseE"]["stale"])
        self.assertFalse(by_name["bad/name"]["downloadable"])
        self.assertEqual(by_name["caseC"]["results"]["values"][1], "-5.0")
        self.assertIsNone(by_name["caseD"]["results"], "no data row yet")

    def test_download_moves_case_to_finished(self):
        self.save_cluster()
        self.post("/api/cluster/cases", {})
        status, data = self.post("/api/cluster/download", {"case": "caseC"})
        self.assertEqual((status, data["state"], data["includeSim"]), (200, "running", False))
        self.assertEqual(self.wait_for_download("caseC"), "done")
        self.assertTrue((self.working_dir / "finished" / "caseC" / "plots" / "Coefficients_49.csv").is_file())
        self.assertFalse((self.working_dir / "inProgress" / "caseC").exists())
        sync = next(line for line in self.fake.scripts[-1] if line.startswith("synchronize"))
        self.assertIn(str(self.working_dir / "inProgress" / "caseC"), sync)
        self.assertIn('"/home/vault/g/u/caseC"', sync)

    def test_deleted_download_no_longer_shows_downloaded(self):
        self.save_cluster()
        self.post("/api/cluster/cases", {})
        self.post("/api/cluster/download", {"case": "caseC"})
        self.assertEqual(self.wait_for_download("caseC"), "done")
        shutil.rmtree(self.working_dir / "finished" / "caseC")
        status, data = self.request("GET", "/api/cluster/downloads")
        self.assertNotIn("caseC", json.loads(data), "the poll forgets it")
        caseC = next(case for case in self.post("/api/cluster/cases", {})[1]["cases"] if case["name"] == "caseC")
        self.assertEqual((caseC["local"], caseC["download"]), (None, None), "the list offers it for download again")

    def test_download_checks(self):
        self.save_cluster()
        self.assertEqual(self.post("/api/cluster/download", {"case": "caseC"})[0], 400, "list first")
        self.post("/api/cluster/cases", {})
        for body, expected in (({"case": "../caseC"}, 400), ({"case": "notOnFritz"}, 400), ({"case": "caseA"}, 409)):
            with self.subTest(body=body):
                self.assertEqual(self.post("/api/cluster/download", body)[0], expected)
        self.fake.hold = True
        self.assertEqual(self.post("/api/cluster/download", {"case": "caseC"})[0], 200)
        status, data = self.post("/api/cluster/download", {"case": "caseD"})
        self.assertEqual((status, data["state"], data["position"]), (200, "queued", 1), "one at a time: the second one waits")
        status, data = self.post("/api/cluster/download/cancel", {"case": "caseC"})
        self.assertEqual(status, 200)
        self.assertEqual(self.wait_for_download("caseC"), "cancelled")
        self.assertEqual(serve.Handler.downloads["caseD"].state, "cancelled", "cancelling the running one empties the queue")
        self.assertTrue((self.working_dir / "inProgress" / "caseC").exists())
        self.assertEqual(self.post("/api/cluster/download/cancel", {"case": "caseC"})[0], 400)

    def test_queue_uses_the_handler_class_winscp(self):
        """The queue starts downloads with the WinSCP of the server's handler class (a subclass can bring
        its own, as the browser tests do), never with serve.Handler's."""
        class Refuse:
            def __getattr__(self, name):
                raise AssertionError("serve.Handler's WinSCP was used")

        handler = self.server.RequestHandlerClass
        handler.winscp = self.fake
        self.addCleanup(delattr, handler, "winscp")
        serve.Handler.winscp = Refuse()  # tearDown puts the saved one back
        self.save_cluster()
        self.post("/api/cluster/cases", {})
        self.assertEqual(self.post("/api/cluster/download", {"case": "caseC"})[0], 200)
        self.assertEqual(self.wait_for_download("caseC"), "done")

    def test_download_queue(self):
        self.save_cluster()
        self.post("/api/cluster/cases", {})
        self.assertEqual(self.post("/api/cluster/download", {"cases": ["caseC", "caseA"]})[0], 409, "caseA is in finished: nothing queued")
        self.assertEqual(self.post("/api/cluster/download", {"cases": []})[0], 400)
        self.assertNotIn("caseC", serve.Handler.downloads)
        self.fake.hold = True
        status, data = self.post("/api/cluster/download", {"cases": ["caseC", "caseE", "caseC"], "includeSim": True})
        self.assertEqual(status, 200)
        self.assertEqual([(info["case"], info["state"], info.get("position")) for info in data["downloads"]],
                         [("caseC", "running", None), ("caseE", "queued", 1)], "duplicates dropped, in order")
        self.assertEqual(self.post("/api/cluster/download", {"case": "caseD"})[1]["position"], 2)
        status, data = self.post("/api/cluster/download/cancel", {"case": "caseE"})
        self.assertEqual((status, data["state"], data["message"]), (200, "cancelled", "Removed from the queue."))
        downloads = json.loads(self.request("GET", "/api/cluster/downloads")[1])
        self.assertEqual((downloads["caseD"]["position"], downloads["caseD"]["queued"]), (1, 1))
        cases = {case["name"]: case for case in self.post("/api/cluster/cases", {})[1]["cases"]}
        self.assertEqual(cases["caseD"]["download"]["position"], 1, "the case list shows the place in the queue too")
        self.fake.hold = False
        self.fake.release.set()  # caseC stops with an error; the queue still goes on
        self.assertEqual(self.wait_for_download("caseC"), "failed")
        self.assertEqual(self.wait_for_download("caseD"), "done")
        synced = [re.search(r'"/home/vault/g/u/(\w+)"', next(line for line in script if line.startswith("synchronize"))).group(1)
                  for script in self.fake.scripts if any(line.startswith("synchronize") for line in script)]
        self.assertEqual(synced, ["caseC", "caseD"], "one after another, the removed case left out")
        self.assertFalse(serve.Handler.busy())

    def save_with_jobs(self):
        serve.write_settings({"cluster": {"session": "Fritz", "remoteFolder": "/home/vault/g/u",
                                          "submitSession": "Other", "templateFolder": "SCRIPT_FABSI"}})

    def test_job_session_test_and_live_jobs(self):
        status, data = self.post("/api/cluster/test", {"session": "Fritz", "submitSession": "Other"})
        self.assertEqual((data["ok"], data["submit"]), (True, {"ok": True, "version": "slurm 25.11.8"}))
        self.save_with_jobs()
        status, data = self.post("/api/cluster/cases", {})
        by_name = {case["name"]: case for case in data["cases"]}
        self.assertTrue(data["canSubmit"] and data["jobsChecked"])
        self.assertEqual(by_name["caseD"]["jobs"][0]["state"], "RUNNING")
        self.assertEqual(by_name["caseF"]["state"], "prepared")

    def test_settings_file_from_template(self):
        self.save_with_jobs()
        status, data = self.post("/api/cluster/settings-file", {})
        self.assertEqual((status, data["source"]), (200, "SCRIPT_FABSI"))
        self.assertEqual(data["settings"], [["Vehicle State/Velocity", "40.0"], ["Run Settings/Mesh Nodes", "2"]])
        self.assertEqual(self.post("/api/cluster/settings-file", {"source": "notListed"})[0], 400)

    def wait_for_task(self, case):
        for _ in range(200):
            state = json.loads(self.request("GET", "/api/cluster/new-case")[1]).get(case, {}).get("state")
            if state != "running":
                return state
            threading.Event().wait(0.05)
        return "running"

    def test_new_case_and_start(self):
        self.save_with_jobs()
        sim = self.temp / "base.sim"
        sim.write_bytes(b"sim")
        self.post("/api/cluster/cases", {})
        settings = [["Vehicle State/Velocity", "60.0"]]
        for body, expected in (({"name": "caseA", "settings": settings, "simPath": str(sim)}, 409),
                               ({"name": "new1", "settings": settings, "simPath": str(self.temp / "missing.sim")}, 400),
                               ({"name": "new1", "settings": settings, "simPath": "relative.sim"}, 400),
                               ({"name": "../x", "settings": settings, "simPath": str(sim)}, 400),
                               ({"name": "new1", "settings": [["a", "x\ny"]], "simPath": str(sim)}, 400)):
            with self.subTest(body=body):
                self.assertEqual(self.post("/api/cluster/new-case", body)[0], expected)
        status, data = self.post("/api/cluster/new-case", {"name": "new1", "settings": settings, "simPath": str(sim)})
        self.assertEqual((status, data["state"]), (200, "running"))
        self.assertEqual(self.wait_for_task("new1"), "done")
        self.assertEqual(self.fake.uploads[-1], [(["mesh.sh"], "new1/"), ("Vehicle State/Velocity : 60.0\n", "new1/Settings"),
                                                 (str(sim), "new1/")])
        # CAD files go into the new folder with the .sim; unusable ones stop the request before anything runs.
        frontwing, rearwing = self.temp / "frontwing_v3.stl", self.temp / "RW_V4.step"
        frontwing.write_bytes(b"solid")
        rearwing.write_bytes(b"ISO-10303")
        runs = len(self.fake.scripts)
        for cad, message in (([str(self.temp / "missing.stl")], "was not found"), ([str(sim)], "is not a CAD file")):
            status, data = self.post("/api/cluster/new-case", {"name": "new2", "settings": settings, "simPath": str(sim), "cadPaths": cad})
            self.assertEqual(status, 400)
            self.assertIn(message, data["error"])
        self.assertEqual(len(self.fake.scripts), runs, "nothing ran on Fritz")
        status, data = self.post("/api/cluster/new-case", {"name": "new2", "settings": settings, "simPath": str(sim),
                                                           "cadPaths": [str(frontwing), str(rearwing)]})
        self.assertEqual((status, self.wait_for_task("new2")), (200, "done"))
        self.assertEqual(self.fake.uploads[-1][2:], [(str(sim), "new2/"), (str(frontwing), "new2/"), (str(rearwing), "new2/")])
        # Start: only prepared cases from the last list, and only once.
        self.assertEqual(self.post("/api/cluster/submit", {"case": "caseD"})[0], 409)
        self.assertEqual(self.post("/api/cluster/submit", {"case": "notListed"})[0], 400)
        status, data = self.post("/api/cluster/submit", {"case": "caseF"})
        self.assertEqual((status, data), (200, {"ok": True, "jobId": "4242"}))
        self.assertIn(cluster.open_command("Other"), self.fake.scripts[-1], "started with the job session")
        self.assertEqual(self.post("/api/cluster/submit", {"case": "caseF"})[0], 409)
        # A queue read that began before the submission keeps it; one begun after it, without the job, lets it go.
        serve.Handler.submitted_at["caseF"] = time.time() + 3600
        caseF = lambda: next(case for case in self.post("/api/cluster/cases", {})[1]["cases"] if case["name"] == "caseF")
        self.assertEqual(caseF()["submittedJob"], "4242")
        self.fake.jobs_output = "\n".join(line for line in self.fake.jobs_output.splitlines() if "4242|" not in line)
        serve.Handler.submitted_at["caseF"] = 0
        self.assertIsNone(caseF()["submittedJob"], "the job left the queue")
        self.assertEqual(self.post("/api/cluster/submit", {"case": "caseF"})[0], 200, "a still prepared case can start again")

    def test_submit_needs_job_session(self):
        self.save_cluster()
        self.post("/api/cluster/cases", {})
        self.assertEqual(self.post("/api/cluster/submit", {"case": "caseF"})[0], 400)

    def test_working_dir_without_finished_cannot_download(self):
        self.save_cluster()
        serve.Handler.working_dir.set(self.working_dir / "finished", "test")
        status, data = self.post("/api/cluster/cases", {})
        self.assertFalse(data["canDownload"])
        self.assertEqual(self.post("/api/cluster/download", {"case": "caseC"})[0], 400)


if __name__ == "__main__":
    unittest.main()

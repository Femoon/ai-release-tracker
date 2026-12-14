import io
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import main
from core.atomic import atomic_write
from core.notify.telegram import _publish_with_summary
from core.state import failure_alert
from core.translate.llm import _model_slot
from core.utils import github, http
from products.openclaw import source


def response(status, content=b"", etag=None):
    result = requests.Response()
    result.status_code = status
    result._content = content
    result.encoding = "utf-8"
    if etag:
        result.headers["ETag"] = etag
    return result


class GithubCacheTests(unittest.TestCase):
    def setUp(self):
        github.clear_memory_cache()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(github, "CACHE_DIR", self.root))
        self.enterContext(patch.dict(os.environ, _TRACKER_RUN_DIR=str(self.root)))
        self.get = self.enterContext(patch.object(requests, "get"))
        self.url = "https://api.github.com/repos/example/tool/releases"

    def tearDown(self):
        github.clear_memory_cache()

    def test_only_matching_validator_reuses_body(self):
        self.get.side_effect = [
            response(200, '["中文"]'.encode(), 'W/"1"'), response(304),
            response(200, b'["edited"]', '"2"'), response(304),
        ]
        headers = {"Authorization": "Bearer secret"}
        for expected in ("中文", "中文", "edited", "edited"):
            r = github.github_get(self.url, headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), [expected])
        self.assertNotIn("If-None-Match", headers)
        self.assertEqual(self.get.call_args_list[1].kwargs["headers"]["If-None-Match"], 'W/"1"')
        self.assertEqual(self.get.call_args.kwargs["headers"]["If-None-Match"], '"2"')
        self.assertNotIn(b"secret", next(self.root.iterdir()).read_bytes())

    def test_isolate_credentials_pages_and_corrupt_entries(self):
        self.get.return_value = response(200, b"body", '"1"')
        for page, key in [(1, "a"), (2, "a"), (2, "b")]:
            github.github_get(self.url, params={"page": page}, headers={"Authorization": key})
            self.assertNotIn("If-None-Match", self.get.call_args.kwargs["headers"])
        for file in self.root.iterdir():
            file.write_bytes(b"truncated")
        github.github_get(self.url, params={"page": 2}, headers={"Authorization": "b"})
        self.assertNotIn("If-None-Match", self.get.call_args.kwargs["headers"])

    def test_errors_never_serve_stale_body(self):
        self.get.side_effect = [response(304), response(200, b"old", '"v"'),
                                response(503), requests.Timeout(), response(404)]
        with self.assertRaises(requests.RequestException):
            github.github_get(self.url)
        github.github_get(self.url)
        self.assertEqual(github.github_get(self.url).status_code, 503)
        with self.assertRaises(requests.Timeout):
            github.github_get(self.url)
        self.assertEqual(github.github_get(self.url).status_code, 404)

    def test_split_changelog_checked_even_on_unchanged_release(self):
        release = b'{"tag_name":"v2026.9.1","published_at":"today","body":"<!-- openclaw-release-publication:docs-v1 -->"}'
        self.get.side_effect = [response(200, release, '"release"'), response(200, b"First", '"a"'),
                                response(304), response(200, b"Changed", '"b"')]
        self.assertIn("First", source.fetch_release_changelog())
        self.assertIn("Changed", source.fetch_release_changelog())
        self.assertEqual(self.get.call_args.kwargs["headers"]["If-None-Match"], '"a"')

    def test_cache_failure_does_not_block_fresh_response(self):
        self.get.return_value = response(200, b"fresh", '"v"')
        with patch.object(github, "atomic_write", side_effect=OSError()):
            self.assertEqual(github.github_get(self.url).content, b"fresh")

    def test_cache_size_bound_does_not_delete_unrelated_files(self):
        keep = self.root / "unrelated"
        keep.write_text("keep")
        self.get.return_value = response(200, b"a" * 100, '"v"')
        with patch.object(github, "MAX_CACHE_BYTES", 250):
            for page in range(4):
                github.github_get(self.url, params={"page": page})
        self.assertEqual(keep.read_text(), "keep")
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_no_store_and_no_etag(self):
        r = response(200, b"ok", '"v"')
        r.headers["Cache-Control"] = "private, no-store"
        self.get.side_effect = [r, response(200, b"ok")]
        github.github_get(self.url)
        github.github_get(self.url)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_memory_cache_serves_304_without_rereading_disk(self):
        self.get.side_effect = [response(200, b'["cached"]', '"v1"'), response(304)]
        first = github.github_get(self.url)
        self.assertEqual(first.json(), ["cached"])
        with patch.object(Path, "read_bytes", side_effect=AssertionError("should hit memory cache")):
            second = github.github_get(self.url)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), ["cached"])

    def test_prefer_last_modified_sends_if_modified_since_only(self):
        first_resp = response(200, b'{"tag_name":"rust-v0.177.4"}', 'W/"churn"')
        first_resp.headers["Last-Modified"] = "Sat, 12 Dec 2026 22:01:05 GMT"
        self.get.side_effect = [first_resp, response(304)]
        github.github_get(self.url, prefer_last_modified=True)
        second = github.github_get(self.url, prefer_last_modified=True)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["tag_name"], "rust-v0.177.4")
        sent_headers = self.get.call_args.kwargs["headers"]
        self.assertEqual(sent_headers["If-Modified-Since"], "Sat, 12 Dec 2026 22:01:05 GMT")
        self.assertNotIn("If-None-Match", sent_headers)


class HttpPoolAndLazyImportTests(unittest.TestCase):
    def test_shared_pool_reuses_adapter_across_threads(self):
        http.reset_sessions()
        adapters = []
        def worker():
            session = http.get_session()
            adapters.append(session.get_adapter("https://api.github.com"))

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(adapters), 3)
        self.assertIs(adapters[0], adapters[1])
        self.assertIs(adapters[1], adapters[2])

    def test_http_get_uses_pooled_session_when_unpatched(self):
        fake_session = Mock()
        fake_session.get.return_value = response(200, b"ok")
        with patch.object(http, "get_session", return_value=fake_session):
            res = http.http_get("https://example.invalid/test", timeout=5)
        self.assertEqual(res.status_code, 200)
        fake_session.get.assert_called_once_with("https://example.invalid/test", timeout=5)

    def test_importing_checkers_does_not_load_heavy_dependencies(self):
        code = (
            "import sys\n"
            "import main, products.claude_code.checker, products.codex.checker, "
            "products.openclaw.checker, products.hermes.checker\n"
            "forbidden = ['openai', 'markdown_it', 'core.translate', 'core.translate.llm', "
            "'core.translate.policy', 'core.notify.telegram', 'core.notify.telegraph']\n"
            "loaded = [m for m in forbidden if m in sys.modules]\n"
            "assert not loaded, f'unexpected eager imports: {loaded}'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)


class WorkflowTests(unittest.TestCase):
    def test_failed_replace_leaves_previous_version_and_no_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "version"
            atomic_write(path, "old")
            with patch("os.replace", side_effect=OSError()), self.assertRaises(OSError):
                atomic_write(path, "new")
            self.assertEqual(path.read_text(), "old")
            self.assertEqual(list(path.parent.iterdir()), [path])

    @unittest.skipUnless(os.name == "posix", "parallel workers require flock")
    def test_parallel_checks_report_each_failure_once(self):
        barrier = threading.Barrier(len(main.CHECKERS), timeout=5)
        def run(checker, run_dir):
            barrier.wait()
            return checker in main.CHECKERS[:2]
        with patch.object(main, "run_checker", side_effect=run), patch.object(
            main.failure_alert, "report"
        ) as report, self.assertRaises(SystemExit) as result:
            main.main()
        self.assertEqual(result.exception.code, 2)
        report.assert_called_once_with(
            {c["name"]: i < 2 for i, c in enumerate(main.CHECKERS)}, main.FAILURE_ALERT_STATE_FILE
        )

    @unittest.skipUnless(os.name == "posix", "requires flock")
    def test_provider_lock_released_on_error(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, _TRACKER_RUN_DIR=tmp):
            with open(Path(tmp) / "model.lock", "a") as other:
                with self.assertRaises(ValueError), _model_slot():
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    raise ValueError
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_article_and_summary_overlap_and_summary_can_fail(self):
        barrier = threading.Barrier(2, timeout=5)
        def publish(**kwargs):
            barrier.wait()
            return {"success": True}
        def summarize(original):
            barrier.wait()
            raise ValueError
        with patch("core.notify.telegraph.publish_changelog", side_effect=publish), patch(
            "core.translate.llm.summarize_changelog", side_effect=summarize
        ):
            self.assertEqual(_publish_with_summary(original="notes"), ({"success": True}, ""))

    def test_in_process_runner_isolates_stdout_and_exceptions(self):
        barrier = threading.Barrier(2, timeout=5)
        def ok_main(argv=None):
            assert argv == []
            barrier.wait()
            print("alpha-line-1")
            print("alpha-line-2")
            return 0
        def crash_main(argv=None):
            barrier.wait()
            print("beta-before-crash")
            raise RuntimeError("boom")

        fake_ok = types.SimpleNamespace(main=ok_main)
        fake_crash = types.SimpleNamespace(main=crash_main)
        checkers = [
            {"name": "Alpha", "module": "fake.alpha", "script": ""},
            {"name": "Beta", "module": "fake.beta", "script": ""},
        ]
        captured = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(main, "CHECKERS", checkers), \
                patch.object(main, "HEARTBEAT_FILE", str(Path(tmp) / ".heartbeat")), \
                patch.object(main, "FAILURE_ALERT_STATE_FILE", str(Path(tmp) / "alert.json")), \
                patch.object(main.importlib, "import_module", side_effect=lambda name: fake_ok if name == "fake.alpha" else fake_crash), \
                patch.object(sys, "stdout", captured):
            results = main.run_cycle(tmp)
            self.assertEqual(results, {"Alpha": True, "Beta": False})
            output = captured.getvalue()
            self.assertIn("alpha-line-1\nalpha-line-2", output)
            self.assertIn("RuntimeError: boom", output)
            self.assertTrue(Path(tmp, ".heartbeat").exists())

    def test_daemon_runs_bounded_cycles_and_writes_heartbeat(self):
        calls = []
        def fake_cycle(run_dir, pool=None):
            calls.append((run_dir, pool is not None))
            return {c["name"]: True for c in main.CHECKERS}

        stop = threading.Event()
        with patch.object(main, "run_cycle", side_effect=fake_cycle):
            rc = main.run_daemon(0.01, stop_event=stop, max_cycles=2)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        # Same run_dir and warm thread pool reused across cycles.
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertTrue(calls[0][1] and calls[1][1])

    def test_failure_alert_skips_redundant_disk_write_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = str(Path(tmp) / "failure_alert_state.json")
            failure_alert.report({"Codex": True}, state_file)
            with patch.object(failure_alert, "_save_state", side_effect=AssertionError("should skip unchanged write")):
                failure_alert.report({"Codex": True}, state_file)

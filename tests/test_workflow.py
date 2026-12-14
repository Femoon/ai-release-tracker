import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import main
from core import runtime
from core.atomic import atomic_write
from core.notify import telegram
from core.notify.telegram import _publish_with_summary
from core.state import failure_alert
from core.translate import llm
from core.translate.llm import _model_slot
from core.utils import github, http
from products.claude_code import checker as claude_checker
from products.codex import checker as codex_checker
from products.hermes import checker as hermes_checker
from products.openclaw import checker as openclaw_checker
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
        with patch("builtins.open", side_effect=AssertionError("should hit memory cache")):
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

    def test_max_age_forces_unconditional_refresh_after_expiry(self):
        first_resp = response(200, b'{"body":"initial"}', 'W/"1"')
        first_resp.headers["Last-Modified"] = "Sat, 12 Dec 2026 22:01:05 GMT"
        second_resp = response(200, b'{"body":"edited"}', 'W/"2"')
        second_resp.headers["Last-Modified"] = "Sat, 12 Dec 2026 22:01:05 GMT"
        self.get.side_effect = [first_resp, response(304), second_resp]

        with patch.object(github.time, "time", side_effect=[1000.0, 1100.0, 3000.0, 3000.0]):
            github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)
            within = github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)
            self.assertEqual(within.json()["body"], "initial")
            self.assertIn("If-Modified-Since", self.get.call_args.kwargs["headers"])

            refreshed = github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)
            self.assertEqual(refreshed.json()["body"], "edited")
            refreshed_headers = self.get.call_args.kwargs.get("headers", {})
            self.assertNotIn("If-Modified-Since", refreshed_headers)
            self.assertNotIn("If-None-Match", refreshed_headers)

    def test_unexpected_304_on_expired_unconditional_refresh_raises(self):
        first_resp = response(200, b'{"body":"initial"}', 'W/"1"')
        first_resp.headers["Last-Modified"] = "Sat, 12 Dec 2026 22:01:05 GMT"
        self.get.side_effect = [first_resp, response(304)]
        with patch.object(github.time, "time", side_effect=[1000.0, 4000.0]):
            github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)
            with self.assertRaises(requests.RequestException):
                github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)

    def test_future_dated_cache_timestamp_triggers_unconditional_refresh(self):
        first_resp = response(200, b'{"body":"future"}', 'W/"1"')
        first_resp.headers["Last-Modified"] = "Sat, 12 Dec 2026 22:01:05 GMT"
        second_resp = response(200, b'{"body":"fresh"}', 'W/"2"')
        self.get.side_effect = [first_resp, second_resp]
        with patch.object(github.time, "time", side_effect=[5000.0, 1000.0, 1000.0]):
            github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)
            refreshed = github.github_get(self.url, prefer_last_modified=True, max_age_seconds=1800)
        self.assertEqual(refreshed.json()["body"], "fresh")
        self.assertNotIn("If-Modified-Since", self.get.call_args.kwargs.get("headers", {}))

    def test_mem_get_stat_permission_error_degrades_to_fresh_request(self):
        self.get.side_effect = [
            response(200, b'["first"]', '"v1"'),
            response(200, b'["fresh"]', '"v2"'),
        ]
        github.github_get(self.url)
        with patch.object(Path, "stat", side_effect=PermissionError("denied")), \
                patch("builtins.open", side_effect=PermissionError("denied")):
            res = github.github_get(self.url)
        self.assertEqual(res.json(), ["fresh"])
        self.assertNotIn("If-None-Match", self.get.call_args.kwargs.get("headers", {}))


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
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"TRACKER_DAEMON": ""}), \
                patch.object(main, "HEARTBEAT_FILE", str(Path(tmp) / ".heartbeat")), \
                patch.object(main, "RUNNER_LOCK_FILE", str(Path(tmp) / ".runner.lock")), \
                patch.object(main, "run_checker", side_effect=run), \
                patch.object(main.failure_alert, "report") as report, \
                self.assertRaises(SystemExit) as result:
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

    def test_daemon_runs_bounded_cycles_reuses_pool_and_restores_signals(self):
        calls = []
        orig_sigterm = signal.getsignal(signal.SIGTERM)
        def fake_cycle(run_dir, pool=None, checkers=None, *, cycle_num=1):
            calls.append((run_dir, pool, checkers, cycle_num))
            main._write_heartbeat(cycles=cycle_num)
            return {c["name"]: True for c in (checkers or main.CHECKERS)}

        stop = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(main, "HEARTBEAT_FILE", str(Path(tmp) / ".heartbeat")), \
                patch.object(main, "RUNNER_LOCK_FILE", str(Path(tmp) / ".runner.lock")), \
                patch.object(main, "run_cycle", side_effect=fake_cycle):
            rc = main.run_daemon(0.01, stop_event=stop, max_cycles=2)
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 2)
            # Same run_dir and warm ThreadPoolExecutor object reused across cycles.
            self.assertEqual(calls[0][0], calls[1][0])
            self.assertIsNotNone(calls[0][1])
            self.assertIs(calls[0][1], calls[1][1])
            hb = json.loads(Path(tmp, ".heartbeat").read_text(encoding="utf-8"))
            self.assertEqual(hb["pid"], os.getpid())
            self.assertEqual(hb["cycles"], 2)
            self.assertEqual(main.check_health(str(Path(tmp) / ".heartbeat")), 0)
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig_sigterm)

    def test_check_health_requires_completed_cycle_and_handles_invalid_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            hb = Path(tmp) / ".heartbeat"
            main._write_heartbeat(str(hb), cycles=0)
            self.assertEqual(main.check_health(str(hb)), 1)
            main._write_heartbeat(str(hb), cycles=1)
            self.assertEqual(main.check_health(str(hb), min_ts=time.time() + 100.0), 1)
            self.assertEqual(main.check_health(str(hb), min_ts=time.time() - 1.0), 0)
            with patch.dict(os.environ, {"TRACKER_CHECK_INTERVAL": "not-a-number"}):
                self.assertEqual(main.check_health(str(hb)), 0)
            with patch.dict(os.environ, {"TRACKER_CHECK_INTERVAL": "nan"}):
                self.assertEqual(main.check_health(str(hb)), 0)

    def test_daemon_backs_off_only_failing_product_deterministically(self):
        ran_per_cycle = []
        # Virtual clock: cycle 1 starts at t=0, ends at t=1 (Alpha fails -> next_due = 0 + 240 = 240);
        # cycle 2 starts at t=120 (Alpha skipped, Beta runs);
        # cycle 3 starts at t=240 (Alpha due again and recovers).
        clock = [0.0, 1.0, 120.0, 121.0, 240.0, 241.0]
        idx = {"i": 0}
        def fake_monotonic():
            val = clock[min(idx["i"], len(clock) - 1)]
            idx["i"] += 1
            return val

        def fake_cycle(run_dir, pool=None, checkers=None, *, cycle_num=1):
            names = [c["name"] for c in checkers]
            ran_per_cycle.append(names)
            # Fail Alpha on cycle 1 only, succeed on cycle 3.
            return {name: not (name == "Alpha" and cycle_num == 1) for name in names}

        checkers = [
            {"name": "Alpha", "module": "fake.alpha", "script": ""},
            {"name": "Beta", "module": "fake.beta", "script": ""},
        ]
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(main, "CHECKERS", checkers), \
                patch.object(main, "HEARTBEAT_FILE", str(Path(tmp) / ".heartbeat")), \
                patch.object(main, "RUNNER_LOCK_FILE", str(Path(tmp) / ".runner.lock")), \
                patch.object(main, "run_cycle", side_effect=fake_cycle), \
                patch.object(main.time, "monotonic", side_effect=fake_monotonic), \
                patch.object(stop, "wait", return_value=False):
            rc = main.run_daemon(120.0, stop_event=stop, max_cycles=3)
        self.assertEqual(rc, 0)
        self.assertEqual(ran_per_cycle, [["Alpha", "Beta"], ["Beta"], ["Alpha", "Beta"]])

    @unittest.skipUnless(os.name == "posix", "runner lock requires flock")
    def test_runner_lock_blocks_overlapping_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / ".runner.lock"
            with runtime.acquire_runner_lock(lock_path):
                code = (
                    "import sys\n"
                    "from core import runtime\n"
                    "try:\n"
                    f"    with runtime.acquire_runner_lock({str(lock_path)!r}):\n"
                    "        sys.exit(0)\n"
                    "except runtime.RunnerLockBusy:\n"
                    "    sys.exit(42)\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 42, msg=proc.stderr + proc.stdout)
                with patch.object(main, "RUNNER_LOCK_FILE", str(lock_path)):
                    self.assertEqual(main.run_daemon(0.01, max_cycles=1), 1)

    def test_shutdown_draining_blocks_new_llm_and_telegram_deliveries(self):
        try:
            runtime.request_shutdown()
            with patch("core.notify.telegram.http_post", side_effect=AssertionError("must not post")):
                res1 = telegram.send_telegram_message("hi", bot_token="tok", chat_id="1")
                res2 = telegram.send_bilingual_notification(
                    "1.0.0", "orig", "译文", "Tool", bot_token="tok", chat_id="1"
                )
            self.assertFalse(res1["success"])
            self.assertFalse(res2["success"])
            with patch.object(llm, "_client", side_effect=AssertionError("must not create client")):
                with self.assertRaises(runtime.ShutdownRequested):
                    llm.completion(model="m", api_key="k", messages=[])
                self.assertEqual(llm.translate_changelog("notes", model="m", api_key="k"), "")
                self.assertEqual(llm.summarize_changelog("notes", model="m", api_key="k"), "")
        finally:
            runtime.reset_shutdown()

    def test_claude_code_rejects_version_rollback_and_malformed_state(self):
        with patch.object(claude_checker, "fetch_changelog", return_value="## 2.1.50\n\n- Old\n"), \
                patch.object(claude_checker, "read_saved_version", return_value="2.1.51"), \
                patch.object(claude_checker, "translate_changelog") as translate, \
                patch.object(claude_checker, "send_bilingual_notification") as send, \
                patch.object(claude_checker, "save_version") as save:
            self.assertEqual(claude_checker.main(argv=[]), 0)
            translate.assert_not_called()
            send.assert_not_called()
            save.assert_not_called()

        with patch.object(claude_checker, "fetch_changelog", return_value="## 2.1.50\n\n- Old\n"), \
                patch.object(claude_checker, "read_saved_version", return_value="2.1.51x"), \
                patch.object(claude_checker, "translate_changelog") as translate, \
                patch.object(claude_checker, "send_bilingual_notification") as send, \
                patch.object(claude_checker, "save_version") as save:
            self.assertEqual(claude_checker.main(argv=[]), 1)
            translate.assert_not_called()
            send.assert_not_called()
            save.assert_not_called()

    def test_openclaw_rejects_malformed_saved_version(self):
        self.assertEqual(openclaw_checker._parse_version_tuple("2026.9.1-2"), (2026, 9, 1, 2))
        for bad in ("2026.9.bad", "2026.9", "2026", "2026.9.1.2"):
            with self.subTest(saved_version=bad), \
                    patch.object(openclaw_checker, "fetch_changelog", return_value="## 2026.9.1\n\n- Notes\n"), \
                    patch.object(openclaw_checker, "read_saved_version", return_value=bad), \
                    patch.object(openclaw_checker, "translate_changelog") as translate, \
                    patch.object(openclaw_checker, "send_bilingual_notification") as send, \
                    patch.object(openclaw_checker, "save_version") as save:
                self.assertEqual(openclaw_checker.main(argv=[]), 1)
                translate.assert_not_called()
                send.assert_not_called()
                save.assert_not_called()

    def test_empty_existing_version_file_fails_closed_for_all_checkers(self):
        for mod in (claude_checker, codex_checker, openclaw_checker, hermes_checker):
            with self.subTest(checker=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                vf = Path(tmp) / "version.txt"
                vf.write_text("   \n", encoding="utf-8")
                with patch.object(mod, "VERSION_FILE", str(vf)):
                    with self.assertRaises(RuntimeError):
                        mod.read_saved_version()

    def test_failure_alert_skips_redundant_disk_write_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = str(Path(tmp) / "failure_alert_state.json")
            failure_alert.report({"Codex": True}, state_file)
            with patch.object(failure_alert, "_save_state", side_effect=AssertionError("should skip unchanged write")):
                failure_alert.report({"Codex": True}, state_file)

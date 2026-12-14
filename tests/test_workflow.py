import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import main
from core.atomic import atomic_write
from core.notify.telegram import _publish_with_summary
from core.translate.llm import _model_slot
from core.utils import github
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
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(github, "CACHE_DIR", self.root))
        self.enterContext(patch.dict(os.environ, _TRACKER_RUN_DIR=str(self.root)))
        self.get = self.enterContext(patch.object(requests, "get"))
        self.url = "https://api.github.com/repos/example/tool/releases"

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

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.state import failure_alert


class FailureAlertTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.state = str(Path(self.directory.name) / "output/failure_alert_state.json")
        self.sent = []
        self.env = patch.dict("os.environ", {"ALERT_BOT_TOKEN": "token", "ALERT_CHAT_ID": "42"})
        self.env.start()
        self.send = patch("core.notify.telegram.send_telegram_message", side_effect=self._fake_send)
        self.send.start()
        self.send_ok = True

    def tearDown(self):
        self.send.stop()
        self.env.stop()
        self.directory.cleanup()

    def _fake_send(self, message, bot_token=None, chat_id=None):
        self.sent.append((message, bot_token, chat_id))
        return {"success": self.send_ok, "message_id": 1 if self.send_ok else None}

    def run_once(self, results):
        with contextlib.redirect_stdout(io.StringIO()):
            failure_alert.report(results, self.state)

    def test_transient_failures_below_threshold_do_not_alert(self):
        self.run_once({"Codex": False})
        self.run_once({"Codex": False})
        self.run_once({"Codex": True})
        self.run_once({"Codex": False})
        self.assertEqual(self.sent, [])

    def test_alerts_once_at_threshold_and_not_again_while_failing(self):
        for _ in range(failure_alert.ALERT_THRESHOLD + 2):
            self.run_once({"Codex": False, "Claude Code": True})
        self.assertEqual(len(self.sent), 1)
        message, token, chat = self.sent[0]
        self.assertIn("Codex", message)
        self.assertNotIn("Claude Code", message)
        self.assertEqual((token, chat), ("token", "42"))

    def test_recovery_notice_only_after_an_alert(self):
        for _ in range(failure_alert.ALERT_THRESHOLD):
            self.run_once({"Codex": False})
        self.run_once({"Codex": True})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("恢复", self.sent[1][0])
        self.run_once({"Codex": True})
        self.assertEqual(len(self.sent), 2)

    def test_failed_send_is_retried_next_run(self):
        self.send_ok = False
        for _ in range(failure_alert.ALERT_THRESHOLD):
            self.run_once({"Codex": False})
        self.send_ok = True
        self.run_once({"Codex": False})
        self.assertEqual(len(self.sent), 2)
        self.run_once({"Codex": False})
        self.assertEqual(len(self.sent), 2)

    def test_disabled_without_alert_config_but_still_tracks_state(self):
        self.env.stop()
        with patch.dict("os.environ", {}, clear=True):
            for _ in range(failure_alert.ALERT_THRESHOLD + 1):
                self.run_once({"Codex": False})
        self.env.start()
        self.assertEqual(self.sent, [])
        data = json.loads(Path(self.state).read_text(encoding="utf-8"))
        self.assertEqual(data["Codex"]["consecutive_failures"], failure_alert.ALERT_THRESHOLD + 1)

    def test_corrupt_state_file_is_treated_as_empty(self):
        Path(self.state).parent.mkdir(parents=True)
        Path(self.state).write_text("{not json", encoding="utf-8")
        self.run_once({"Codex": False})
        data = json.loads(Path(self.state).read_text(encoding="utf-8"))
        self.assertEqual(data["Codex"]["consecutive_failures"], 1)


if __name__ == "__main__":
    unittest.main()

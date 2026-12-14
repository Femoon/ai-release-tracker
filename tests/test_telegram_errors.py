import unittest
from unittest.mock import Mock, patch

from core.notify.telegram import _safe_request_error, send_telegram_message


class TelegramErrorTests(unittest.TestCase):
    def test_bot_token_is_redacted_from_request_error(self):
        token = "123456:secret-token"
        error = RuntimeError(f"request failed at /bot{token}/sendMessage")

        rendered = _safe_request_error(error, token)

        self.assertNotIn(token, rendered)
        self.assertIn("/bot<redacted>/sendMessage", rendered)

    def test_send_rejects_non_ok_or_invalid_message_id(self):
        for payload in (
            {"ok": False, "description": "Bad Request"},
            {"ok": "false", "result": {"message_id": 123}},
            {"ok": True, "result": {}},
            {"ok": True, "result": ["not-a-dict"]},
            {"ok": True, "result": {"message_id": None}},
            {"ok": True, "result": {"message_id": 0}},
            {"ok": True, "result": {"message_id": -1}},
            {"ok": True, "result": {"message_id": True}},
        ):
            with self.subTest(payload=payload):
                resp = Mock()
                resp.raise_for_status.return_value = None
                resp.json.return_value = payload
                with patch("core.notify.telegram.http_post", return_value=resp):
                    result = send_telegram_message("hello", bot_token="tok", chat_id="123")
                self.assertFalse(result["success"])
                self.assertIsNone(result["message_id"])


if __name__ == "__main__":
    unittest.main()

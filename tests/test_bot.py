import io
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl

from lectro.app import main
from lectro.bot import Telegram, TelegramError, TelegramProxyError, handle_update
from scripts import activate


NOW = datetime(2026, 12, 4, 17, tzinfo=timezone.utc)


def callback(data, user_id=42, chat_id=42):
    return {"callback_query": {
        "id": "test-query", "from": {"id": user_id}, "data": data,
        "message": {"chat": {"id": chat_id, "type": "private"}, "message_id": 7,
                    "text": "Семинар · Python\nОкончание 04.12.2026, 20:00 МСК\n\nВы были на занятии?"},
    }}


def message(text, chat_type="private"):
    return {"message": {"from": {"id": 42}, "chat": {"id": 42, "type": chat_type}, "text": text}}


class TelegramClientTests(unittest.TestCase):
    def setUp(self):
        self.api = Telegram("unit-test-secret")

    @patch("http.client.HTTPSConnection")
    def test_explicit_proxy_connects_only_to_telegram_and_refuses_redirects(self, connection):
        for proxy, destination in [(None, "api.telegram.org"),
                                   ("http://quanthustle-proxy:10808", "quanthustle-proxy:10808"),
                                   ("http://[::1]/", "[::1]:80")]:
            with self.subTest(proxy=proxy):
                connection.reset_mock()
                response = addinfourl(io.BytesIO(b""), {"location": "https://other.invalid/private"},
                                      "https://api.telegram.org", code=302)
                response.reason = "Found"
                conn = connection.return_value
                conn.getresponse.return_value = response
                with self.assertRaises(TelegramError) as caught:
                    Telegram("unit-test-secret", proxy_url=proxy).get_updates(None)
                self.assertEqual(caught.exception.code, 302)
                self.assertEqual(connection.call_count, 1)
                self.assertEqual(connection.call_args.args[0], destination)
                if proxy:
                    conn.set_tunnel.assert_called_once_with("api.telegram.org", headers={})
                else:
                    conn.set_tunnel.assert_not_called()
                headers = conn.request.call_args.args[3]
                self.assertEqual(headers["Host"], "api.telegram.org")
                self.assertNotIn("Proxy-Authorization", headers)

    @patch("urllib.request.OpenerDirector.open")
    def test_proxy_userinfo_is_rejected_before_connection(self, open_url):
        for userinfo in ("user:fixture", "user", ":fixture", "us%65r:fix%74ure", ""):
            with self.subTest(userinfo=userinfo):
                with self.assertRaises(TelegramProxyError) as caught:
                    Telegram("unit-test-secret", proxy_url=f"http://{userinfo}@proxy.invalid")
                self.assertIn("без логина и пароля", str(caught.exception))
                self.assertNotIn("fixture", str(caught.exception))
                self.assertNotIn("proxy.invalid", str(caught.exception))
        open_url.assert_not_called()

    @patch("lectro.app.Store")
    @patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "unit-test-secret", "LECTRO_DB": ":memory:",
                               "LECTRO_TELEGRAM_PROXY": "http://operator:fixture@proxy.invalid"})
    def test_invalid_proxy_reports_safe_startup_error(self, store):
        with self.assertLogs("lectro", level="ERROR") as logged:
            self.assertEqual(main(["run"]), 1)
        self.assertIn("LECTRO_TELEGRAM_PROXY", logged.output[0])
        self.assertNotIn("fixture", logged.output[0])
        self.assertNotIn("unit-test-secret", logged.output[0])

    @patch("scripts.activate.build_opener")
    def test_activation_checks_token_directly(self, opener):
        opener.return_value.open.return_value = io.BytesIO(
            b'{"ok":true,"result":{"is_bot":true,"username":"fixture_bot"}}')
        self.assertEqual(activate.verify("unit-test-secret"), ("valid", "fixture_bot"))
        self.assertEqual(opener.call_args.args[0].proxies, {})

    @patch("urllib.request.OpenerDirector.open")
    def test_long_poll_acknowledges_offset_and_uses_longer_socket_timeout(self, open_url):
        open_url.return_value = io.BytesIO(b'{"ok":true,"result":[{"update_id":42}]}')
        self.assertEqual(self.api.get_updates(40), [{"update_id": 42}])
        request = open_url.call_args.args[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(json.loads(request.data),
                         {"offset": 40, "timeout": 15, "allowed_updates": ["message", "callback_query"]})
        self.assertGreater(open_url.call_args.kwargs["timeout"], 15)

    @patch("urllib.request.OpenerDirector.open")
    def test_rate_limit_has_retry_hint_without_token_or_server_description(self, open_url):
        body = io.BytesIO(b'{"ok":false,"error_code":429,"parameters":{"retry_after":17},'
                          b'"description":"unit-test-secret"}')
        open_url.side_effect = HTTPError("https://example.test/unit-test-secret", 429, "", {}, body)
        with self.assertRaises(TelegramError) as caught:
            self.api.get_updates(None)
        self.assertEqual((caught.exception.code, caught.exception.retry_after), (429, 17))
        self.assertNotIn("unit-test-secret", str(caught.exception))

    @patch("urllib.request.OpenerDirector.open")
    def test_blocked_and_network_or_invalid_reply_errors(self, open_url):
        for error, code in [
            (HTTPError("https://example.test/unit-test-secret", 403, "", {}, io.BytesIO()), 403),
            (URLError("unit-test-secret"), None),
        ]:
            with self.subTest(code=code):
                open_url.side_effect = error
                with self.assertRaises(TelegramError) as caught:
                    self.api.get_updates(None)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn("unit-test-secret", str(caught.exception))
        open_url.side_effect = None
        open_url.return_value = io.BytesIO(b'{"ok":true,"result":{}}')
        with self.assertRaises(TelegramError):
            self.api.get_updates(None)

    @patch("urllib.request.OpenerDirector.open")
    def test_poll_identifies_lesson_and_uses_compact_stable_ids(self, open_url):
        open_url.return_value = io.BytesIO(b'{"ok":true,"result":{"message_id":12}}')
        self.api.send_poll(SimpleNamespace(id=73, user_id=42, course="Python", title="Циклы", kind="seminar", ends_at=NOW))
        payload = json.loads(open_url.call_args.args[0].data)
        self.assertIn("Python\nЦиклы\nСеминар", payload["text"])
        self.assertIn("04.12.2026, 20:00 МСК", payload["text"])
        self.assertEqual(payload["chat_id"], 42)
        buttons = payload["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([(b["text"], b["callback_data"]) for b in buttons],
                         [("Был(а)", "att:73:1"), ("Пропустил(а)", "att:73:0")])

    @patch("urllib.request.OpenerDirector.open")
    def test_edit_clears_the_keyboard(self, open_url):
        open_url.return_value = io.BytesIO(b'{"ok":true,"result":true}')
        self.api.edit_message(42, 7, "Сохранено")
        request = open_url.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/editMessageText"))
        self.assertEqual(json.loads(request.data)["reply_markup"]["inline_keyboard"], [])


class InteractionsTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec=Telegram)
        self.store = Mock()
        self.store.courses.return_value = ["Анализ данных", "Математика"]
        self.store.groups_for_course.return_value = [1, 3, 5]
        self.store.subscriptions.return_value = {"Математика": 3}
        self.store.group_for.return_value = None

    def handle(self, update):
        handle_update(update, self.api, self.store, NOW)

    def test_independent_course_settings_stable_buttons_and_stop(self):
        self.handle(message("/start welcome"))
        rows = self.api.send_message.call_args.args[2]
        course_button, selected = [b for row in rows for b in row if b.get("callback_data", "").startswith("sub:")]
        self.assertIn("группа 3", selected["text"])
        self.assertLessEqual(len(course_button["callback_data"].encode()), 64)
        self.store.courses.return_value.reverse()
        self.handle(callback(course_button["callback_data"]))
        rows = self.api.edit_message.call_args.args[3]
        by_title = {row[0]["text"]: row[0]["callback_data"] for row in rows}
        self.handle(callback(by_title["Группа 5"]))
        self.store.subscribe.assert_called_once_with(42, "Анализ данных", 5, NOW)
        self.assertIn("группа 5", self.api.edit_message.call_args.args[2])
        self.store.group_for.return_value = 5
        self.handle(callback(by_title["Группа 5"]))
        self.store.subscribe.assert_called_once()
        self.handle(callback(by_title["Только общие занятия"]))
        self.store.subscribe.assert_called_with(42, "Анализ данных", 0, NOW)
        self.handle(callback(by_title["Отключить предмет"]))
        self.store.unsubscribe.assert_called_with(42, "Анализ данных")
        self.handle(callback(by_title["← К предметам"]))
        self.assertIn("Математика", self.api.edit_message.call_args.args[3][0][0]["text"])
        self.handle(message("/group"))
        self.assertIn("Математика", self.api.send_message.call_args.args[2][0][0]["text"])
        self.handle(message("/stop"))
        self.store.unsubscribe.assert_called_with(42)

    def test_empty_schedule_and_stale_group_or_course(self):
        self.handle(message("/group"))
        key = self.api.send_message.call_args.args[2][0][0]["callback_data"]
        self.handle(callback(f"{key}:4"))
        self.store.subscribe.assert_not_called()
        self.store.courses.return_value = []
        self.handle(callback(key))
        self.assertIn("недоступен", self.api.acknowledge.call_args.args[1])
        self.handle(message("/group"))
        self.assertIn("/group позже", self.api.send_message.call_args.args[1])
        self.assertEqual(self.api.send_message.call_args.args[2], [])

    def test_press_and_repeat_do_not_relabel_a_saved_answer(self):
        self.store.answer.side_effect = ["saved", "already", "unavailable"]
        self.handle(callback("att:73:0"))
        self.store.answer.assert_called_once_with(42, 73, False, NOW, sent_at=None)
        self.assertIn("Пропустил(а)", self.api.edit_message.call_args.args[2])
        self.handle(callback("att:73:1"))
        self.api.edit_message.assert_called_with(42, 7)
        self.assertIn("уже", self.api.acknowledge.call_args.args[1])
        self.handle(callback("att:74:1"))
        self.assertIn("недоступен", self.api.acknowledge.call_args.args[1])

    def test_private_context_invalid_callback_data_and_other_users(self):
        self.handle(message("/start", chat_type="group"))
        self.api.send_message.assert_not_called()
        for data in ("att:1:invalid", "att:9999999999999999999:1", "group:3", "", None):
            self.handle(callback(data))
        self.handle(callback("att:75:0", user_id=45))
        self.store.answer.assert_not_called()
        self.store.subscribe.assert_not_called()
        self.assertEqual(self.api.acknowledge.call_count, 6)


if __name__ == "__main__":
    unittest.main()

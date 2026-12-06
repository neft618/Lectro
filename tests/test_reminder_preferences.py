import unittest
from unittest.mock import Mock

from lectro.bot import Telegram, handle_update
from tests.test_bot import NOW, callback, message


class ReminderSettingsTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(spec=Telegram)
        self.store = Mock()
        self.values = {}
        self.store.class_reminders_enabled.side_effect = lambda user: self.values.get(user, True)
        self.store.set_class_reminders_enabled.side_effect = self.values.__setitem__
        self.store.courses.return_value = ['Математика']
        self.store.subscriptions.return_value = {'Математика': 1}

    def handle(self, update):
        handle_update(update, self.api, self.store, NOW)

    def test_command_shows_pref_and_repeated_actions_set_an_explicit_value(self):
        self.handle(message('/settings'))
        user, prompt, buttons = self.api.send_message.call_args.args
        self.assertEqual(user, 42)
        self.assertIn('10 минут', prompt)
        self.assertIn('включены', prompt)
        disable = buttons[0][0]['callback_data']
        for _ in range(2):
            self.handle(callback(disable))
            self.assertIs(self.values[42], False)
        self.api.acknowledge.assert_called_with('test-query', 'Настройка сохранена.')
        user, message_id, prompt, buttons = self.api.edit_message.call_args.args
        self.assertEqual((user, message_id), (42, 7))
        self.assertIn('выключены', prompt)
        enable = buttons[0][0]['callback_data']
        self.assertNotEqual(enable, disable)
        for _ in range(2):
            self.handle(callback(enable))
            self.assertIs(self.values[42], True)
        self.store.subscribe.assert_not_called()
        self.store.unsubscribe.assert_not_called()
        self.store.answer.assert_not_called()

    def test_settings_accessible_from_start_and_group_without_changing_subscriptions(self):
        for command in ['/start', '/group']:
            self.handle(message(command))
            buttons = self.api.send_message.call_args.args[2]
            entry = next(b for row in buttons for b in row if b['text'] == 'Напоминания за 10 минут')
            self.handle(callback(entry['callback_data']))
            self.assertIn('включены', self.api.edit_message.call_args.args[2])
            back = self.api.edit_message.call_args.args[3][-1][0]
            self.handle(callback(back['callback_data']))
            self.assertIn('Математика', self.api.edit_message.call_args.args[3][0][0]['text'])
        self.store.set_class_reminders_enabled.assert_not_called()

    def test_private_context_invalid_callback_and_separate_users(self):
        self.handle(callback('settings:class:off', user_id=73, chat_id=42))
        self.handle(message('/settings', chat_type='group'))
        self.handle(callback('settings:class:toggle'))
        self.store.class_reminders_enabled.assert_not_called()
        self.store.set_class_reminders_enabled.assert_not_called()
        self.api.send_message.assert_not_called()
        self.handle(callback('settings:class:off', user_id=73, chat_id=73))
        self.handle(message('/settings'))
        self.assertEqual(self.values, {73: False})
        self.assertIn('включены', self.api.send_message.call_args.args[1])


if __name__ == '__main__':
    unittest.main()

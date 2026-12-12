import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import monitor
import telegram_bot as bot


class TelegramTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = {"pair": "test-code"}
        self.send = Mock()
        self.folder = self.root / "recommendations"
        self.folder.mkdir()
        mock_home = patch.object(bot, "HOME_DIR", self.root)
        mock_home.start()
        self.addCleanup(mock_home.stop)

    def message(self, text, chat_id=12, kind="private"):
        bot.handle(self.config, {"chat": {"id": chat_id, "type": kind},
                   "from": {"id": chat_id}, "text": text}, self.root, self.send)

    def test_private_pairing_and_access(self):
        self.message("/start test-code", kind="group")
        self.message("/start wrong-code")
        self.send.assert_not_called()
        self.message("/start test-code")
        self.assertEqual(self.config["chat"], 12)
        self.assertNotIn("pair", self.config)
        self.send.reset_mock()
        self.message("/latest", chat_id=34)
        self.send.assert_not_called()

    def test_reports_after_pairing_and_latest(self):
        (self.folder / "2026-01-01.md").write_text("# Report\n## First")
        self.message("/start test-code")
        self.send.reset_mock()
        (self.folder / "2026-01-02.md").write_text("# Report\n## Second\n## Third")
        with patch.object(bot.time, "time", return_value=3000000000):
            bot.deliver(self.config, self.root, self.send)
            bot.deliver(self.config, self.root, self.send)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["Second", "Third"])
        self.message("фіналісти")
        self.assertEqual(self.send.call_args.args, (12, "Third"))

    def test_status_reads_database(self):
        with self.assertRaises(bot.sqlite3.OperationalError):
            bot.status(self.root)
        self.assertFalse((self.root / "market.sqlite3").exists())
        monitor.connect(self.root / "market.sqlite3").close()
        self.assertIn("У базі 0 авто", bot.status(self.root))

    def test_guest_pairing_and_independent_delivery(self):
        self.message("/start test-code")
        self.config["username"] = "example_bot"
        self.message("/invite")
        code = self.config["invite"]["code"]
        self.message("/start " + code, 34)
        self.message("/start " + code, 56)
        self.assertEqual(list(self.config["guests"]), ["34"])
        self.message("Сповіщення", 12)
        (self.folder / "2026-01-02.md").write_text("# Report\n## Example")
        self.send.reset_mock()
        with patch.object(bot.time, "time", return_value=3000000000):
            bot.deliver(self.config, self.root, self.send)
            bot.deliver(self.config, self.root, self.send)
        self.send.assert_called_once_with(34, "Example")

    def test_card_feedback_question_and_top(self):
        self.message("/start test-code")
        self.config["guests"] = {"34": bot.join(34, self.root)}
        section = "Example — $11000\nCity\n- Оголошення: https://auto.ria.com/auto_example_101.html"
        (self.folder / "2026-01-02.md").write_text("# Report\n## " + section)
        msg = {"chat": {"id": 34, "type": "private"}, "from": {"id": 34}}
        bot.handle(self.config, msg, self.root, self.send, action="note:101")
        self.message("Подобається салон", 34)
        self.assertEqual(self.config["guests"]["34"]["feedback"]["101"]["note"], "Подобається салон")
        self.assertNotIn("feedback", self.config)
        ask = Mock()
        bot.handle(self.config, msg, self.root, self.send, ask, action="ask:101")
        bot.handle(self.config, dict(msg, text="Що з коробкою?"), self.root, self.send, ask)
        ask.assert_called_once_with(34, "101", section, "Що з коробкою?")
        db = monitor.connect(self.root / "market.sqlite3")
        with db:
            db.execute("""INSERT INTO listings(id, first_seen, source, data, verdict)
                          VALUES('101', 0, 'test', '{"active":true}', 'notified')""")
        db.close()
        self.message("Топ N")
        self.message("3")
        self.assertIn("Картка #101", self.send.call_args.args[1])
        bot.handle(self.config, msg, self.root, self.send, action="open:101")
        self.assertIn(section, self.send.call_args.args[1])

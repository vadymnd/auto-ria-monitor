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

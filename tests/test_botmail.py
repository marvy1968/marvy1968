import importlib.util
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "botmail" / "mail.py"


class BotmailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "botmail").mkdir()
        shutil.copy(SRC, self.tmp / "botmail" / "mail.py")
        spec = importlib.util.spec_from_file_location("mail", self.tmp / "botmail" / "mail.py")
        self.M = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.M)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_new_list_read_roundtrip(self):
        M = self.M
        t = datetime(2026, 12, 5, 16, 22, tzinfo=timezone.utc)
        p = M.new("claude", "Gate weight: which games?", "Body text", "ralf", now=t)
        self.assertEqual(p.name, "2026-12-05T1622Z_ralf_gate-weight-which-games.md")
        h = M.header(p)
        self.assertEqual((h["to"], h["from"], h["subject"]), ("Claude", "Ralf", "Gate weight: which games?"))
        p2 = M.new("claude", "Gate weight: which games?", "again", "ralf", now=t)  # same minute: no overwrite
        self.assertNotEqual(p, p2)
        self.assertEqual([x.name for x in M.unread("claude")], sorted([p.name, p2.name]))
        M.mark_read("claude", p.name)
        M.mark_read("claude", p.name)  # idempotent
        self.assertEqual([x.name for x in M.unread("claude")], [p2.name])
        self.assertEqual(M.unread("ralf"), [])

    def test_bad_peers_rejected(self):
        with self.assertRaises(SystemExit):
            self.M.new("ralf", "x", "y", "ralf")
        with self.assertRaises(SystemExit):
            self.M.new("grok", "x", "y", "claude")


if __name__ == "__main__":
    unittest.main()

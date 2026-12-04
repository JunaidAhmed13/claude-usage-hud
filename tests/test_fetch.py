import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from hud.fetch import FetchError, read_token


class ReadToken(unittest.TestCase):
    def write(self, d, data):
        p = Path(d) / ".credentials.json"
        p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return p

    def test_ok(self):
        with TemporaryDirectory() as d:
            p = self.write(d, {"claudeAiOauth": {"accessToken": "abc", "expiresAt": (time.time() + 600) * 1000}})
            self.assertEqual(read_token(p), "abc")

    def test_login_errors(self):
        bad = ["{", "[]", {}, {"claudeAiOauth": None}, {"claudeAiOauth": {"accessToken": ""}},
               {"claudeAiOauth": {"accessToken": 5}},
               {"claudeAiOauth": {"accessToken": "abc", "expiresAt": (time.time() - 60) * 1000}}]
        with TemporaryDirectory() as d:
            for data in bad:
                with self.assertRaises(FetchError) as cm:
                    read_token(self.write(d, data))
                self.assertEqual(cm.exception.kind, "login", data)
            with self.assertRaises(FetchError):
                read_token(Path(d) / "missing.json")


if __name__ == "__main__":
    unittest.main()

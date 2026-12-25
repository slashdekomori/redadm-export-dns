#!/usr/bin/env python3
""".env lookup tests for redadm_computers.py / get_token.py.

Run from the project dir:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import get_token  # noqa: E402
import redadm_computers as rc  # noqa: E402


class EnvParsingTests(unittest.TestCase):
    def test_parse_env_text(self):
        text = "\n".join([
            "# comment",
            "REDADM_ACCESS_TOKEN=abc",
            "export REDADM_REFRESH_TOKEN='ref-123'",
            'OTHER="quoted value"',
            "INLINE=value # trailing comment",
            "NOEQUALS",
            "",
        ])
        vals = rc.parse_env_text(text)
        self.assertEqual(vals["REDADM_ACCESS_TOKEN"], "abc")
        self.assertEqual(vals["REDADM_REFRESH_TOKEN"], "ref-123")
        self.assertEqual(vals["OTHER"], "quoted value")
        self.assertEqual(vals["INLINE"], "value")
        self.assertNotIn("NOEQUALS", vals)

    def test_explicit_env_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "test.env"
            p.write_text("REDADM_TOKEN=t0k\nREDADM_REFRESH=r3f\n")
            a, r, src = rc.load_tokens_from_env(str(p))
            self.assertEqual((a, r, src), ("t0k", "r3f", str(p)))

    def test_explicit_missing_env_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            rc.load_tokens_from_env("/nonexistent/.env.redadm")

    def test_searches_parent_dirs_for_dot_env(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".env").write_text("REDADM_ACCESS_TOKEN=from-root\nREDADM_REFRESH_TOKEN=rt-root\n")
            sub = root / "a" / "b"
            sub.mkdir(parents=True)
            old = os.getcwd()
            os.chdir(sub)
            try:
                a, r, src = rc.load_tokens_from_env(None)
            finally:
                os.chdir(old)
            self.assertEqual((a, r), ("from-root", "rt-root"))
            self.assertEqual(Path(src).resolve(), (root / ".env").resolve())

    def test_save_tokens_to_env_upserts(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("KEEP=1\nREDADM_ACCESS_TOKEN=old\nREDADM_ACCESS_TOKEN=dup\n")
            get_token.save_tokens_to_env(str(p), "new-access", "new-refresh")
            text = p.read_text()
            self.assertIn("KEEP=1", text)
            self.assertIn("REDADM_ACCESS_TOKEN=new-access", text)
            self.assertNotIn("old", text)
            self.assertEqual(text.count("REDADM_ACCESS_TOKEN="), 1)
            self.assertIn("REDADM_REFRESH_TOKEN=new-refresh", text)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            # values round-trip through the loader
            a, r, _ = rc.load_tokens_from_env(str(p))
            self.assertEqual((a, r), ("new-access", "new-refresh"))


class MainPrecedenceTests(unittest.TestCase):
    def test_main_uses_tokens_from_env_file_without_browser(self):
        with tempfile.TemporaryDirectory() as d:
            envp = Path(d) / ".env"
            envp.write_text("REDADM_URL=http://redadm.test\nREDADM_ACCESS_TOKEN=env-access\nREDADM_REFRESH_TOKEN=env-refresh\n")
            out = Path(d) / "names.txt"
            captured = {}

            def fake_fetch(base_url, token, timeout, page_size, refresh_token=None, max_page_size=0, strict=False):
                captured["base_url"] = base_url
                captured["token"] = token
                captured["refresh"] = refresh_token
                return [{"name": "PC1", "dNSHostName": "pc1.lo"}]

            with mock.patch.object(sys, "argv", ["redadm_computers.py", "--env-file", str(envp),
                                                  "--no-browser", "-o", str(out)]), \
                 mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(rc, "fetch_all_computers", fake_fetch), \
                 mock.patch.object(rc, "tokens_from_browser", side_effect=AssertionError("browser used")):
                for k in ("REDADM_URL", "REDADM_ACCESS_TOKEN", "REDADM_REFRESH_TOKEN", "REDADM_TOKEN", "REDADM_REFRESH", "REDADM_ENV_FILE"):
                    os.environ.pop(k, None)
                rc_code = rc.main()
            self.assertEqual(rc_code, 0)
            self.assertEqual(captured, {"base_url": "http://redadm.test",
                                        "token": "env-access", "refresh": "env-refresh"})
            self.assertEqual(out.read_text(), "pc1.lo\n")

    def test_cli_flag_beats_env_and_env_file(self):
        with tempfile.TemporaryDirectory() as d:
            envp = Path(d) / ".env"
            envp.write_text("REDADM_URL=http://redadm.test\nREDADM_ACCESS_TOKEN=env-access\nREDADM_REFRESH_TOKEN=env-refresh\n")
            captured = {}

            def fake_fetch(base_url, token, timeout, page_size, refresh_token=None, max_page_size=0, strict=False):
                captured["token"] = token
                return []

            with mock.patch.object(sys, "argv", ["redadm_computers.py", "--env-file", str(envp),
                                                  "--access-token", "cli-access", "--no-browser"]), \
                 mock.patch.object(rc, "fetch_all_computers", fake_fetch):
                for k in ("REDADM_URL", "REDADM_ACCESS_TOKEN", "REDADM_REFRESH_TOKEN", "REDADM_TOKEN"):
                    os.environ.pop(k, None)
                rc.main()
            self.assertEqual(captured["token"], "cli-access")

    def test_missing_url_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            envp = Path(d) / ".env"
            envp.write_text("REDADM_ACCESS_TOKEN=env-access\n")
            with mock.patch.object(sys, "argv", ["redadm_computers.py", "--env-file", str(envp),
                                                  "--no-browser"]), \
                 mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(rc, "fetch_all_computers", side_effect=AssertionError("should not fetch")):
                for k in ("REDADM_URL", "REDADM_ENV_FILE"):
                    os.environ.pop(k, None)
                self.assertEqual(rc.main(), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

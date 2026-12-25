#!/usr/bin/env python3
"""Tests for fetch_all_computers() against a fake RED ADM API.

Run from the project dir:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import redadm_computers as rc  # noqa: E402

BASE = "http://redadm.test"


class FakeAPI:
    """Simulates /domain/get_data_api.

    total   -- how many computers exist
    cap     -- server-side max rows per response (None = no cap)
    paged   -- whether the `page` param works (False = ignored, as today)
    """

    def __init__(self, total: int, cap: int | None = None, paged: bool = False):
        self.total = total
        self.cap = cap
        self.paged = paged
        self.calls: list[tuple[int, int]] = []

    def __call__(self, base_url, token, page_size, timeout, page=1):
        self.calls.append((page_size, page))
        eff = page_size if self.cap is None else min(page_size, self.cap)
        start = (page - 1) * eff if (self.paged and page > 1) else 0
        end = min(self.total, start + eff)
        return [
            {"name": f"PC{i}", "dNSHostName": f"pc{i}.example.lo", "objectGUID": f"guid-{i}"}
            for i in range(start, end)
        ]


def run(fake: FakeAPI, page_size: int, max_page_size: int = 1_000_000):
    err = io.StringIO()
    with mock.patch.object(rc, "api_get", fake), contextlib.redirect_stderr(err):
        rows = rc.fetch_all_computers(BASE, "tok", 5, page_size=page_size, max_page_size=max_page_size)
    return rows, err.getvalue()


class FetchAllTests(unittest.TestCase):
    def test_fewer_hosts_than_page_size_one_call(self):
        fake = FakeAPI(total=189)
        rows, warn = run(fake, page_size=10000)
        self.assertEqual(len(rows), 189)
        self.assertEqual(fake.calls, [(10000, 1)])
        self.assertEqual(warn, "")

    def test_zero_hosts(self):
        fake = FakeAPI(total=0)
        rows, warn = run(fake, page_size=10000)
        self.assertEqual(rows, [])
        self.assertEqual(warn, "")

    def test_more_hosts_than_page_size_grows_automatically(self):
        fake = FakeAPI(total=25000)
        rows, warn = run(fake, page_size=10000)
        self.assertEqual(len(rows), 25000)
        self.assertEqual([r["name"] for r in rows], [f"PC{i}" for i in range(25000)])
        self.assertEqual(fake.calls, [(10000, 1), (20000, 1), (40000, 1)])
        self.assertEqual(warn, "")

    def test_exact_boundary_total_warns_but_returns_all(self):
        # 2000 is both the true total and the size that "plateaus" -- the API
        # cannot tell is apart from a server cap, so we must warn.
        fake = FakeAPI(total=2000)
        rows, warn = run(fake, page_size=1000)
        self.assertEqual(len(rows), 2000)
        self.assertIn("warning", warn)
        self.assertIn("exactly 2000", warn)

    def test_exact_boundary_total_strict_raises(self):
        fake = FakeAPI(total=2000)
        with mock.patch.object(rc, "api_get", fake):
            with self.assertRaises(rc.IncompleteListError):
                rc.fetch_all_computers(BASE, "tok", 5, page_size=1000, strict=True)

    def test_capped_server_without_pagination_strict_raises(self):
        fake = FakeAPI(total=3000, cap=1000, paged=False)
        with mock.patch.object(rc, "api_get", fake):
            with self.assertRaises(rc.IncompleteListError):
                rc.fetch_all_computers(BASE, "tok", 5, page_size=1000, strict=True)

    def test_capped_server_uses_page_cursor_if_available(self):
        fake = FakeAPI(total=3500, cap=1000, paged=True)
        rows, warn = run(fake, page_size=1000)
        self.assertEqual(len(rows), 3500)
        self.assertEqual(len({r["name"] for r in rows}), 3500)
        self.assertEqual(warn, "")

    def test_capped_server_without_pagination_warns(self):
        fake = FakeAPI(total=3000, cap=1000, paged=False)
        rows, warn = run(fake, page_size=1000)
        self.assertEqual(len(rows), 1000)
        self.assertIn("warning", warn)
        self.assertIn("could not confirm", warn)

    def test_max_page_size_guard_warns(self):
        fake = FakeAPI(total=50000)
        rows, warn = run(fake, page_size=1000, max_page_size=8000)
        self.assertEqual(len(rows), 8000)
        self.assertIn("warning", warn)
        self.assertIn("max_page_size", warn)

    def test_token_refreshed_on_401(self):
        calls = {"n": 0}

        def flaky(base_url, token, page_size, timeout, page=1):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(base_url, 401, "Unauthorized", {}, None)
            return [{"name": "A", "dNSHostName": "a.lo", "objectGUID": "g1"}]

        with mock.patch.object(rc, "api_get", flaky), \
             mock.patch.object(rc, "refresh_access", return_value="new-token") as refresh:
            rows = rc.fetch_all_computers(BASE, "old-token", 5, page_size=10, refresh_token="rt")
        self.assertEqual(len(rows), 1)
        refresh.assert_called_once_with(BASE, "rt", 5)
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

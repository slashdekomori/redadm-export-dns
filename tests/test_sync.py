#!/usr/bin/env python3
"""Tests for sync.py (RedADM -> slashipam SQLite export).

Run from the project dir:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import socket
import sqlite3
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import redadm_computers as rc  # noqa: E402
import sync  # noqa: E402


def cfg(db_path, **kw):
    base = dict(base_url="http://redadm.test", username="u", password="p", db_path=str(db_path),
                dns_server=None, dns_timeout=1.0, dns_workers=2, min_ratio=0.5, interval=60,
                http_timeout=5.0)
    base.update(kw)
    return sync.Config(**base)


def devices(n: int):
    return [(f"guid-{i}", f"pc{i}.example.lo", None) for i in range(n)]


class ExtractTests(unittest.TestCase):
    def test_skips_invalid_hostnames_and_uses_guid_fallback(self):
        rows = [
            {"objectGUID": "g1", "dNSHostName": "pc1.example.lo"},
            {"objectGUID": "g2", "dNSHostName": "bad host!"},
            {"name": "g3", "dNSHostName": "pc3.example.lo"},
            {"dNSHostName": ""},
        ]
        self.assertEqual(sync.extract_devices(rows), [
            ("g1", "pc1.example.lo", None),
            ("g3", "pc3.example.lo", None),
        ])


class DnsParseTests(unittest.TestCase):
    def _response(self, qid, ip, rcode=0):
        def name(h):
            return b"".join(bytes([len(p)]) + p.encode() for p in h.split(".")) + b"\x00"
        header = struct.pack("!HHHHHH", qid, 0x8180 | rcode, 1, 0 if rcode else 1, 0, 0)
        question = name("pc1.example.lo") + struct.pack("!HH", 1, 1)
        answer = (b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(ip))
        return header + question + answer

    def test_parse_a_record(self):
        self.assertEqual(sync.parse_dns_a(self._response(42, "10.0.0.5"), 42), "10.0.0.5")

    def test_wrong_id_or_nxdomain_returns_none(self):
        self.assertIsNone(sync.parse_dns_a(self._response(42, "10.0.0.5"), 7))
        self.assertIsNone(sync.parse_dns_a(self._response(42, "10.0.0.5", rcode=3), 42))


class RunOnceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "ipam.db"
        self.cfg = cfg(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def query(self, sql, args=()):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def test_good_run_writes_devices_and_status(self):
        def resolve(hosts, dns_server, timeout, workers):
            return {h: ("10.0.0.1" if h == "pc0.example.lo" else None) for h in hosts}
        ok = sync.run_once(self.cfg, fetch_fn=lambda _c: devices(2),
                           resolve_fn=resolve)
        self.assertTrue(ok)
        self.assertEqual(self.query("SELECT guid,dns_name,ip FROM redos_devices ORDER BY guid"),
                         [("guid-0", "pc0.example.lo", "10.0.0.1"), ("guid-1", "pc1.example.lo", None)])
        st = self.query("SELECT last_ok_at,host_count,last_error FROM redos_export_status WHERE id=1")[0]
        self.assertTrue(st[0])
        self.assertEqual(st[1:], (2, ""))

    def test_empty_run_keeps_old_rows_and_records_error(self):
        sync.run_once(self.cfg, fetch_fn=lambda _c: devices(3),
                      resolve_fn=lambda hosts, *a: dict.fromkeys(hosts, "10.0.0.1"))
        before = self.query("SELECT last_ok_at FROM redos_export_status WHERE id=1")[0][0]
        ok = sync.run_once(self.cfg, fetch_fn=lambda _c: [],
                           resolve_fn=lambda hosts, *a: {})
        self.assertFalse(ok)
        self.assertEqual(len(self.query("SELECT * FROM redos_devices")), 3)
        st = self.query("SELECT last_ok_at,host_count,last_error FROM redos_export_status WHERE id=1")[0]
        self.assertEqual(st[0], before)
        self.assertEqual(st[1], 3)
        self.assertIn("no valid hosts", st[2])

    def test_sudden_shrink_is_rejected(self):
        sync.run_once(self.cfg, fetch_fn=lambda _c: devices(10),
                      resolve_fn=lambda hosts, *a: dict.fromkeys(hosts, "10.0.0.1"))
        ok = sync.run_once(self.cfg, fetch_fn=lambda _c: devices(4),
                           resolve_fn=lambda hosts, *a: dict.fromkeys(hosts, "10.0.0.1"))
        self.assertFalse(ok)
        self.assertEqual(len(self.query("SELECT * FROM redos_devices")), 10)
        self.assertIn("MIN_HOST_RATIO", self.query("SELECT last_error FROM redos_export_status")[0][0])

    def test_incomplete_api_fails_before_touching_table(self):
        sync.run_once(self.cfg, fetch_fn=lambda _c: devices(2),
                      resolve_fn=lambda hosts, *a: {})
        def bad_fetch(_c):
            raise rc.IncompleteListError("could not confirm")
        self.assertFalse(sync.run_once(self.cfg, fetch_fn=bad_fetch,
                                       resolve_fn=lambda hosts, *a: {}))
        self.assertEqual(len(self.query("SELECT * FROM redos_devices")), 2)
        self.assertIn("could not confirm", self.query("SELECT last_error FROM redos_export_status")[0][0])

    def test_failure_before_first_success_creates_status(self):
        self.assertFalse(sync.run_once(self.cfg, fetch_fn=lambda _c: [],
                                       resolve_fn=lambda hosts, *a: {}))
        st = self.query("SELECT last_ok_at,host_count,last_error FROM redos_export_status WHERE id=1")[0]
        self.assertIsNone(st[0])
        self.assertEqual(st[1], 0)
        self.assertIn("no valid hosts", st[2])


if __name__ == "__main__":
    unittest.main(verbosity=2)

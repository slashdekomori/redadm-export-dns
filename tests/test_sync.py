#!/usr/bin/env python3
"""Tests for sync.py (RedADM -> shared PostgreSQL export).

Run from the project dir:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import socket
import struct
import sys
import unittest
import uuid
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import redadm_computers as rc  # noqa: E402
import sync  # noqa: E402

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")


def cfg(url, **kw):
    base = dict(base_url="http://redadm.test", username="u", password="p", database_url=url,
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
        self.dbname = "test_" + uuid.uuid4().hex[:12]
        params = conninfo_to_dict(ADMIN_URL)
        self.admin = psycopg.connect(make_conninfo(**{**params, "dbname": "postgres"}), autocommit=True)
        self.admin.execute(f'CREATE DATABASE "{self.dbname}"')
        self.url = make_conninfo(**{**params, "dbname": self.dbname})
        with psycopg.connect(self.url, autocommit=True) as c:
            c.execute("""CREATE TABLE redos_devices(
                guid TEXT PRIMARY KEY, dns_name TEXT NOT NULL, ip TEXT)""")
            c.execute("""CREATE TABLE redos_export_status(
                id INTEGER PRIMARY KEY CHECK(id = 1), last_ok_at TIMESTAMPTZ,
                host_count INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TIMESTAMPTZ NOT NULL,
                last_error TEXT NOT NULL DEFAULT '')""")
        self.cfg = cfg(self.url)

    def tearDown(self):
        self.admin.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')
        self.admin.close()

    def query(self, sql, args=()):
        with psycopg.connect(self.url, autocommit=True) as c:
            return c.execute(sql, args).fetchall()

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

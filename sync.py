#!/usr/bin/env python3
"""Export RedADM computers into a PostgreSQL database.

Logs in with a username and password on every run, fetches the full computer
list (failing if its completeness cannot be confirmed), validates DNS names,
resolves them to IPv4 addresses and replaces the redos_devices table in one
transaction. A run that returns no hosts or far fewer hosts than the last good
run is rejected and the old table is kept. The time of the last good run is
recorded in redos_export_status.
"""
from __future__ import annotations

import argparse
import os
import re
import socket
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

import redadm_computers as rc
from get_token import login

HOSTNAME_RE = re.compile(r"^[A-Za-z0-9.-]+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS redos_devices(
  guid TEXT PRIMARY KEY,
  dns_name TEXT NOT NULL,
  ip TEXT
);
CREATE TABLE IF NOT EXISTS redos_export_status(
  id INTEGER PRIMARY KEY CHECK(id = 1),
  last_ok_at TIMESTAMPTZ,
  host_count INTEGER NOT NULL DEFAULT 0,
  last_attempt_at TIMESTAMPTZ NOT NULL,
  last_error TEXT NOT NULL DEFAULT ''
);
"""


class ExportError(RuntimeError):
    pass


@dataclass
class Config:
    base_url: str
    username: str
    password: str
    database_url: str
    dns_server: str | None
    dns_timeout: float
    dns_workers: int
    min_ratio: float
    interval: int
    http_timeout: float

    @classmethod
    def from_env(cls) -> "Config":
        missing = [k for k in ("REDADM_URL", "REDADM_USERNAME", "REDADM_PASSWORD", "DATABASE_URL") if not os.environ.get(k)]
        if missing:
            raise ValueError("missing environment variable(s): " + ", ".join(missing))
        try:
            cfg = cls(
                base_url=os.environ["REDADM_URL"].strip(),
                username=os.environ["REDADM_USERNAME"],
                password=os.environ["REDADM_PASSWORD"],
                database_url=os.environ["DATABASE_URL"],
                dns_server=(os.environ.get("DNS_SERVER") or "").strip() or None,
                dns_timeout=float(os.environ.get("DNS_TIMEOUT", "3")),
                dns_workers=int(os.environ.get("DNS_WORKERS", "16")),
                min_ratio=float(os.environ.get("MIN_HOST_RATIO", "0.5")),
                interval=int(os.environ.get("EXPORT_INTERVAL_SECONDS", "43200")),
                http_timeout=float(os.environ.get("REDADM_TIMEOUT", "30")),
            )
        except ValueError as e:
            raise ValueError(f"invalid environment value: {e}") from e
        if not 0 <= cfg.min_ratio <= 1:
            raise ValueError("MIN_HOST_RATIO must be between 0 and 1")
        if cfg.interval < 1:
            raise ValueError("EXPORT_INTERVAL_SECONDS must be at least 1")
        if cfg.dns_workers < 1:
            raise ValueError("DNS_WORKERS must be at least 1")
        return cfg


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def load_dotenv() -> None:
    """Fill os.environ from the nearest .env so local runs work like the CLI tools."""
    for p in rc._env_candidates(None):
        if not p.is_file():
            continue
        try:
            vals = rc.parse_env_text(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        for k, v in vals.items():
            os.environ.setdefault(k, v)
        return


# ---------------------------------------------------------------- config / fetch
def fetch_devices(cfg: Config, login_fn=login, fetch_fn=rc.fetch_all_computers) -> list[tuple[str, str, str | None]]:
    tok = login_fn(cfg.base_url, cfg.username, cfg.password, cfg.http_timeout)
    rows = fetch_fn(cfg.base_url, tok["accessToken"], cfg.http_timeout,
                    refresh_token=tok.get("refreshToken") or None, strict=True)
    return extract_devices(rows)


def extract_devices(rows: list[dict]) -> list[tuple[str, str, str | None]]:
    """Turn API rows into (guid, dns_name, ip) rows; invalid hostnames are skipped."""
    out = []
    for r in rows:
        host = str(r.get("dNSHostName") or r.get("name") or "").strip()
        if not host or not HOSTNAME_RE.match(host):
            continue
        guid = str(r.get("objectGUID") or r.get("dn") or r.get("name") or host).strip()
        out.append((guid, host, None))
    return out


# ---------------------------------------------------------------- DNS
def _encode_name(name: str) -> bytes:
    parts = []
    for label in name.rstrip(".").split("."):
        b = label.encode("ascii")
        if not b or len(b) > 63:
            raise ValueError(f"invalid DNS label in {name!r}")
        parts.append(bytes([len(b)]) + b)
    return b"".join(parts) + b"\x00"


def _skip_name(data: bytes, off: int) -> int:
    while True:
        if off >= len(data):
            raise ValueError("truncated DNS name")
        length = data[off]
        if length == 0:
            return off + 1
        if length & 0xC0 == 0xC0:
            return off + 2
        off += 1 + length


def parse_dns_a(data: bytes, qid: int) -> str | None:
    """Return the first IPv4 A record in a DNS response, or None."""
    if len(data) < 12:
        return None
    rid, flags, qd, an, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    if rid != qid or not (flags & 0x8000) or (flags & 0x000F):
        return None
    off = 12
    try:
        for _ in range(qd):
            off = _skip_name(data, off) + 4
        for _ in range(an):
            off = _skip_name(data, off)
            if off + 10 > len(data):
                return None
            rtype, rclass, _ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
            off += 10
            if rtype == 1 and rclass == 1 and rdlen == 4 and off + 4 <= len(data):
                return socket.inet_ntoa(data[off:off + 4])
            off += rdlen
    except (ValueError, IndexError):
        return None
    return None


def dns_query_a(server: str, name: str, timeout: float = 3.0) -> str | None:
    """Ask a specific DNS server for the A record of name."""
    try:
        socket.inet_aton(server)
        host = server
    except OSError:
        host = socket.getaddrinfo(server, 53, socket.AF_INET, socket.SOCK_DGRAM)[0][4][0]
    qid = int.from_bytes(os.urandom(2), "big")
    packet = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0) + _encode_name(name) + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(packet, (host, 53))
        data, _ = s.recvfrom(4096)
    return parse_dns_a(data, qid)


def resolve_ipv4(host: str, dns_server: str | None, timeout: float = 3.0) -> str | None:
    try:
        if dns_server:
            return dns_query_a(dns_server, host, timeout)
        return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except (OSError, ValueError):
        return None


def resolve_all(hosts: list[str], dns_server: str | None, timeout: float, workers: int) -> dict[str, str | None]:
    unique = sorted(set(hosts))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        ips = list(ex.map(lambda h: resolve_ipv4(h, dns_server, timeout), unique))
    return dict(zip(unique, ips))


# ---------------------------------------------------------------- database
def connect(database_url: str) -> psycopg.Connection:
    c = psycopg.connect(database_url, row_factory=dict_row, connect_timeout=10, autocommit=True)
    with c.transaction():
        c.execute(SCHEMA)
    return c


def last_host_count(c: psycopg.Connection) -> int:
    r = c.execute("SELECT host_count FROM redos_export_status WHERE id=1").fetchone()
    return int(r["host_count"]) if r else 0


def write_success(c: psycopg.Connection, devices: list[tuple[str, str, str | None]], ts: datetime) -> None:
    with c.transaction():
        c.execute("DELETE FROM redos_devices")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO redos_devices(guid,dns_name,ip) VALUES(%s,%s,%s)", devices)
        c.execute("""INSERT INTO redos_export_status(id,last_ok_at,host_count,last_attempt_at,last_error)
            VALUES(1,%s,%s,%s,'')
            ON CONFLICT(id) DO UPDATE SET last_ok_at=excluded.last_ok_at,
                host_count=excluded.host_count, last_attempt_at=excluded.last_attempt_at, last_error=''""",
                  (ts, len(devices), ts))


def write_failure(c: psycopg.Connection, ts: datetime, error: str) -> None:
    with c.transaction():
        c.execute("""INSERT INTO redos_export_status(id,last_ok_at,host_count,last_attempt_at,last_error)
            VALUES(1,NULL,0,%s,%s)
            ON CONFLICT(id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at, last_error=excluded.last_error""",
                  (ts, error[:1000]))


# ---------------------------------------------------------------- run
def run_once(cfg: Config, fetch_fn=fetch_devices, resolve_fn=resolve_all) -> bool:
    ts = now_dt()
    stamp = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    c = connect(cfg.database_url)
    try:
        devices = fetch_fn(cfg)
        if not devices:
            raise ExportError("no valid hosts returned")
        prev = last_host_count(c)
        if prev and len(devices) < prev * cfg.min_ratio:
            raise ExportError(f"only {len(devices)} hosts returned; last good run had {prev} "
                              f"(below MIN_HOST_RATIO={cfg.min_ratio})")
        ips = resolve_fn([d[1] for d in devices], cfg.dns_server, cfg.dns_timeout, cfg.dns_workers)
        rows = [(guid, host, ips.get(host)) for guid, host, _ in devices]
        write_success(c, rows, ts)
        resolved = sum(1 for r in rows if r[2])
        print(f"[{stamp}] exported {len(rows)} devices ({resolved} resolved)", flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        try:
            write_failure(c, ts, str(e))
        except psycopg.Error as db_err:
            print(f"[{stamp}] could not record failure: {db_err}", file=sys.stderr, flush=True)
        print(f"[{stamp}] export failed: {e}", file=sys.stderr, flush=True)
        return False
    finally:
        c.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export RedADM computers into a PostgreSQL database.")
    ap.add_argument("--once", action="store_true", help="run one export and exit")
    args = ap.parse_args(argv)
    load_dotenv()
    try:
        cfg = Config.from_env()
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.once:
        return 0 if run_once(cfg) else 1
    try:
        while True:
            run_once(cfg)
            time.sleep(cfg.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Export computers from RED ADM (all of them, not just the first page).

The web UI asks for page_size=1000 but only shows 50 rows per screen, and the
API ignores page/offset parameters -- the only way to get everything is a big
page_size. This script asks for 10000 by default, doubles it if the server
returns exactly that many rows (so more hosts keep working), tries `page=` as
a fallback if the API ever gains real pagination, and warns if completeness
cannot be confirmed (a server-side cap). Fewer hosts than asked for is simply
the whole list.

Auth: an access token (localStorage["auth"].accessToken in the web app).
Without one, the script borrows it from a tab that is open in your browser
through the `browse` CLI (if a tab is lent/shared to the agent), and can
refresh it using the refreshToken from the same place.

Tokens are looked up as: CLI flag > environment variable > .env file >
lent browser tab. The .env search checks the current directory and its parents,
then the script's directory and its parents (or an explicit --env-file).

Examples:
  ./redadm_computers.py                          # DNS names, one per line
  ./redadm_computers.py -o dns_names.txt         # ... into a file
  REDADM_ACCESS_TOKEN=... ./redadm_computers.py  # standalone, no browser
  ./redadm_computers.py --env-file ~/.env.redadm --no-browser
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENV_ACCESS_KEYS = ("REDADM_ACCESS_TOKEN", "REDADM_TOKEN")
ENV_REFRESH_KEYS = ("REDADM_REFRESH_TOKEN", "REDADM_REFRESH")


class IncompleteListError(RuntimeError):
    """The API returned a plateau and completeness could not be confirmed."""


# --------------------------------------------------------------------------- .env
def parse_env_text(text: str) -> dict[str, str]:
    """Tiny .env parser: KEY=VALUE, optional `export `, quotes, # comments."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key:
            out[key] = val
    return out


def _env_candidates(env_file: str | None) -> list[Path]:
    """--env-file / REDADM_ENV_FILE, else .env in cwd, its parents, script dir, its parents."""
    explicit = env_file or os.environ.get("REDADM_ENV_FILE")
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"env file not found: {p}")
        return [p]
    dirs: list[Path] = []
    here = Path(__file__).resolve().parent
    for start in (Path.cwd().resolve(), here):
        for d in (start, *start.parents):
            if d not in dirs:
                dirs.append(d)
    return [d / ".env" for d in dirs]


def load_url_from_env(env_file: str | None = None) -> tuple[str | None, str | None]:
    """Find REDADM_URL in a .env file. Returns (url, path)."""
    for p in _env_candidates(env_file):
        if not p.is_file():
            continue
        try:
            vals = parse_env_text(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        url = vals.get("REDADM_URL")
        if url:
            return url, str(p)
    return None, None


def resolve_base_url(cli_url: str | None, env_file: str | None = None) -> tuple[str | None, str | None]:
    """URL precedence: --base-url > REDADM_URL env var > .env file."""
    if cli_url:
        return cli_url, None
    url = os.environ.get("REDADM_URL")
    if url:
        return url, None
    return load_url_from_env(env_file)


def load_tokens_from_env(env_file: str | None = None) -> tuple[str | None, str | None, str | None]:
    """Find REDADM_ACCESS_TOKEN / REDADM_REFRESH_TOKEN in a .env file.

    Returns (access, refresh, path); values are None when not found and path is
    None when no .env with a token was found. Raises FileNotFoundError only when
    an explicit --env-file / REDADM_ENV_FILE does not exist.
    """
    for p in _env_candidates(env_file):
        if not p.is_file():
            continue
        try:
            vals = parse_env_text(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        access = next((vals[k] for k in ENV_ACCESS_KEYS if vals.get(k)), None)
        refresh = next((vals[k] for k in ENV_REFRESH_KEYS if vals.get(k)), None)
        if access or refresh:
            return access, refresh, str(p)
    return None, None, None


# --------------------------------------------------------------------------- auth
def run_browse(args: list[str]) -> str:
    exe = shutil.which("browse") or os.path.expanduser("~/.local/bin/browse")
    if not os.path.exists(exe):
        raise RuntimeError("browse CLI not found; pass --access-token / --refresh-token or set REDADM_ACCESS_TOKEN")
    out = subprocess.run([exe, *args], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(f"browse {' '.join(args)} failed: {out.stderr.strip() or out.stdout.strip()}")
    return out.stdout


def tokens_from_browser(base_url: str) -> tuple[str | None, str | None]:
    """Read localStorage['auth'] from a browse tab on the RED ADM host."""
    host = urllib.parse.urlparse(base_url).hostname or ""
    tabs_raw = run_browse(["tabs"])
    data = json.loads(tabs_raw)
    tabs = data.get("tabs", data if isinstance(data, list) else [])
    matches = [t for t in tabs if host and urllib.parse.urlparse(t.get("url", "")).hostname == host]
    if not matches:
        raise RuntimeError(f"no open tab found for {host}; pass --access-token or lend a RED ADM tab to browse")
    tab = matches[0]["tab"]
    expr = 'JSON.stringify(JSON.parse(localStorage.getItem("auth") || "{}"))'
    val = json.loads(run_browse(["eval", str(tab), expr, "--world", "main"]))
    if isinstance(val, dict):
        val = val.get("value")
    auth = json.loads(val or "{}")
    return auth.get("accessToken"), auth.get("refreshToken")


def refresh_access(base_url: str, refresh_token: str, timeout: float) -> str:
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api-token-refresh/",
        data=json.dumps({"refresh": refresh_token}).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/plain, */*"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read().decode())
    token = payload.get("access")
    if not token:
        raise RuntimeError(f"refresh returned no access token: {payload!r}")
    return token


# --------------------------------------------------------------------------- api
def api_get(base_url: str, token: str, page_size: int, timeout: float, page: int = 1) -> list[dict]:
    params = {"req": "computer", "page_size": page_size}
    if page != 1:
        params["page"] = page
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/domain/get_data_api?{qs}",
        headers={"Accept": "application/json, text/plain, */*", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = json.loads(r.read().decode())
    rows = payload.get("response")
    if not isinstance(rows, list):
        raise RuntimeError(f"unexpected API payload: {str(payload)[:300]}")
    return rows


def _get_with_refresh(base_url: str, token: str, page_size: int, timeout: float,
                      refresh_token: str | None = None, page: int = 1) -> tuple[list[dict], str]:
    """One API call, refreshing the access token once on 401."""
    try:
        return api_get(base_url, token, page_size, timeout, page=page), token
    except urllib.error.HTTPError as e:
        if e.code == 401 and refresh_token:
            token = refresh_access(base_url, refresh_token, timeout)
            return api_get(base_url, token, page_size, timeout, page=page), token
        raise


def _row_key(r: dict) -> str:
    return str(r.get("objectGUID") or r.get("dn") or r.get("name") or r.get("dNSHostName") or "")


def _resolve_plateau(base_url: str, token: str, timeout: float, rows: list[dict], page_size: int,
                     refresh_token: str | None = None, reason: str = "", strict: bool = False) -> list[dict]:
    """The server answered with exactly `page_size` rows no matter how big we ask.

    That means either (a) the list really has exactly that many rows, or (b) the
    server caps results at that many. If the API turns out to support a `page`
    parameter, walk the remaining pages and merge them; otherwise return what
    we have and say loudly that completeness could not be confirmed.
    """
    seen = {_row_key(r) for r in rows if _row_key(r)}
    combined = list(rows)
    page = 2
    pagination_works = False
    while page <= 10_000:
        page_rows, token = _get_with_refresh(base_url, token, page_size, timeout,
                                             refresh_token, page=page)
        if not page_rows:
            break
        fresh = [r for r in page_rows if _row_key(r) not in seen]
        if not fresh:
            break  # `page` is ignored: the same first page again, so no cursor exists
        pagination_works = True
        seen.update(_row_key(r) for r in fresh)
        combined.extend(fresh)
        if len(page_rows) < page_size:
            break  # last page
        page += 1
    if pagination_works:
        return combined
    msg = (
        f"got exactly {len(rows)} computers and could not confirm the list is complete "
        f"({reason or 'the server returns the same rows for any larger page_size'} and has no working "
        f"page cursor). If you expect more hosts, check the API."
    )
    if strict:
        raise IncompleteListError(msg)
    print(f"warning: {msg}", file=sys.stderr)
    return combined


def fetch_all_computers(base_url: str, token: str, timeout: float, page_size: int = 10000,
                        refresh_token: str | None = None, max_page_size: int = 1_000_000,
                        strict: bool = False) -> list[dict]:
    """Fetch every computer, whatever the count.

    The API only paginates through `page_size` (page/offset params are ignored
    today), so we ask big and keep doubling whenever the server returns exactly
    as many rows as requested -- that means the answer may have been cut off.
    """
    size = max(1, int(page_size))
    prev_n: int | None = None
    prev_size: int | None = None
    while True:
        rows, token = _get_with_refresh(base_url, token, size, timeout, refresh_token)
        n = len(rows)
        if n == 0 or n < size:
            if n and prev_n is not None and n == prev_n and prev_n == prev_size:
                # same count for page_size=n and for this bigger one: exact total
                # or a server cap at n -- try real pagination to find out
                return _resolve_plateau(base_url, token, timeout, rows, prev_size, refresh_token,
                                        strict=strict)
            return rows
        # n == size: the list may be longer than requested
        if size >= max_page_size:
            return _resolve_plateau(base_url, token, timeout, rows, size, refresh_token,
                                    reason=f"max_page_size={max_page_size} reached", strict=strict)
        prev_n, prev_size = n, size
        size = min(size * 2, max_page_size)


# --------------------------------------------------------------------------- output
def emit(rows: list[dict], out_path: str | None) -> None:
    lines = [(r.get("dNSHostName") or r.get("name") or "").strip() for r in rows]
    text = "\n".join(l for l in lines if l) + "\n" if any(lines) else ""
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {len(rows)} computers -> {out_path}", file=sys.stderr)
    else:
        sys.stdout.write(text)


def main() -> int:
    ap = argparse.ArgumentParser(description="Export all RED ADM computer DNS names, one per line.")
    ap.add_argument("--base-url", default=None,
                    help="RED ADM base URL (or env REDADM_URL; or found in .env)")
    ap.add_argument("-o", "--out", help="output file (default: stdout)")
    ap.add_argument("--page-size", type=int, default=10000,
                    help="rows to request first; doubles automatically if the server returns exactly that many (default 10000)")
    ap.add_argument("--max-page-size", type=int, default=1_000_000,
                    help="do not ask for more rows than this in one request (default 1000000)")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--access-token", default=None,
                    help="token directly (or env REDADM_ACCESS_TOKEN; or found in .env)")
    ap.add_argument("--refresh-token", default=None,
                    help="refresh token directly (or env REDADM_REFRESH_TOKEN; or found in .env)")
    ap.add_argument("--env-file", metavar="FILE", default=None,
                    help="read tokens from this .env (default: search .env in cwd/parents and script dir/parents)")
    ap.add_argument("--no-browser", action="store_true", help="never borrow tokens from the browser")
    ap.add_argument("--strict", action="store_true",
                    help="fail with exit code 1 when completeness of the computer list cannot be confirmed")
    ap.add_argument("--sort", action="store_true", help="sort rows by name")
    args = ap.parse_args()

    try:
        args.base_url, url_src = resolve_base_url(args.base_url, args.env_file)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not args.base_url:
        print("error: no RED ADM URL (pass --base-url, set REDADM_URL, or put REDADM_URL in .env)",
              file=sys.stderr)
        return 2
    if url_src:
        print(f"URL from {url_src}", file=sys.stderr)

    # precedence: CLI flag > environment variable > .env file > browser tab
    token, refresh = args.access_token, args.refresh_token
    if not token:
        token = os.environ.get("REDADM_ACCESS_TOKEN") or os.environ.get("REDADM_TOKEN")
    if not refresh:
        refresh = os.environ.get("REDADM_REFRESH_TOKEN")
    if not token or not refresh:
        try:
            ea, er, src = load_tokens_from_env(args.env_file)
        except FileNotFoundError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        token = token or ea
        refresh = refresh or er
        if src and (ea or er):
            print(f"tokens from {src}", file=sys.stderr)
    if not token and refresh:
        try:
            token = refresh_access(args.base_url, refresh, args.timeout)
        except Exception as e:  # noqa: BLE001
            print(f"error: token refresh failed: {e}", file=sys.stderr)
            return 1
    if not token or not refresh:
        if not args.no_browser:
            try:
                bt, br = tokens_from_browser(args.base_url)
                token = token or bt
                refresh = refresh or br
            except Exception as e:  # noqa: BLE001
                if not token:
                    print(f"error: {e}", file=sys.stderr)
                    return 2
    if not token:
        print("error: no access token (pass --access-token, set REDADM_ACCESS_TOKEN, or put it in .env)",
              file=sys.stderr)
        return 2

    try:
        rows = fetch_all_computers(args.base_url, token, args.timeout, args.page_size, refresh,
                                   max_page_size=args.max_page_size, strict=args.strict)
    except IncompleteListError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.sort:
        rows.sort(key=lambda r: (r.get("name") or r.get("dNSHostName") or "").lower())
    emit(rows, args.out)
    if not args.out:
        print(f"({len(rows)} computers)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

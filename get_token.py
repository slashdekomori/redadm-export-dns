#!/usr/bin/env python3
"""Get a RED ADM access token (and refresh token) in three ways:

1. from the logged-in browser tab (via the `browse` CLI)
2. by logging in with username + password                      [-u USER]
3. by exchanging a refresh token                                [--refresh-token / .env]

Where the refresh token comes from (first match wins):
  --refresh-token TOKEN  >  REDADM_REFRESH_TOKEN env var  >  .env  >  browser

The .env search looks for REDADM_REFRESH_TOKEN / REDADM_ACCESS_TOKEN (also
REDADM_REFRESH / REDADM_TOKEN) in the current directory and its parents, then
in the script's directory and its parents -- or a file given with --env-file.

Examples:
  ./get_token.py                              # access token (browser, or .env refresh)
  ./get_token.py --field json                 # both tokens as JSON
  ./get_token.py --save tokens.json           # save both tokens to a JSON file
  ./get_token.py --save-env .env              # write REDADM_ACCESS_TOKEN etc. into .env
  ./get_token.py --env-file ~/.env.redadm     # use a specific .env
  ./get_token.py -u <username>                # prompt for password, log in, print access token
  REDADM_PASSWORD=... ./get_token.py -u admin
  ./get_token.py --field env                  # shell exports for redadm_computers.py --no-browser

Login flow (what the web app does):
  POST /accounts/login_user/  {"username", "password"}   -> sets session cookie
  POST /api-token-auth/       {"username", "password"}   -> {"access", "refresh"}
"""
from __future__ import annotations

import argparse
import getpass
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from redadm_computers import load_tokens_from_env, refresh_access, resolve_base_url, tokens_from_browser


def post_json(url: str, payload: dict, opener: urllib.request.OpenerDirector | None = None,
              timeout: float = 30.0) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*"}
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    op = opener or urllib.request.build_opener()
    try:
        with op.open(req, timeout=timeout) as r:
            body = r.read().decode() or "{}"
            return r.status, json.loads(body)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"detail": body[:300]}


def login(base_url: str, username: str, password: str, timeout: float = 30.0) -> dict:
    base = base_url.rstrip("/")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    # step 1: session login (the web UI does this before asking for tokens)
    status, data = post_json(f"{base}/accounts/login_user/", {"username": username, "password": password},
                             opener=opener, timeout=timeout)
    if isinstance(data, dict) and data.get("errors"):
        msg = data["errors"]
        raise RuntimeError(f"login failed ({status}): {msg}")

    # step 2: exchange credentials for JWT pair
    status, data = post_json(f"{base}/api-token-auth/", {"username": username, "password": password},
                             timeout=timeout)
    if status >= 400 or not data.get("access"):
        raise RuntimeError(f"token request failed ({status}): {data.get('detail') or data}")
    return {"accessToken": data["access"], "refreshToken": data.get("refresh", "")}


def save_tokens_to_env(path: str, access: str, refresh: str | None) -> None:
    """Upsert REDADM_ACCESS_TOKEN / REDADM_REFRESH_TOKEN in a .env, keeping other lines."""
    p = Path(path).expanduser()
    updates = {"REDADM_ACCESS_TOKEN": access}
    if refresh:
        updates["REDADM_REFRESH_TOKEN"] = refresh
    lines = p.read_text(encoding="utf-8").splitlines() if p.is_file() else []
    out: list[str] = []
    done: set[str] = set()
    for raw in lines:
        line = raw.strip()
        body = line[len("export "):].strip() if line.startswith("export ") else line
        key = body.partition("=")[0].strip() if ("=" in body and not body.startswith("#")) else None
        if key in updates:
            if key not in done:
                out.append(f"{key}={updates[key]}")
                done.add(key)
            continue  # drop duplicate definitions of keys we're updating
        out.append(raw)
    for k, v in updates.items():
        if k not in done:
            out.append(f"{k}={v}")
    p.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(p, 0o600)
    print(f"saved tokens -> {p}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description="Get a RED ADM access token.")
    ap.add_argument("--base-url", default=None,
                    help="RED ADM base URL (or env REDADM_URL; or found in .env)")
    ap.add_argument("-u", "--user", "--username", dest="user", help="log in with this username instead of the browser/.env")
    ap.add_argument("-p", "--password", default=os.environ.get("REDADM_PASSWORD"),
                    help="password for --user (default: prompt; or env REDADM_PASSWORD)")
    ap.add_argument("--refresh-token", default=None,
                    help="exchange this refresh token for a new access token (also env REDADM_REFRESH_TOKEN / .env)")
    ap.add_argument("--env-file", metavar="FILE", default=None,
                    help="read tokens from this .env (default: search .env in cwd/parents and script dir/parents)")
    ap.add_argument("--field", choices=["access", "refresh", "json", "env"], default="access",
                    help="what to print (default: access token)")
    ap.add_argument("--save", metavar="FILE", help="also save accessToken/refreshToken JSON to FILE")
    ap.add_argument("--save-env", metavar="FILE", help="write REDADM_ACCESS_TOKEN / REDADM_REFRESH_TOKEN into this .env")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--no-browser", action="store_true")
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

    access = refresh = None
    if args.user:
        password = args.password
        if password is None:
            if not sys.stdin.isatty():
                print("error: --user needs --password / REDADM_PASSWORD when not interactive", file=sys.stderr)
                return 2
            password = getpass.getpass(f"Password for {args.user}: ")
        try:
            tok = login(args.base_url, args.user, password, args.timeout)
        except Exception as e:  # noqa: BLE001
            print(f"error: {e}", file=sys.stderr)
            return 1
        access, refresh = tok["accessToken"], tok["refreshToken"]
    else:
        # refresh token: flag > env var > .env
        rt = args.refresh_token or os.environ.get("REDADM_REFRESH_TOKEN")
        env_access = env_refresh = None
        if not rt:
            try:
                env_access, env_refresh, env_path = load_tokens_from_env(args.env_file)
            except FileNotFoundError as e:
                print(f"error: {e}", file=sys.stderr)
                return 2
            rt = env_refresh
        if rt:
            try:
                access = refresh_access(args.base_url, rt, args.timeout)
            except Exception as e:  # noqa: BLE001
                print(f"error: refresh failed: {e}", file=sys.stderr)
                return 1
            refresh = rt
        elif env_access:
            access, refresh = env_access, env_refresh
        elif args.no_browser:
            print("error: --no-browser needs --user, --refresh-token, or a token in .env", file=sys.stderr)
            return 2
        else:
            try:
                access, refresh = tokens_from_browser(args.base_url)
            except Exception as e:  # noqa: BLE001
                print(f"error: {e}", file=sys.stderr)
                return 2
            if not access:
                print("error: no accessToken in the browser's localStorage['auth']", file=sys.stderr)
                return 1

    if args.save:
        with open(args.save, "w", encoding="utf-8") as f:
            json.dump({"accessToken": access, "refreshToken": refresh}, f, indent=2)
            f.write("\n")
        os.chmod(args.save, 0o600)
        print(f"saved tokens -> {args.save}", file=sys.stderr)
    if args.save_env:
        save_tokens_to_env(args.save_env, access, refresh)

    if args.field == "access":
        print(access)
    elif args.field == "refresh":
        print(refresh or "")
    elif args.field == "json":
        print(json.dumps({"accessToken": access, "refreshToken": refresh}, indent=2))
    elif args.field == "env":
        print(f'export REDADM_ACCESS_TOKEN="{access}"')
        print(f'export REDADM_REFRESH_TOKEN="{refresh or ""}"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

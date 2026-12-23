from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from xop.browser import BrowserSession, is_allowed_cookie_domain
from xop.config import load_config


def _normalize_same_site(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip().lower()
    if s in ("no_restriction", "none"):
        return "None"
    if s == "lax":
        return "Lax"
    if s == "strict":
        return "Strict"
    return None


def load_and_filter_cookies(json_path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("cookies"), list):
        items = raw["cookies"]
    elif isinstance(raw, list):
        items = raw
    else:
        raise ValueError("Unsupported cookie JSON format; expected a list of cookie objects")

    filtered: list[dict[str, Any]] = []
    names: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain", ""))
        name = str(item.get("name", ""))
        value = item.get("value")
        if not name or value is None:
            continue
        if not is_allowed_cookie_domain(domain):
            continue

        cookie: dict[str, Any] = {
            "name": name,
            "value": str(value),
            "domain": domain,
            "path": str(item.get("path") or "/"),
            "secure": bool(item.get("secure", True)),
            "httpOnly": bool(item.get("httpOnly", False)),
        }
        exp = item.get("expirationDate", item.get("expires"))
        if isinstance(exp, (int, float)) and exp > 0:
            cookie["expires"] = float(exp)
        same_site = _normalize_same_site(item.get("sameSite"))
        if same_site:
            cookie["sameSite"] = same_site

        filtered.append(cookie)
        names.append(name)

    return filtered, sorted(set(names))


async def run_import(cookie_file: Path, config_path: str | None, keep_file: bool) -> int:
    if not cookie_file.exists():
        print(f"ERROR: cookie file not found: {cookie_file}")
        return 2

    cookies, names = load_and_filter_cookies(cookie_file)
    print(f"Filtered x.com/twitter.com cookie names ({len(names)}): {', '.join(names)}")

    if "auth_token" not in names:
        print("ERROR: missing auth_token cookie — please export from a logged-in x.com browser tab.")
        return 3

    cfg = load_config(config_path)
    session = BrowserSession(cfg)
    try:
        await session.add_cookies(cookies)
        handle = await session.read_handle(force=True)
        if not handle:
            print("ERROR: cookies imported, but could not verify @handle on x.com/home (login or verification required).")
            return 4

        print(f"SUCCESS: logged in as @{handle}")
        if cfg.normalized_account and handle.lower() != cfg.normalized_account.lower():
            print(
                f"WARNING: browser @handle (@{handle}) does not match config account (@{cfg.normalized_account}). "
                "Keeping cookie file deleted status safe — please check your config!"
            )
            return 5

        if not keep_file:
            os.remove(cookie_file)
            print(f"Deleted temporary cookie file: {cookie_file}")
        return 0
    finally:
        await session.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import X session cookies into the persistent CDP browser and remove the file."
    )
    parser.add_argument("cookie_file", help="Path to Cookie-Editor JSON file (e.g. /tmp/cookies.json)")
    parser.add_argument("--config", default=None, help="Path to config YAML")
    parser.add_argument("--keep-file", action="store_true", help="Do not delete cookie file after import")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run_import(Path(args.cookie_file), args.config, args.keep_file)))


if __name__ == "__main__":
    main()

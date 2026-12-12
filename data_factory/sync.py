"""Pull the Lio portal into data/portal/ and load it into the store.

python -m data_factory.sync [--once] [--no-llm] [--interval SECONDS]

Without LIO_TOKEN, or when the portal is unreachable, it loads the last portal copy if there is one,
else DATA_ROOT (default data/acme). Idempotent: unchanged files are not downloaded, unchanged records not written.
"""
from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin

import httpx
from dotenv import load_dotenv

from data_factory.loaders import run_loaders
from data_factory.store import Store

log = logging.getLogger("data_factory.sync")

DEFAULT_PORTAL = "https://start-hack-portal-cxh3crbdaef2f8gt.westeurope-01.azurewebsites.net"
PORTAL_DIR = Path("data/portal")


def safe_path(root: Path, name: str) -> Path | None:
    """Portal file names are untrusted: refuse absolute paths and '..' so a download cannot leave root."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if not parts or parts[0] == "/" or ".." in parts:
        return None
    return root.joinpath(*parts)


def pull_portal(store: Store, base: str, token: str, dest: Path = PORTAL_DIR) -> int:
    """Download files whose checksum changed. Returns how many were downloaded. Raises httpx.HTTPError if unreachable."""
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=base, headers=headers, timeout=60, follow_redirects=True) as client:
        resp = client.get("/api/v1/files")
        resp.raise_for_status()
        listing = resp.json()
        files = listing.get("files", listing.get("items", [])) if isinstance(listing, dict) else listing
        downloaded = 0
        for f in files:
            if not isinstance(f, dict):
                continue
            name = f.get("path") or f.get("name") or f.get("filename")
            checksum = str(f.get("checksum") or f.get("sha256") or f.get("md5") or "")
            url = f.get("url") or f.get("download_url")
            target = safe_path(dest, name) if name else None
            if not target or not url:
                log.warning("skipping portal entry %r", f)
                continue
            key = f"portal:checksum:{name}"
            if checksum and store.get_meta(key) == checksum and target.exists():
                continue
            data = client.get(urljoin(base + "/", url)).content
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(target)  # atomic, so a crash never leaves a half-written file looking complete
            store.set_meta(key, checksum)
            downloaded += 1
        return downloaded


def sync_once(store: Store, use_llm: bool) -> dict[str, int]:
    token = os.environ.get("LIO_TOKEN")
    root = Path(os.environ.get("DATA_ROOT", "data/acme"))
    if token:
        base = os.environ.get("LIO_PORTAL_URL", DEFAULT_PORTAL).rstrip("/")
        try:
            n = pull_portal(store, base, token)
            log.info("portal: %d files downloaded", n)
            root = PORTAL_DIR
        except (httpx.HTTPError, ValueError) as e:
            log.warning("portal unreachable (%s)", e)
            if PORTAL_DIR.is_dir() and any(PORTAL_DIR.iterdir()):
                root = PORTAL_DIR
    log.info("loading %s", root)
    return run_loaders(root, store, use_llm=use_llm)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--interval", type=int, default=300)
    args = ap.parse_args()
    store = Store(os.environ.get("SUPERPOWER_DB", "superpower.db"))
    while True:
        print(sync_once(store, use_llm=not args.no_llm), flush=True)
        if args.once:
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()

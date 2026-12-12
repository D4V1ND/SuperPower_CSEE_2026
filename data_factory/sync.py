"""Mirror the Lio customer portal into data/portal/.

    python -m data_factory.sync            sync once
    python -m data_factory.sync --every 5  sync every 5 minutes

Token: LIO_TOKEN=<team token from portal Settings> in .env (repo root) or in the environment.
Before a file is replaced or removed, its old copy goes to data/portal-history/<sync time>/<path>.
Every new, changed or removed file adds one JSON line to data/portal-changes.jsonl.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

BASE = "https://start-hack-portal-cxh3crbdaef2f8gt.westeurope-01.azurewebsites.net"
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


SETTINGS = DATA / "settings.json"   # what a person saved on the Settings tab (git-ignored with data/)


def settings():
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def env(name):
    """A setting saved on the Settings tab, else the environment, else .env in the repo root, else None."""
    if settings().get(name):
        return settings()[name]
    if os.environ.get(name):
        return os.environ[name]
    path = ROOT / ".env"
    for line in path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []:  # -sig: Notepad/PowerShell BOM
        key, _, value = line.partition("=")
        if key.strip() == name:
            return value.strip().strip("'\"")
    return None



def data_path(name, default):
    """A file setting such as CLAIMS_DB: relative paths are relative to the repo, not to where the command runs."""
    p = Path(env(name) or default)
    return p if p.is_absolute() else ROOT / p

def token():
    return env("LIO_TOKEN") or sys.exit("No LIO_TOKEN: put LIO_TOKEN=<team token from portal Settings> in .env")


def get(url, tok):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sync(base=None, data=DATA, tok=None):
    """Bring data/portal/ in line with the portal; return the list of changes it logged."""
    base, tok = (base or env("DATA_API_URL") or BASE).rstrip("/"), tok or token()
    mirror = (data / "portal").resolve()
    now = datetime.now().astimezone()
    old_dir = data / "portal-history" / now.strftime("%Y-%m-%dT%H%M%S.%f")
    listed = json.loads(get(f"{base}/api/v1/files", tok))["files"]
    if not listed:  # a half-finished Lio resync must not look like "every file removed"
        raise RuntimeError("portal listed no files, nothing changed")
    changes, seen = [], set()

    def record(rel, kind, old, new, path):
        old_copy = None
        if old:
            dest = old_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            old_copy = dest.relative_to(data.parent).as_posix()
        return {"time": now.isoformat(timespec="seconds"), "path": rel, "kind": kind,
                "old_sha256": old, "new_sha256": new, "old_copy": old_copy}

    def log(entry):
        changes.append(entry)
        with (data / "portal-changes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    for f in listed:
        rel = f["path"]
        path = (mirror / rel).resolve()
        if not path.is_relative_to(mirror):
            print(f"refused path outside data/portal: {rel}")
            continue
        seen.add(path)
        old = sha256(path) if path.exists() else None
        if old == f["sha256"]:
            continue
        # Build the URL ourselves: the token must only ever go to BASE, not to a URL the server hands us.
        body = get(f"{base}/api/v1/files/{quote(rel)}", tok)
        if hashlib.sha256(body).hexdigest() != f["sha256"]:
            print(f"download did not match its fingerprint, kept old copy: {rel}")
            continue
        entry = record(rel, "changed" if old else "new", old, f["sha256"], path)
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(path.name + ".part")
        part.write_bytes(body)
        os.replace(part, path)  # one step: readers see the old file or the new one, never half
        log(entry)

    for path in list(mirror.rglob("*")) if mirror.exists() else []:
        if path.is_file() and path.suffix != ".part" and path.resolve() not in seen:
            rel = path.relative_to(mirror).as_posix()
            entry = record(rel, "removed", sha256(path), None, path)
            path.unlink()
            log(entry)

    counts = Counter(c["kind"] for c in changes)
    print(f"{now:%H:%M:%S} {counts['new']} new, {counts['changed']} changed, {counts['removed']} removed")
    return changes


def main():
    ap = argparse.ArgumentParser(description="Mirror the Lio portal into data/portal/.")
    ap.add_argument("--every", type=float, metavar="MINUTES", help="keep syncing every MINUTES")
    args = ap.parse_args()
    tok = token()
    while True:
        try:
            sync(tok=tok)
        except (OSError, RuntimeError) as e:  # network down, file locked by Excel, empty listing ...
            if getattr(e, "code", None) == 401:
                raise SystemExit("Portal says 401: LIO_TOKEN is missing or wrong, see portal Settings")
            if not args.every:
                raise
            print(f"sync failed, retrying in {args.every:g} min: {e}")
        if not args.every:
            break
        time.sleep(args.every * 60)


if __name__ == "__main__":
    main()

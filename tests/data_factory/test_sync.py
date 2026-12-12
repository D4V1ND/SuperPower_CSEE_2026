"""pytest tests/data_factory/test_sync.py: checks sync.py against a tiny fake portal on localhost (no real data, no real portal)."""
import hashlib
import json
import tempfile
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from data_factory import sync

FILES = {}   # path -> bytes the fake portal serves
BAD = set()  # paths whose download gets corrupted


class Portal(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer test-token":
            return self.send_error(401)
        if self.path == "/api/v1/files":
            # The listed url points nowhere: sync must build download URLs itself.
            body = json.dumps({"files": [{"path": p, "bytes": len(b), "sha256": hashlib.sha256(b).hexdigest(),
                                          "url": f"http://127.0.0.1:9/{p}"} for p, b in FILES.items()]}).encode()
        else:
            p = unquote(self.path.removeprefix("/api/v1/files/"))
            body = FILES[p] + (b"corrupt" if p in BAD else b"")
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def demo():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Portal)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        po, oc = data / "portal/acme/erp/po.csv", data / "portal/suppliers/S1/oc 1.pdf"

        def run():
            return {(c["path"], c["kind"]) for c in sync.sync(base, data, "test-token")}

        FILES.update({"acme/erp/po.csv": b"v1", "suppliers/S1/oc 1.pdf": b"pdf"})
        assert run() == {("acme/erp/po.csv", "new"), ("suppliers/S1/oc 1.pdf", "new")}
        assert po.read_bytes() == b"v1" and oc.read_bytes() == b"pdf"
        assert run() == set(), "unchanged files must not be downloaded again"

        FILES["acme/erp/po.csv"] = b"v2"
        del FILES["suppliers/S1/oc 1.pdf"]
        assert run() == {("acme/erp/po.csv", "changed"), ("suppliers/S1/oc 1.pdf", "removed")}
        assert po.read_bytes() == b"v2" and not oc.exists()
        history = sorted(p.read_bytes() for p in (data / "portal-history").rglob("*") if p.is_file())
        assert history == [b"pdf", b"v1"], history

        FILES["acme/erp/po.csv"] = b"v3"
        BAD.add("acme/erp/po.csv")
        assert run() == set() and po.read_bytes() == b"v2", "a corrupt download must not replace the file"

        BAD.clear()
        FILES["../escape.txt"] = b"x"
        assert run() == {("acme/erp/po.csv", "changed")}
        assert not (data / "escape.txt").exists(), "paths outside data/portal must be refused"

        log = [json.loads(line) for line in (data / "portal-changes.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(log) == 5 and all((Path(tmp) / e["old_copy"]).exists() for e in log if e["old_copy"])

        try:
            sync.sync(base, data, "wrong-token")
            raise AssertionError("a wrong token must fail")
        except urllib.error.HTTPError as e:
            assert e.code == 401
    srv.shutdown()
    print("test_sync: all checks passed")


def test_sync():
    demo()


if __name__ == "__main__":
    demo()

"""Neon persistence adapter for the existing football_cloud.py gateway.

No model changes. Run --seed on Windows, --serve on Render. Only the
authenticated cloud cycle writes new forecast/results data; no booking.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing
import gc
import getpass
import hashlib
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit, unquote, parse_qs
import zipfile
import zlib

import football_cloud as fc

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
TABLE = "public.football_cloud_files_v1"
LOCK = 48676212280421
MAX_RAW = 160 * 1024**2
MAX_STORED = 45 * 1024**2
MAX_FILE = 80 * 1024**2
MARKER = ".neon-cloud-cache-v1"
PREVIEWS = frozenset(("/prediction-preview", "/connection-check"))
HEX = re.compile(r"[a-f0-9]{64}\Z")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def pack(raw):
    if len(raw) > MAX_FILE:
        raise ValueError("Individual file limit exceeded")
    return (len(raw), sha(raw), zlib.compress(raw, 6))


def unpack(size, digest, payload):
    if not isinstance(size, int) or not 0 <= size <= MAX_FILE or not HEX.fullmatch(digest):
        raise ValueError("Invalid snapshot metadata")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(bytes(payload), size + 1)
    if len(raw) != size or not decoder.eof or decoder.unused_data or sha(raw) != digest:
        raise ValueError("Snapshot integrity failure")
    return raw


def valid_path(rel):
    return isinstance(rel, str) and fc.eligible(rel) and ":" not in rel and rel == Path(rel).as_posix() and not any(x in ("", ".", "..") for x in rel.split("/"))


def check_limits(rows):
    # rows: path -> (raw length, digest, compressed length)
    if len(rows) > 2000 or sum(r[0] for r in rows.values()) > MAX_RAW or sum(r[2] for r in rows.values()) > MAX_STORED:
        raise ValueError("Cloud archive capacity guard exceeded")
    if any(not valid_path(p) or not 0 <= r[0] <= MAX_FILE or not HEX.fullmatch(r[1]) or r[2] < 0 for p, r in rows.items()):
        raise ValueError("Invalid archive metadata")


def archive_files(path):
    with zipfile.ZipFile(path) as z:
        info = z.infolist()
        names = [i.filename for i in info]
        if len(names) != len(set(names)) or len(names) > 2001 or sum(i.file_size for i in info) > MAX_RAW + 1024**2:
            raise ValueError("Unsafe archive")
        if z.getinfo("manifest.json").file_size > 1024**2:
            raise ValueError("Manifest too large")
        manifest = json.loads(z.read("manifest.json"))
        if not isinstance(manifest, dict) or "real_football.db" not in manifest or set(names) != {"manifest.json", *("data/" + p for p in manifest)}:
            raise ValueError("Manifest mismatch")
        rows = {}
        with tempfile.TemporaryDirectory() as tmp:
            for p, m in manifest.items():
                if not valid_path(p) or not isinstance(m, dict) or not 0 <= m["size"] <= MAX_FILE:
                    raise ValueError("Unsafe path or size")
                if z.getinfo("data/" + p).file_size != m["size"]:
                    raise ValueError("File size mismatch")
                raw = z.read("data/" + p)
                row = pack(raw)
                if row[:2] != (m["size"], m["sha256"]):
                    raise ValueError("File hash mismatch")
                if p in fc.DB_FILES:
                    dest = Path(tmp) / p
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)
                    fc.integrity(dest)
                rows[p] = row
        check_limits({p: (r[0], r[1], len(r[2])) for p, r in rows.items()})
        return rows


def connect(prompt=False):
    import pg8000.native
    value = os.getenv("DATABASE_URL_UNPOOLED", "") or os.getenv("DATABASE_URL", "")
    if not value and prompt:
        value = getpass.getpass("Neon connection string (hidden): ").strip()
    u = urlsplit(value)
    if u.scheme not in ("postgres", "postgresql") or not u.hostname or not u.username or not u.password or not u.path.strip("/") or "-pooler." in u.hostname:
        raise ValueError("Use the direct DATABASE_URL_UNPOOLED Neon connection string")
    return pg8000.native.Connection(
        user=unquote(u.username), password=unquote(u.password), host=u.hostname,
        port=u.port or 5432, database=unquote(u.path.lstrip("/")),
        ssl_context=ssl.create_default_context(), timeout=40)


@contextmanager
def transaction(prompt=False):
    c = connect(prompt)
    try:
        c.run("BEGIN")
        c.run("SET LOCAL lock_timeout = '10s'")
        c.run("SET LOCAL statement_timeout = '40s'")
        if not c.run("SELECT pg_try_advisory_xact_lock(:k)", k=LOCK)[0][0]:
            raise RuntimeError("Cloud operation already in progress")
        c.run("CREATE TABLE IF NOT EXISTS " + TABLE + " (path TEXT PRIMARY KEY, raw_size BIGINT NOT NULL, sha256 TEXT NOT NULL, payload BYTEA NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        yield c
        c.run("COMMIT")
    except BaseException:
        try:
            c.run("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()


def inventory(c):
    rows = {p: (int(n), h, int(s)) for p, n, h, s in c.run("SELECT path,raw_size,sha256,octet_length(payload) FROM " + TABLE)}
    check_limits(rows)
    return rows


def put(c, p, row):
    n, h, payload = row
    c.run("INSERT INTO " + TABLE + " (path,raw_size,sha256,payload) VALUES (:p,:n,:h,:b) ON CONFLICT(path) DO UPDATE SET raw_size=EXCLUDED.raw_size,sha256=EXCLUDED.sha256,payload=EXCLUDED.payload,updated_at=now()", p=p, n=n, h=h, b=payload)


def seed(path):
    rows = archive_files(path)
    with transaction(True) as c:
        current = inventory(c)
        if current and {p: r[:2] for p, r in current.items()} != {p: r[:2] for p, r in rows.items()}:
            raise ValueError("Neon already has a different snapshot; refusing overwrite")
        if not current:
            for p, row in rows.items():
                put(c, p, row)
    print("Neon seed verified:", len(rows), "files;", round(sum(len(r[2]) for r in rows.values()) / 1024**2, 2), "MiB compressed")


def verify():
    with transaction(True) as c:
        rows = inventory(c)
        if "real_football.db" not in rows:
            raise ValueError("Seed not imported")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "real_football.db"
            n, h, b = c.run("SELECT raw_size,sha256,payload FROM " + TABLE + " WHERE path='real_football.db'")[0]
            p.write_bytes(unpack(n, h, b))
            fc.integrity(p)
    print("Verified main database; stored files:", len(rows), "| compressed MiB:", round(sum(r[2] for r in rows.values()) / 1024**2, 2))


def local_files():
    result = {}
    for p in DATA.rglob("*"):
        rel = p.relative_to(DATA).as_posix()
        if p.is_symlink():
            raise ValueError("Unexpected symlink in cache")
        if p.is_file() and valid_path(rel):
            result[rel] = p
    return result


def hydrate(c, remote):
    if "real_football.db" not in remote:
        raise ValueError("Neon seed missing")
    gc.collect()
    for p in DATA.rglob("*"):
        if p.is_file() and p.name.endswith(("-wal", "-shm", "-journal")):
            p.unlink()
    for rel, p in local_files().items():
        if rel not in remote:
            p.unlink()
    for rel, (size, digest, _) in remote.items():
        p = DATA / rel
        if p.is_file() and p.stat().st_size == size and fc.digest(p) == digest:
            continue
        n, h, b = c.run("SELECT raw_size,sha256,payload FROM " + TABLE + " WHERE path=:p", p=rel)[0]
        raw = unpack(n, h, b)
        p.parent.mkdir(parents=True, exist_ok=True)
        temp = p.with_name("." + p.name + ".hydrate")
        temp.write_bytes(raw)
        temp.replace(p)
    (DATA / fc.READY).write_text("Verified Neon cache\n")


def persist(c, remote):
    gc.collect()
    files = local_files()
    # Only local SQLite connections belonging to this completed operation exist.
    for rel, p in files.items():
        if rel in fc.DB_FILES:
            with closing(sqlite3.connect(p, timeout=5)) as db:
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
                    raise RuntimeError("SQLite checkpoint busy")
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("SQLite integrity check failed")
                if Path(str(p) + "-journal").exists():
                    raise RuntimeError("SQLite rollback journal still active")
    # No durable file is deleted automatically.
    combined = dict(remote)
    changed = {}
    for rel, p in files.items():
        n = p.stat().st_size
        if n > MAX_FILE:
            raise ValueError("Snapshot file too large")
        h = fc.digest(p)
        if rel in remote and remote[rel][:2] == (n, h):
            continue
        row = pack(p.read_bytes())
        if row[:2] != (n, h):
            raise RuntimeError("Snapshot changed during save")
        changed[rel] = row
        combined[rel] = (n, h, len(row[2]))
    check_limits(combined)
    for rel, row in changed.items():
        put(c, rel, row)
    return len(changed)


def install():
    p = ROOT / "requirements.txt"
    old = p.read_text(encoding="utf-8")
    if not any(re.match(r"^pg8000(?:[=<>!~\[]|\s|$)", x.strip()) for x in old.splitlines()):
        p.write_text(old.rstrip() + "\npg8000==1.31.8\n", encoding="utf-8")
    print("Requirements ready. Existing Vercel app.py remains unchanged.")


def cycle():
    # Fresh fixtures, then historical results, then V3 and V4 immutable paper grades.
    # Isolate SQLite handles and bound the subprocess lifetime.
    code = """from pathlib import Path
from src.collector import collect
import paper_dashboard_v4_repaired as d
import over15_consensus_v3 as g
import over15_accuracy_monitor_v4 as m
try:
    r = collect(None)
except Exception:
    raise SystemExit(21)
print('Fixture collection:', r['saved'], flush=True)
if not r['saved'] or not r['odds_upserts']: raise SystemExit(22)
status = d.results_refresh(Path.cwd())
if status.startswith('Refresh failed'): raise SystemExit(23)
t=g.now(); db=Path.cwd()/'data'/'real_football.db'
g.track(Path.cwd(),db,t,g.state(db,t))
m.cycle()
"""
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
    if r.returncode:
        reason = {21: "Provider collection failed", 22: "No usable current fixtures or odds", 23: "Results source refresh failed"}.get(r.returncode, "Paper research cycle failed")
        print(reason, flush=True)
        raise RuntimeError("Collection or grading failed; previous Neon snapshot retained")


def handler():
    import paper_dashboard_v4_repaired as d
    import over15_accuracy_monitor_v4 as m
    c = d.v3.Centre(ROOT)
    c.startup_hashes = d.fingerprints(ROOT)
    d.dependencies()
    original = d.professional_layout
    def layout(body, route, query, theme):
        html = original(body, route, query, theme)
        return html.replace("</nav>", '<a href="/over15-intelligence">Over 1.5 Intelligence</a></nav>', 1)
    d.professional_layout = layout
    base = d.handler(c, fc.LOCAL_PORT)
    class Local(base):
        def do_GET(self):
            if urlsplit(self.path).path != "/over15-intelligence":
                return super().do_GET()
            if not self.valid_host():
                return self.send_body(403, "Forbidden host", "text/plain")
            try:
                q = parse_qs(urlsplit(self.path).query, max_num_fields=4)
                day = q.get("day", ["today"])
                if day not in (["today"], ["tomorrow"]):
                    raise ValueError("Choose today or tomorrow")
                self.send_body(200, m.page(c, day[0]))
            except Exception:
                self.send_body(409, "Over 1.5 dashboard unavailable", "text/plain")
        def send_body(self, status, body, kind="text/html; charset=utf-8"):
            if kind.startswith("text/html") and isinstance(body, str):
                banner = '<p style="padding:12px;background:#fff4cb;color:#392b04">Cloud research: manual previews available. Fixture collection and paper grading run through the authenticated cloud job. Local-only operations and booking are disabled.</p>'
                body = re.sub(r"(<body[^>]*>)", lambda x:x.group(1)+banner, body, count=1, flags=re.I)
            return super().send_body(status, body, kind)
    return Local


def serve():
    key = os.getenv("ENGINE_GATEWAY_KEY", "")
    if not fc.good_secret(key):
        raise ValueError("Set ENGINE_GATEWAY_KEY (32+ characters)")
    if os.name != "posix" or os.getenv("RENDER", "").lower() != "true":
        raise ValueError("Cloud serve is restricted to Render; do not run on the Windows master")
    if DATA.is_symlink():
        raise ValueError("Unexpected cache symlink")
    DATA.mkdir(exist_ok=True)
    if any(DATA.iterdir()) and not (DATA / MARKER).is_file():
        raise ValueError("Refusing to overwrite a pre-existing data directory")
    (DATA / MARKER).write_text("Disposable cache; Neon is authoritative\n")
    os.environ["TZ"] = "Africa/Lagos"
    time.tzset()
    os.environ["DATABASE_PATH"] = str(DATA / "real_football.db")
    parent = fc.gateway_handler(key)
    local = None
    class Gateway(parent):
        def send(self, status, body, headers=()):
            if getattr(self, "buffering", False):
                self.reply = (status, body, headers)
                return
            return super().send(status, body, headers)
        def forward(self, method):
            nonlocal local
            values = self.headers.get_all("X-Engine-Gateway-Key", [])
            if len(values) != 1 or not fc.equal(values[0], key):
                return self.send(403, "Forbidden")
            route = urlsplit(self.path).path
            if method == "POST" and route not in PREVIEWS and self.path != "/cloud-cycle":
                return self.send(409, "Cloud operation unavailable. Use the authenticated cloud-cycle job; local-only actions and booking are disabled.")
            if method == "GET" and route not in fc.GET_ROUTES:
                return self.send(404, "Unavailable")
            try:
                with transaction() as db:
                    remote = inventory(db)
                    hydrate(db, remote)
                    if method == "POST" and self.path == "/cloud-cycle":
                        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0":
                            raise ValueError("Cloud cycle accepts no request body")
                        cycle()
                        changed = persist(db, remote)
                        result = (200, "Cloud cycle committed to Neon. Updated files: " + str(changed), ())
                    else:
                        if local is None:
                            local = handler()
                        # Exactly one loopback HTTP request. No autonomous workers.
                        with HTTPServer(("127.0.0.1", fc.LOCAL_PORT), local) as server:
                            server.timeout = 3
                            t = threading.Thread(target=server.handle_request)
                            t.start()
                            self.buffering = True
                            self.reply = None
                            try:
                                super().forward(method)
                            finally:
                                self.buffering = False
                                t.join()
                        if self.reply is None or self.reply[0] >= 400:
                            raise ValueError("Original dashboard request unsuccessful")
                        result = self.reply
                        persist(db, remote)
                return self.send(*result)
            except Exception as exc:
                # Never log credentials, query strings, provider payloads or tokens.
                print("Cloud operation not confirmed:", type(exc).__name__, flush=True)
                return self.send(503, "Cloud operation not confirmed. Previous committed Neon data is retained unless a commit completed; retry a read to verify. Check Render logs.")
    # Single process, serialized HTTP requests. Neon lock protects overlapping instances.
    with HTTPServer(("0.0.0.0", int(os.getenv("PORT", "10000"))), Gateway) as public:
        print("Neon cloud research gateway listening; authenticated requests hydrate durable data.", flush=True)
        public.serve_forever()


def selftest():
    raw = b"test" * 100
    assert unpack(*pack(raw)) == raw
    for row in [(len(raw), "0"*64, pack(raw)[2]), (1, sha(raw), pack(raw)[2])]:
        try:
            unpack(*row)
        except ValueError:
            pass
        else:
            raise AssertionError("Bad snapshot accepted")
    assert valid_path("real_football.db")
    assert not valid_path("../real_football.db")
    assert not valid_path(".env")
    assert not valid_path("league_research/secret.key")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "seed.zip"
        db = Path(td) / "real_football.db"
        with closing(sqlite3.connect(db)) as c, c:
            for table in ("team_matches", "fixtures", "odds", "predictions_log", "paper_predictions"):
                c.execute("CREATE TABLE " + table + " (id INTEGER)")
                c.execute("INSERT INTO " + table + " VALUES (1)")
        raw = db.read_bytes()
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("manifest.json", json.dumps({"real_football.db":{"size":len(raw),"sha256":sha(raw)}}))
            z.writestr("data/real_football.db", raw)
        rows = archive_files(p)
        assert unpack(*rows["real_football.db"]) == raw
    print("PASS: archive validation, SQLite seed, snapshot integrity, unsafe paths. Live Neon and Render not tested.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-test", action="store_true")
    g.add_argument("--install", action="store_true")
    g.add_argument("--seed", type=Path)
    g.add_argument("--verify", action="store_true")
    g.add_argument("--serve", action="store_true")
    a = p.parse_args()
    try:
        if a.self_test:
            selftest()
        elif a.install:
            install()
        elif a.seed:
            seed(a.seed)
        elif a.verify:
            verify()
        else:
            serve()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # pg8000 exceptions can contain connection details; redact by default.
        print("STOPPED:", type(exc).__name__, str(exc) if type(exc) in (ValueError, RuntimeError) and not str(exc).startswith("{'") else "See configuration and connectivity.", file=sys.stderr)
        raise SystemExit(1)

if __name__ == "__main__":
    main()

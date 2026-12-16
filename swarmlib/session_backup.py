"""Session backup: snapshot each node's OpenCode database into Redis on rafy-a3.

Every node runs `swarm session backup` on a timer. It takes a consistent SQLite
snapshot, gzips it, and stores it in Redis under

    swarm:session:<node>:latest      the gzip blob
    swarm:sessions                  hash: node -> {ts, sha256, size, db_size}

so any node can fetch any other node's session context with
`swarm session get <node>`.

A tiny RESP client is included so this works without redis-py.
"""
import gzip
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time

from . import registry

DB = os.environ.get("OPENCODE_DB", "/root/.local/share/opencode/opencode.db")
REDIS_HOST = os.environ.get("SWARM_REDIS_HOST", "10.77.0.4")
REDIS_PORT = int(os.environ.get("SWARM_REDIS_PORT", "6379"))
PASSWORD_FILE = os.environ.get("SWARM_REDIS_PASSWORD_FILE", "/root/fleet/secrets/redis.password")
META_KEY = "swarm:sessions"


def password():
    try:
        return open(PASSWORD_FILE).read().strip()
    except OSError:
        return ""


class Redis:
    """Minimal binary-safe RESP client (AUTH, GET, SET, HSET, HGETALL, DEL)."""

    def __init__(self, host=REDIS_HOST, port=REDIS_PORT, pw=None, timeout=120):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.f = self.sock.makefile("rb")
        pw = password() if pw is None else pw
        if pw:
            self.cmd("AUTH", pw)

    def _encode(self, args):
        out = [b"*%d\r\n" % len(args)]
        for a in args:
            if isinstance(a, str):
                a = a.encode()
            elif isinstance(a, int):
                a = str(a).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(a), a))
        return b"".join(out)

    def cmd(self, *args):
        self.sock.sendall(self._encode(args))
        return self._read()

    def _read(self):
        line = self.f.readline()
        if not line:
            raise ConnectionError("redis closed the connection")
        t, rest = line[:1], line[1:-2]
        if t == b"+":
            return rest.decode()
        if t == b"-":
            raise RuntimeError(rest.decode())
        if t == b":":
            return int(rest)
        if t == b"$":
            n = int(rest)
            if n == -1:
                return None
            data = self.f.read(n + 2)[:-2]
            return data
        if t == b"*":
            n = int(rest)
            if n == -1:
                return None
            return [self._read() for _ in range(n)]
        raise RuntimeError(f"unexpected redis reply: {line!r}")

    def close(self):
        try:
            self.f.close()
            self.sock.close()
        except OSError:
            pass


# ------------------------------------------------------------------ snapshot
def snapshot(db=DB, tmp="/tmp/opencode/session-snapshot.db"):
    if not os.path.exists(db):
        raise FileNotFoundError(db)
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp)
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()
    return tmp


def state_path(node):
    d = os.path.join("/root/fleet/runtime", node)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "session-backup.json")


def load_state(node):
    try:
        return json.load(open(state_path(node)))
    except Exception:
        return {}


def save_state(node, data):
    p = state_path(node)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, p)


# -------------------------------------------------------------------- public
def backup(node=None, db=None, force=False):
    node = node or registry.node_name()
    tmp = snapshot(db or DB)
    raw = open(tmp, "rb").read()
    blob = gzip.compress(raw, 1)
    digest = hashlib.sha256(blob).hexdigest()
    if not force and load_state(node).get("sha256") == digest:
        return {"ok": True, "skipped": "unchanged", "node": node}
    r = Redis()
    try:
        r.cmd("SET", f"swarm:session:{node}:latest", blob)
        meta = {"ts": time.time(), "sha256": digest, "size": len(blob), "db_size": len(raw)}
        r.cmd("HSET", META_KEY, node, json.dumps(meta))
    finally:
        r.close()
    save_state(node, meta)
    return {"ok": True, "node": node, **meta}


def list_backups():
    r = Redis(timeout=10)
    try:
        flat = r.cmd("HGETALL", META_KEY) or []
    finally:
        r.close()
    out = []
    for i in range(0, len(flat), 2):
        node = flat[i].decode() if isinstance(flat[i], bytes) else flat[i]
        try:
            meta = json.loads(flat[i + 1])
        except Exception:
            meta = {}
        meta["node"] = node
        out.append(meta)
    out.sort(key=lambda m: m.get("node", ""))
    return out


def get_session(node, out=None):
    r = Redis()
    try:
        blob = r.cmd("GET", f"swarm:session:{node}:latest")
    finally:
        r.close()
    if blob is None:
        raise RuntimeError(f"no session backup for {node}")
    data = gzip.decompress(blob)
    out = out or f"/tmp/opencode/session-{node}.db"
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as f:
        f.write(data)
    os.chmod(out, 0o600)
    return {"ok": True, "node": node, "out": out, "db_size": len(data)}

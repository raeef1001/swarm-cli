"""Git-backed single source of truth for the swarm.

Everything durable lives as files in one git repo (default /root/fleet/truth):

  registry/nodes/<node>.json   one file per node -> no write conflicts
  registry/master.json         master lease (term + heartbeat + ttl)
  tasks/<task>.json            task records
  events/events.jsonl          append-only audit log
  credentials/registry.json    credential metadata (never values)
  credentials/<name>.age       age-encrypted secret blobs
  config/swarm.json            swarm-wide settings

Each node writes only its own files, so `git pull --rebase` resolves cleanly.
Secrets are never written here in plaintext (see secrets.py / .gitignore).
"""
import contextlib
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time

DEFAULT_ROOT = os.environ.get("SWARM_TRUTH", "/root/fleet/truth")

GITIGNORE = """# plaintext secrets must never be committed
*.env
*.key
age.key
raw/
*.tmp
.DS_Store
"""

README = """# swarm-truth

Single source of truth for the Rafy agent swarm.

- `registry/nodes/` one JSON file per node (written only by that node)
- `registry/master.json` current master lease (term + heartbeat)
- `tasks/` task records dispatched by a master
- `events/events.jsonl` append-only audit log
- `credentials/registry.json` credential metadata (names, grants, status)
- `credentials/*.age` age-encrypted secret blobs (never plaintext)
- `config/swarm.json` swarm settings

Written and read by the `swarm` CLI. Do not store plaintext secrets here.
"""

_URL_CRED = re.compile(r"(https?://)[^/@\s]+@")


def redact(text):
    """Hide credentials embedded in URLs before printing git output."""
    return _URL_CRED.sub(r"\1[redacted]@", text or "")


class Truth:
    def __init__(self, root=None):
        self.root = os.path.abspath(root or DEFAULT_ROOT)
        self._depth = 0

    # ------------------------------------------------------------------ paths
    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def exists(self, rel):
        return os.path.exists(self.path(rel))

    # ------------------------------------------------------------------ setup
    def ensure(self):
        os.makedirs(self.root, exist_ok=True)
        if not os.path.isdir(self.path(".git")):
            self.git("init", "-q")
            self.git("checkout", "-q", "-b", "main", check=False)
        if not self.exists(".gitignore"):
            self.write_text(".gitignore", GITIGNORE)
        if not self.exists("README.md"):
            self.write_text("README.md", README)
        self.ensure_identity()
        return self

    def ensure_identity(self):
        if not self.git("config", "user.email", check=False).stdout.strip():
            self.git("config", "user.email", "swarm@localhost")
            self.git("config", "user.name", "swarm")

    # -------------------------------------------------------------------- git
    def git(self, *args, check=True):
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True,
                              text=True, check=check)

    @contextlib.contextmanager
    def lock(self):
        """Re-entrant inter-process lock (flock on .git/swarm.lock)."""
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        fh = open(self.path(".git", "swarm.lock"), "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        self._depth = 1
        try:
            yield
        finally:
            self._depth = 0
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()

    def commit(self, msg, *rels):
        with self.lock():
            if rels:
                self.git("add", "-A", "--", *rels)
            else:
                self.git("add", "-A")
            r = self.git("commit", "-q", "-m", msg, check=False)
            return r.returncode == 0

    # ------------------------------------------------------------- read/write
    def read_text(self, rel, default=None):
        try:
            with open(self.path(rel), "r") as f:
                return f.read()
        except (FileNotFoundError, NotADirectoryError):
            return default

    def read_json(self, rel, default=None):
        raw = self.read_text(rel)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def _atomic_write(self, rel, data):
        p = self.path(rel)
        d = os.path.dirname(p) or self.root
        os.makedirs(d, exist_ok=True)
        mode = "wb" if isinstance(data, bytes) else "w"
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
        try:
            with os.fdopen(fd, mode) as f:
                f.write(data)
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return p

    def write_text(self, rel, text, msg=None):
        self._atomic_write(rel, text)
        if msg:
            self.commit(msg, rel)
        return self.path(rel)

    def write_bytes(self, rel, data, msg=None):
        self._atomic_write(rel, data)
        if msg:
            self.commit(msg, rel)
        return self.path(rel)

    def write_json(self, rel, obj, msg=None):
        return self.write_text(rel, json.dumps(obj, indent=2, sort_keys=True) + "\n", msg)

    def append_event(self, kind, data=None, msg=None):
        ev = {"ts": time.time(), "kind": kind, "data": data or {}}
        with self.lock():
            p = self.path("events/events.jsonl")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "a") as f:
                f.write(json.dumps(ev, sort_keys=True) + "\n")
            if msg:
                self.commit(msg)
        return ev

    def events(self, limit=100):
        raw = self.read_text("events/events.jsonl", "") or ""
        out = []
        for line in raw.splitlines()[-limit:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        return out

    # ----------------------------------------------------------------- remotes
    def remote_url(self):
        r = self.git("remote", "get-url", "origin", check=False)
        return r.stdout.strip() if r.returncode == 0 else ""

    def set_remote(self, url):
        if self.remote_url():
            self.git("remote", "set-url", "origin", url)
        else:
            self.git("remote", "add", "origin", url)

    def _resolve_lease(self):
        """If the only rebase conflict is registry/master.json, keep the highest term."""
        st = self.git("status", "--porcelain", check=False).stdout
        conflicted = sorted({l[3:] for l in st.splitlines()
                             if l[:2] in ("UU", "AA", "DU", "UD", "AU", "UA")})
        if conflicted != ["registry/master.json"]:
            return False

        def stage(n):
            r = self.git("show", f":{n}:registry/master.json", check=False)
            try:
                return json.loads(r.stdout) if r.returncode == 0 else {}
            except Exception:
                return {}

        ours, theirs = stage(2), stage(3)
        best = max((ours, theirs), key=lambda m: (int(m.get("term", 0)), float(m.get("heartbeat", 0))))
        self.write_text("registry/master.json", json.dumps(best, indent=2, sort_keys=True) + "\n")
        self.git("add", "registry/master.json")
        env = dict(os.environ, GIT_EDITOR="true")
        r = subprocess.run(["git", "rebase", "--continue"], cwd=self.root,
                           capture_output=True, text=True, env=env)
        return r.returncode == 0

    def sync(self):
        """Pull --rebase then push. Best effort; never raises for network issues."""
        url = self.remote_url()
        if not url:
            return {"ok": True, "skipped": "no origin remote"}
        with self.lock():
            # keep the worktree clean: nodes push into it over ssh (updateInstead)
            if self.git("status", "--porcelain", check=False).stdout.strip():
                self.git("add", "-A")
                self.git("commit", "-q", "-m", "sync: pending state", check=False)
            pull = self.git("pull", "--rebase", "--autostash", check=False)
            resolved = False
            if pull.returncode != 0 and self._resolve_lease():
                resolved = True
                pull = subprocess.CompletedProcess(pull.args, 0, "lease conflict resolved (highest term kept)\n", "")
            push = self.git("push", check=False)
        return {
            "ok": push.returncode == 0,
            "remote": redact(url),
            "lease_conflict_resolved": resolved,
            "pull": redact((pull.stdout + pull.stderr).strip())[-400:],
            "push": redact((push.stdout + push.stderr).strip())[-400:],
        }

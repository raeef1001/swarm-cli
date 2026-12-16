"""Node registry, master lease and task records.

The master is a *role with a lease*, not a machine: any node can claim it with
`swarm master` once the previous lease expires (or with --force). Every write
goes through Truth, which commits to git and can sync to the other nodes.
"""
import os
import socket
import time
import uuid

DEFAULT_TTL = int(os.environ.get("SWARM_LEASE_TTL", "180"))

MASTER = "registry/master.json"
CONFIG = "config/swarm.json"


# ---------------------------------------------------------------------- identity
NODE_NAME_FILE = os.environ.get("SWARM_NODE_FILE", "/root/fleet/node-name")


def node_name():
    n = os.environ.get("SWARM_NODE_NAME")
    if n:
        return n
    try:
        with open(NODE_NAME_FILE) as f:
            n = f.read().strip()
        if n:
            return n
    except OSError:
        pass
    return socket.gethostname()


def set_node_name(name):
    os.makedirs(os.path.dirname(NODE_NAME_FILE), exist_ok=True)
    with open(NODE_NAME_FILE, "w") as f:
        f.write(name.strip() + "\n")
    return name.strip()


def local_ip():
    """Best-effort primary address of this machine."""
    env = os.environ.get("SWARM_NODE_HOST")
    if env:
        return env
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


# ------------------------------------------------------------------------ config
def config(t):
    return t.read_json(CONFIG, {}) or {}


def set_config(t, **kw):
    cfg = config(t)
    cfg.update(kw)
    t.write_json(CONFIG, cfg, msg="config: update")
    return cfg


# ------------------------------------------------------------------------ nodes
def node_path(name):
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return f"registry/nodes/{safe}.json"


def get_node(t, name):
    return t.read_json(node_path(name))


def list_nodes(t):
    out = []
    d = t.path("registry/nodes")
    if os.path.isdir(d):
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json"):
                continue
            n = t.read_json(f"registry/nodes/{fn}")
            if isinstance(n, dict) and n.get("name"):
                out.append(n)
    return out


def register_node(t, name, host=None, port=None, role="servant", age_pubkey=None,
                  notes="", tags=None, commit=True, wg_pubkey=None, wg_ip=None):
    old = get_node(t, name) or {}
    rec = {
        "name": name,
        "host": host or old.get("host") or "127.0.0.1",
        "port": int(port or old.get("port") or 4096),
        "scheme": old.get("scheme", "http"),
        "role": role,
        "age_pubkey": age_pubkey or old.get("age_pubkey"),
        "wg_pubkey": wg_pubkey or old.get("wg_pubkey"),
        "wg_ip": wg_ip or old.get("wg_ip"),
        "tags": sorted(set((old.get("tags") or []) + (tags or []))),
        "notes": notes or old.get("notes", ""),
        "added": old.get("added") or time.time(),
        "last_seen": time.time(),
    }
    t.write_json(node_path(name), rec, msg=f"nodes: register {name}" if commit else None)
    return rec


def touch_node(t, name):
    n = get_node(t, name)
    if not n:
        return None
    n["last_seen"] = time.time()
    t.write_json(node_path(name), n, msg=f"nodes: seen {name}")
    return n


def remove_node(t, name):
    p = t.path(node_path(name))
    if os.path.exists(p):
        os.unlink(p)
        t.commit(f"nodes: remove {name}")
        return True
    return False


# ------------------------------------------------------------------ master lease
def master_info(t):
    return t.read_json(MASTER, {}) or {}


def lease_expiry(m):
    return float(m.get("heartbeat", 0)) + float(m.get("ttl", DEFAULT_TTL))


def lease_valid(m, now=None):
    now = time.time() if now is None else now
    return bool(m.get("master")) and lease_expiry(m) > now


def claim_master(t, name, ttl=DEFAULT_TTL, force=False):
    now = time.time()
    with t.lock():
        m = master_info(t)
        if lease_valid(m, now) and m.get("master") != name and not force:
            raise RuntimeError(
                f"'{m.get('master')}' holds the master lease until "
                f"{time.strftime('%H:%M:%S', time.localtime(lease_expiry(m)))} "
                f"(term {m.get('term')}); use --force to take over")
        same = m.get("master") == name
        rec = {
            "master": name,
            "term": int(m.get("term", 0)) + (0 if same else 1),
            "since": m.get("since", now) if same else now,
            "heartbeat": now,
            "ttl": int(ttl),
            "updated": now,
        }
        t.write_json(MASTER, rec, msg=f"lease: {name} is master (term {rec['term']})")
        return rec


def heartbeat(t, name, ttl=None):
    m = master_info(t)
    if m.get("master") != name:
        return {"ok": False, "master": m.get("master"), "reason": "not master"}
    m["heartbeat"] = time.time()
    if ttl:
        m["ttl"] = int(ttl)
    t.write_json(MASTER, m, msg=f"lease: heartbeat {name}")
    return {"ok": True, **m}


def release_master(t, name):
    m = master_info(t)
    if m.get("master") == name:
        m["heartbeat"] = 0
        m["released"] = time.time()
        t.write_json(MASTER, m, msg=f"lease: {name} released master")
        return True
    return False


def is_master(t, name):
    m = master_info(t)
    return m.get("master") == name and lease_valid(m)


# ------------------------------------------------------------------------ tasks
TASK_DIR = "tasks"


def new_task(t, node, prompt, session_id=None, kind="prompt", parent_id=None,
             title=None, steps=None, progress=0, meta=None, status="dispatched"):
    tid = "task-" + uuid.uuid4().hex[:10]
    rec = {
        "id": tid,
        "node": node,
        "kind": kind,
        "title": title or (prompt or "")[:80],
        "prompt": prompt,
        "status": status,
        "session_id": session_id,
        "parent_id": parent_id,
        "progress": int(progress),
        "steps": steps or [],
        "meta": meta or {},
        "created": time.time(),
        "updated": time.time(),
        "result": None,
    }
    t.write_json(f"{TASK_DIR}/{tid}.json", rec, msg=f"task: {tid} -> {node}")
    t.append_event("task.dispatched", {"task": tid, "node": node})
    return rec


def update_task(t, tid, commit=True, **kw):
    rel = f"{TASK_DIR}/{tid}.json"
    rec = t.read_json(rel)
    if not rec:
        raise KeyError(tid)
    if kw.get("status") == "done" and "progress" not in kw:
        kw["progress"] = 100
    rec.update(kw)
    rec["updated"] = time.time()
    t.write_json(rel, rec, msg=f"task: {tid} {rec.get('status')}" if commit else None)
    return rec


def active_tasks(t, limit=20):
    """Tasks in dispatch/running/queued state (newest first)."""
    out = [r for r in recent_tasks(t, 200) if r.get("status") in ("queued", "dispatched", "running", "paused")]
    return out[:limit]


def task_summary(r):
    """Compact human/dashboard view of a task with derived progress."""
    rec = dict(r or {})
    steps = rec.get("steps") or []
    if steps:
        done = sum(1 for s in steps if s.get("status") in ("done", "succeeded"))
        failed = sum(1 for s in steps if s.get("status") == "failed")
        rec["steps_done"] = done
        rec["steps_failed"] = failed
        rec["steps_total"] = len(steps)
        if rec.get("status") in ("done", "failed"):
            pct = 100
        else:
            active_bonus = 0.5 if any(s.get("status") == "running" for s in steps) else 0
            pct = int(round(100.0 * (done + active_bonus) / max(1, len(steps))))
        rec["progress"] = max(int(rec.get("progress") or 0), min(100, pct))
    elif rec.get("status") == "done":
        rec["progress"] = 100
    return rec


def get_task(t, tid):
    return t.read_json(f"{TASK_DIR}/{tid}.json")


def recent_tasks(t, limit=30):
    d = t.path(TASK_DIR)
    if not os.path.isdir(d):
        return []
    out = []
    for fn in os.listdir(d):
        if fn.endswith(".json"):
            rec = t.read_json(f"{TASK_DIR}/{fn}")
            if rec:
                out.append(rec)
    out.sort(key=lambda r: r.get("created", 0), reverse=True)
    return out[:limit]

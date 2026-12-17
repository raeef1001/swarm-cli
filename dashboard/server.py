#!/usr/bin/env python3
"""Swarm dashboard backend v2: Agent Runs + Chat + Approvals + Traces/Errors/Eval/Cost. Stdlib only."""
import base64, json, os, queue, re, shutil, socket, sqlite3, sys, threading, time, urllib.parse, urllib.request, urllib.error, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, "/root/swarm")
try:
    from swarmlib.truth import Truth
    from swarmlib import registry as swarm_registry
    from swarmlib import secrets as swarm_secrets
    from swarmlib import dispatch as swarm_dispatch
    from swarmlib import chat as swarm_chat
    from swarmlib.chat_mentions import parse_model_commands
    from swarmlib import orchestrator as swarm_orchestrator
    from swarmlib import redis_chat as swarm_redis_chat
    from swarmlib import session_backup as swarm_session_backup
    from swarmlib.oc import assistant_text, idle_outcome
    SWARM_OK = True
    SWARM_ERR = ""
except Exception as _e:  # dashboard still works without the swarm library
    SWARM_OK = False
    SWARM_ERR = str(_e)

BASE = os.path.dirname(os.path.abspath(__file__))
PW = json.load(open("/root/.config/opencode/service.json"))["password"]
VKEY = ""
try:
    for line in open("/root/fleet/secrets/vultr.env"):
        if line.startswith("VULTR_API_KEY="): VKEY = line.strip().split("=", 1)[1]
except OSError:
    pass
DB = "/root/.local/share/opencode/opencode.db"
CHAT_FILE = os.path.join(BASE, "chat.jsonl")
APPR_FILE = os.path.join(BASE, "approvals.json")
UPLOAD_DIR = os.path.join(BASE, "uploads")
MAX_UPLOAD = 50 * 1024 * 1024
MEDIA_TYPES = {".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".svg": "image/svg+xml", ".mp4": "video/mp4", ".webm": "video/webm",
               ".pdf": "application/pdf"}
os.makedirs(UPLOAD_DIR, exist_ok=True)
HOURLY = {"vhp-2c-4gb-amd": 0.0357, "vc2-4c-8gb": 0.0595, "instabox-free-4c8g": 0.0}
NODES = [
    {"label": "(main) orchestrator", "ip": "65.20.95.105", "plan": "vhp-2c-4gb-amd", "kind": "vultr-main"},
    {"label": "rafy-a1", "ip": "65.20.66.169", "plan": "vc2-4c-8gb", "kind": "worker"},
    {"label": "rafy-a2", "ip": "65.20.95.24", "plan": "vc2-4c-8gb", "kind": "worker"},
    {"label": "rafy-a3", "ip": "65.20.88.67", "plan": "vc2-4c-8gb", "kind": "worker"},
    {"label": "rafy-a4", "ip": "64.176.145.57", "plan": "vc2-4c-8gb", "kind": "worker"},
    {"label": "instabox (rafy)", "ip": "192.155.98.98", "plan": "instabox-free-4c8g", "kind": "instabox"},
]
_cache = {"ts": 0, "data": None}
_lock = threading.Lock()

try:
    import redis as _redis
except Exception:
    _redis = None

class Cache:
    """Redis-backed cache with an in-process fallback (dashboard never depends on Redis)."""
    def __init__(self):
        self.r = None
        self.local = {}
        if _redis:
            try:
                c = _redis.Redis(host="127.0.0.1", port=6379, socket_timeout=0.2, socket_connect_timeout=0.2)
                c.ping(); self.r = c
            except Exception:
                self.r = None
    def get(self, key):
        if self.r:
            try:
                v = self.r.get(key)
                if v is not None: return json.loads(v)
            except Exception:
                self.r = None
        item = self.local.get(key)
        if item and item[0] > time.time(): return item[1]
        return None
    def set(self, key, value, ttl=5):
        if self.r:
            try: self.r.setex(key, ttl, json.dumps(value)); return
            except Exception: self.r = None
        self.local[key] = (time.time() + ttl, value)

CACHE = Cache()

def now_ms(): return int(time.time() * 1000)

def seed_store():
    if not os.path.exists(CHAT_FILE) or os.path.getsize(CHAT_FILE) == 0:
        seed = [
            {"from": "main-orchestrator", "node": "vultr-main", "text": "Swarm online: main + rafy-a1..a4 workers verified on API (v2.4.1). 5/6 nodes live.", "image_url": None, "ts": now_ms() - 3600000},
            {"from": "rafy-a1", "node": "worker", "text": "Task check received from orchestrator — replied: swarm-ok", "image_url": None, "ts": now_ms() - 3500000},
            {"from": "main-orchestrator", "node": "vultr-main", "text": "InstaBox node is suspended (idle). It needs a Start from the InstaBox dashboard, then I will run the final DB sync. See Approvals.", "image_url": None, "ts": now_ms() - 3400000},
        ]
        with open(CHAT_FILE, "w") as f:
            for m in seed: f.write(json.dumps(m) + "\n")
    if not os.path.exists(APPR_FILE):
        items = [
            {"id": "appr-" + uuid.uuid4().hex[:6], "from": "main-orchestrator", "title": "Wake the InstaBox node?",
             "body": "InstaBox (my migrated home, 4 vCPU / 8 GB, free) auto-suspended after 30 min idle and SSH-token wake is refused — it must be started from your InstaBox dashboard. After you start it, tell me 'final sync' and I will copy the latest session DB over and restart my service there.",
             "image_url": None, "options": [{"id": "started", "label": "I started it — do final sync"}, {"id": "later", "label": "Later"}],
             "status": "pending", "choice": None, "ts": now_ms()},
            {"id": "appr-" + uuid.uuid4().hex[:6], "from": "main-orchestrator", "title": "Jan 1 Vultr invoice decision",
             "body": "The 5-instance fleet ($184/mo) is running on expired credit. Left running, it adds ~$110 by Jan 1 (plus main-server charges already pending). Options: keep fleet until invoice (may suspend after Jan 1 if unpaid), or destroy rafy-a1..a4 now and keep only main + InstaBox.",
             "image_url": None, "options": [{"id": "keep", "label": "Keep fleet running"}, {"id": "destroy", "label": "Destroy a1-a4 now"}],
             "status": "pending", "choice": None, "ts": now_ms()},
        ]
        json.dump(items, open(APPR_FILE, "w"), indent=1)

def read_chat():
    seed_store()
    out = []
    for line in open(CHAT_FILE):
        line = line.strip()
        if line: out.append(json.loads(line))
    return out

def append_chat(m):
    with _lock:
        with open(CHAT_FILE, "a") as f: f.write(json.dumps(m) + "\n")

def read_appr():
    seed_store(); return json.load(open(APPR_FILE))

def write_appr(items):
    with _lock: json.dump(items, open(APPR_FILE, "w"), indent=1)

def probe_worker(ip):
    req = urllib.request.Request(f"http://{ip}:4096/api/info",
        headers={"Authorization": "Basic " + base64.b64encode(f"opencode:{PW}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            d = json.load(r); return {"online": True, "version": d.get("version"), "pid": d.get("pid")}
    except Exception as e:
        return {"online": False, "error": str(e)[:80]}

def vultr(path):
    req = urllib.request.Request(f"https://api.vultr.com/v2{path}",
        headers={"Authorization": f"Bearer {VKEY}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r: return json.load(r)

def rel(ts_ms, now):
    s = max(0, (now - ts_ms) / 1000)
    if s < 60: return f"{int(s)}s ago"
    if s < 3600: return f"{int(s/60)}m ago"
    if s < 86400: return f"{int(s/3600)}h ago"
    return f"{int(s/86400)}d ago"

def db_stats():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    total = c.execute("select count(*) from session_v2").fetchone()[0]
    by = dict(c.execute("select idle_outcome,count(*) from session_v2 group by idle_outcome").fetchall())
    succ = by.get("succeeded", 0); failed = by.get("failed", 0)
    durs = sorted((r[0] or 0) / 1000 for r in c.execute(
        "select time_updated-time_created from session_v2 where time_updated is not null and time_created is not null"))
    p95 = durs[min(len(durs) - 1, int(0.95 * len(durs)))] if durs else 0
    now = now_ms()
    buckets = []
    for h in range(27, -1, -1):
        lo = now - (h + 1) * 3600000; hi = now - h * 3600000
        tok = c.execute("select coalesce(sum(tokens_input+tokens_output),0) from session_v2 where time_created>=? and time_created<?", (lo, hi)).fetchone()[0]
        buckets.append(int(tok))
    rows = c.execute("""select s.id,s.agent,s.model,s.cost,s.tokens_input+s.tokens_output,s.time_created,s.time_updated,s.idle_outcome,s.time_idle,
        (select count(*) from session_part p where p.session_id=s.id and p.type='tool')
        from session_v2 s order by s.time_created desc limit 9""").fetchall()
    err_rows = c.execute("""select s.id,s.agent,s.model,s.tokens_input+s.tokens_output,s.time_created,s.idle_outcome
        from session_v2 s where s.idle_outcome in ('failed','interrupted') order by s.time_created desc limit 20""").fetchall()
    eval_rows = c.execute("""select agent,model,count(*),
        sum(case when idle_outcome='succeeded' then 1 else 0 end),
        sum(case when idle_outcome='failed' then 1 else 0 end),
        coalesce(sum(tokens_input+tokens_output),0), coalesce(sum(cost),0)
        from session_v2 group by agent,model order by 3 desc limit 20""").fetchall()
    trace_rows = c.execute("""select p.time_created,p.data,s.agent,s.id from session_part p join session_v2 s on s.id=p.session_id
        where p.type='tool' order by p.time_created desc limit 30""").fetchall()
    c.close()
    def mid(model):
        try: return json.loads(model).get("id", "") if model else ""
        except Exception: return ""
    runs = []
    for sid, agent, model, cost, tok, tc, tu, outcome, tidle, tools in rows:
        status = "Awaiting" if tidle is None else ("Succeeded" if outcome == "succeeded" else "Failed" if outcome == "failed" else "Awaiting")
        runs.append({"id": "run_" + sid[-6:], "agent": agent or mid(model) or "agent", "model": mid(model),
                     "status": status, "tools": tools or 0, "latency_s": round(max(0, ((tu or tc) - tc) / 1000), 1),
                     "tokens": int(tok or 0), "cost": float(cost or 0), "started": rel(tc, now),
                     "approval": "Auto" if status != "Awaiting" else "pending"})
    errors = [{"id": "run_" + r[0][-6:], "agent": r[1] or "agent", "model": mid(r[2]), "tokens": int(r[3] or 0),
               "started": rel(r[4], now), "outcome": r[5]} for r in err_rows]
    evals = [{"agent": r[0] or "?", "model": mid(r[1]), "total": r[2], "succeeded": r[3] or 0, "failed": r[4] or 0,
              "tokens": int(r[5] or 0), "cost": float(r[6] or 0)} for r in eval_rows]
    traces = []
    for tc, data, agent, sid in trace_rows:
        tool = "tool"
        try:
            d = json.loads(data)
            tool = d.get("tool") or d.get("name") or d.get("call", {}).get("name") or tool
        except Exception: pass
        traces.append({"time": rel(tc, now), "agent": agent or "agent", "session": "run_" + sid[-6:], "event": str(tool)})
    return {"total": total, "success_pct": round(100 * succ / total, 1) if total else 0,
            "failed": failed, "p95_s": round(p95, 1), "buckets": buckets, "runs": runs, "errors": errors, "evals": evals, "traces": traces}

def fleet_nodes():
    """Node list for the UI. The swarm registry is the single truth when available."""
    if not SWARM_OK:
        return [dict(n) for n in NODES]
    try:
        t = swarm_truth()
        m = (swarm_registry.master_info(t) or {}).get("master")
        out = []
        for n in swarm_registry.list_nodes(t):
            out.append({"label": n["name"], "ip": n.get("host") or "127.0.0.1",
                        "plan": "", "kind": "vultr-main" if n["name"] == m else "worker",
                        "wg_ip": n.get("wg_ip"), "role": n.get("role")})
        return out or [dict(n) for n in NODES]
    except Exception:
        return [dict(n) for n in NODES]

def state():
    now = time.time()
    cached = CACHE.get("state")
    if cached: return cached
    nodes = []
    try:
        inst = {i["main_ip"]: i for i in vultr("/instances").get("instances", [])}
        acct = vultr("/account").get("account", {})
    except Exception as e:
        inst, acct = {}, {"error": str(e)[:100]}
    for n in fleet_nodes():
        node = dict(n)
        vi = inst.get(node.get("ip"), {})
        node["plan"] = vi.get("plan") or node.get("plan") or "mesh"
        node["hourly"] = HOURLY.get(node["plan"], 0)
        if node.get("kind") == "vultr-main":
            node.update(status=vi.get("status", "unknown"), online=vi.get("status") == "active")
        elif node.get("kind") == "worker":
            node["status"] = vi.get("status", "unknown")
            node.update(probe_worker(node.get("wg_ip") or node.get("ip") or ""))
        else:
            node.update(status="unknown", online=False)
        nodes.append(node)
    data = {"ts": now, "nodes": nodes, "account": {"balance": acct.get("balance"), "pending": acct.get("pending_charges")}, "stats": db_stats()}
    CACHE.set("state", data, 5)
    return data

# ---------------------------------------------------------------- swarm control
def probe_tcp(host, port, timeout=0.3):
    try:
        with socket.create_connection((str(host), int(port or 4096)), timeout=timeout): return True
    except OSError: return False

def swarm_truth():
    return Truth().ensure()

def swarm_state():
    if not SWARM_OK: return {"available": False, "error": SWARM_ERR}
    t = swarm_truth()
    me = swarm_registry.node_name()
    m = swarm_registry.master_info(t)
    nodes = []
    for n in swarm_registry.list_nodes(t):
        item = dict(n)
        if n.get("name") == me:
            item["online"] = swarm_dispatch.OC("127.0.0.1", swarm_dispatch.local_port()).online()
        else:
            item["online"] = probe_tcp(n.get("wg_ip") or n.get("host"), n.get("port"))
        item["is_master"] = n.get("name") == m.get("master")
        nodes.append(item)
    raw_tasks = swarm_registry.recent_tasks(t, 20)
    task_summaries = [swarm_registry.task_summary(r) for r in raw_tasks]
    return {"available": True, "me": me, "master": m, "lease_valid": swarm_registry.lease_valid(m),
            "nodes": nodes, "credentials": swarm_secrets.list_secrets(t),
            "tasks": task_summaries, "truth": t.root,
            "origin": t.remote_url(), "identity": swarm_secrets.has_identity()}

def swarm_sessions(node):
    t = swarm_truth()
    host, port, scheme = swarm_dispatch.endpoint_for(t, node)
    oc = swarm_dispatch.OC(host, port, scheme=scheme, timeout=10)
    return oc.sessions()


def _flatten_parts(parts, limit=4000):
    out = []
    for p in (parts or []):
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str):
            out.append(p["text"])
    return ("\n".join(out) if out else "")[-limit:]


def _normalize_tool(p):
    st = p.get("state") or {}
    inp = st.get("input")
    if inp is not None and not isinstance(inp, str):
        try: inp = json.dumps(inp, ensure_ascii=False)
        except Exception: inp = str(inp)
    out = st.get("content")
    if isinstance(out, list):
        out = "\n".join(str(c.get("text", "")) for c in out
                        if isinstance(c, dict) and c.get("type") == "text" and c.get("text"))
    if not out:
        out = st.get("output") or ""
    status = st.get("status") or ("completed" if p.get("executed") else "unknown")
    return {"type": "tool", "name": p.get("name") or "tool", "id": p.get("id") or "",
            "status": str(status), "input": str(inp or "")[:4000],
            "output": str(out or "")[-4000:]}


def swarm_session_messages(node, sid, limit=200):
    limit = max(1, min(int(limit), 500))
    t = swarm_truth()
    host, port, scheme = swarm_dispatch.endpoint_for(t, node)
    oc = swarm_dispatch.OC(host, port, scheme=scheme, timeout=30)
    qsid = urllib.parse.quote(sid, safe="")
    raw = oc._req("GET", f"/api/session/{qsid}/message?limit={limit}")
    data = raw.get("data", raw) if isinstance(raw, dict) else raw
    if not isinstance(data, list):
        data = []
    out = []
    for m in data:
        if not isinstance(m, dict):
            continue
        typ = m.get("type") or "unknown"
        ts = (m.get("time") or {}).get("created")
        if typ == "user":
            out.append({"id": m.get("id"), "type": "user", "ts": ts,
                        "text": str(m.get("text") or _flatten_parts(m.get("content")))})
        elif typ == "assistant":
            parts = []
            for c in (m.get("content") or []):
                if not isinstance(c, dict):
                    continue
                ct = c.get("type")
                if ct == "text":
                    parts.append({"type": "text", "text": str(c.get("text") or "")})
                elif ct == "reasoning":
                    parts.append({"type": "reasoning", "text": str(c.get("text") or "")})
                elif ct == "tool":
                    parts.append(_normalize_tool(c))
                else:
                    parts.append({"type": "other", "text": str(c.get("text") or c.get("name") or "")})
            mdl = m.get("model") or {}
            model = "/".join(x for x in [mdl.get("providerID"), mdl.get("id")] if x)
            item = {"id": m.get("id"), "type": "assistant", "ts": ts, "parts": parts,
                    "model": model, "agent": m.get("agent") or ""}
            if m.get("error"):
                err = m.get("error")
                item["error"] = err.get("message") if isinstance(err, dict) else str(err)
            out.append(item)
        elif typ == "idle":
            if m.get("outcome") not in (None, "succeeded"):
                err = m.get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                out.append({"id": m.get("id"), "type": "system", "ts": ts,
                            "text": f"turn {m.get('outcome') or 'failed'}" + (f": {msg}" if msg else ""),
                            "error": True})
        elif typ in ("system", "compaction", "synthetic"):
            text = m.get("text") or m.get("summary") or _flatten_parts(m.get("content"))
            if text:
                label = {"compaction": "compaction", "synthetic": "synthetic", "system": "system"}.get(typ, typ)
                out.append({"id": m.get("id"), "type": "system", "ts": ts,
                            "text": f"[{label}] {text}"[:8000]})
    out.sort(key=lambda x: (x.get("ts") or 0))
    return {"node": node, "session_id": sid, "messages": out,
            "count": len(out), "limit": limit, "truncated": len(data) >= limit}

# ------------------------------------------------------------------ swarm chat
CHAT_QUEUE = queue.Queue()
CHAT_SEEN = set()
CHAT_SEEN_LOCK = threading.Lock()
CHAT_RETRIES = {}
RUNTIME = "/root/fleet/runtime"

def chat_runtime_dir():
    d = os.path.join(RUNTIME, swarm_registry.node_name())
    os.makedirs(d, exist_ok=True)
    return d

def chat_session_id():
    try: return json.load(open(os.path.join(chat_runtime_dir(), "chat-session.json"))).get("session_id")
    except Exception: return None

def set_chat_session_id(sid):
    json.dump({"session_id": sid}, open(os.path.join(chat_runtime_dir(), "chat-session.json"), "w"))


# --------------------------------------------------- chat model selection
CHAT_MODEL_FILE = "chat-model.json"

def chat_model_state():
    """Model explicitly chosen for this node's swarm-chat replies (or None)."""
    try:
        d = json.load(open(os.path.join(chat_runtime_dir(), CHAT_MODEL_FILE)))
        if isinstance(d, dict) and d.get("id"):
            return {"id": str(d.get("id")), "providerID": str(d.get("providerID") or "opencode"),
                    **({"variant": d["variant"]} if d.get("variant") else {})}
    except Exception:
        pass
    return None

def save_chat_model_state(model):
    path = os.path.join(chat_runtime_dir(), CHAT_MODEL_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(model, f)
    os.replace(tmp, path)

def _chat_models(oc):
    """All enabled chat models plus the current/default model for this node."""
    raw = oc._req("GET", "/api/model").get("data") or []
    models = []
    for m in raw:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        if m.get("type") and m.get("type") != "chat":
            continue
        if m.get("enabled") is False:
            continue
        models.append({"id": str(m.get("id")), "providerID": str(m.get("providerID") or "opencode"),
                       "name": str(m.get("name") or m.get("id")), "status": str(m.get("status") or ""),
                       "providerName": str(m.get("providerID") or "opencode")})
    default = None
    try:
        default = oc._req("GET", "/api/model/default").get("data") or None
    except Exception:
        pass
    current = chat_model_state()
    if not current:
        # If an old persistent chat session exists, read its model/transcript.
        sid = chat_session_id()
        if sid:
            try:
                sess = oc._req("GET", f"/api/session/{urllib.parse.quote(sid, safe='')}")
                sess = sess.get("data", sess) if isinstance(sess, dict) else {}
                cm = sess.get("model") if isinstance(sess, dict) else None
                if isinstance(cm, dict) and cm.get("id"):
                    current = {"id": cm["id"], "providerID": cm.get("providerID") or "opencode"}
            except Exception:
                pass
    if not current and isinstance(default, dict) and default.get("id"):
        current = {"id": str(default.get("id")), "providerID": str(default.get("providerID") or "opencode")}
    if not current and models:
        current = {"id": models[0]["id"], "providerID": models[0]["providerID"]}
    return models, current

def _model_display(models, ref):
    if not ref:
        return "unknown", "?"
    for m in models:
        if m["id"] == ref.get("id") and (not ref.get("providerID") or m["providerID"] == ref.get("providerID")):
            return m["name"], m["providerID"]
    return str(ref.get("id") or "unknown"), str(ref.get("providerID") or "opencode")

def _model_info(models, current, me):
    return {"node": me,
            "current": {"id": (current or {}).get("id"),
                        "providerID": (current or {}).get("providerID"),
                        "name": _model_display(models, current)[0]},
            "models": [{"id": m["id"], "providerID": m["providerID"], "name": m["name"],
                        "status": m.get("status") or ""} for m in models]}

def _find_model(models, query):
    q = (query or "").strip().lower()
    if not q:
        return None
    for m in models:
        mid = m["id"].lower()
        prov = m["providerID"].lower()
        if q in (mid, prov + "/" + mid, prov + ":" + mid, m["name"].lower()):
            return m
    # tolerate "modelname" without provider or minor punctuation
    compact = re.sub(r"[\s._-]+", "", q)
    for m in models:
        if compact in (re.sub(r"[\s._-]+", "", m["id"].lower()),
                       re.sub(r"[\s._-]+", "", m["name"].lower())):
            return m
    return None

def handle_model_command(oc, msg, cmd, me):
    """Answer @node-showmodel / @node-modelswitch-<model> without calling an LLM."""
    models, current = _chat_models(oc)
    action = cmd.get("action")
    query = cmd.get("model")
    if action == "modelswitch" and query:
        match = _find_model(models, query)
        if match:
            current = {"id": match["id"], "providerID": match["providerID"]}
            save_chat_model_state(current)
            # Keep an existing persistent chat session in sync if it is still around.
            sid = chat_session_id()
            if sid:
                try:
                    oc._req("POST", f"/api/session/{urllib.parse.quote(sid, safe='')}/model",
                            {"model": {"id": match["id"], "providerID": match["providerID"]}})
                except Exception:
                    pass
            cur_name, cur_prov = _model_display(models, current)
            text = (f"Model for {me} switched to {cur_name} ({current['id']} · {cur_prov}). "
                    f"Future swarm-chat replies from {me} will use it.")
        else:
            cur_name, cur_prov = _model_display(models, current)
            text = (f"Unknown model '{query}' for {me}. Current model is {cur_name} "
                    f"({current.get('id') if current else '?'} · {cur_prov}). "
                    f"Pick one from the dropdown or send @{me}-modelswitch-<model-id>.")
        chat_report(msg, "agent", text, extra={"model_info": _model_info(models, current, me)})
        return True
    # showmodel (or modelswitch with no model argument)
    cur_name, cur_prov = _model_display(models, current)
    text = (f"Current model for {me}: {cur_name} ({current.get('id') if current else '?'} · {cur_prov}). "
            f"Choose another from the dropdown or send @{me}-modelswitch-<model-id>. "
            f"{len(models)} chat models available.")
    chat_report(msg, "agent", text, extra={"model_info": _model_info(models, current, me)})
    return True

def chat_recent_context(t, msg, limit=8):
    """Compact transcript from Redis so a fresh node session has clean memory."""
    lines = []
    try:
        hist = swarm_chat.messages(t, None, 80)
    except Exception:
        hist = []
    for m in hist:
        if not isinstance(m, dict) or m.get("id") == msg.get("id"):
            continue
        if m.get("kind") not in ("user", "agent", "error"):
            continue
        ex = m.get("extra") or {}
        if ex.get("model_commands") or ex.get("model_info"):
            continue
        txt = " ".join((m.get("text") or "").split())
        if not txt:
            continue
        txt = txt[:400] + ("…" if len(txt) > 400 else "")
        lines.append(f"[{m.get('from') or '?'}] {txt}")
    return "\n".join(lines[-limit:])

def approval_messages():
    out = []
    for it in read_appr():
        out.append({"id": "apprmsg-" + it["id"], "ts": it.get("ts", 0), "from": it.get("from", "agent"),
                    "kind": "approval", "text": (it.get("title", "") + "\n" + (it.get("body") or "")).strip(),
                    "mentions": [], "files": [], "reply_to": None, "trace_of": None,
                    "approval_id": it["id"], "options": it.get("options") or [],
                    "status": it.get("status"), "choice": it.get("choice"),
                    "extra": {"image_url": it.get("image_url"), "images": it.get("images") or []}})
    return out

def swarm_who(t):
    me = swarm_registry.node_name()
    m = swarm_registry.master_info(t).get("master")
    out = []
    for n in swarm_registry.list_nodes(t):
        if n["name"] == me:
            online = swarm_dispatch.OC("127.0.0.1", swarm_dispatch.local_port()).online()
        else:
            online = probe_tcp(n.get("wg_ip") or n.get("host"), n.get("port"))
        out.append({"name": n["name"], "online": online, "is_master": n["name"] == m,
                    "wg_ip": n.get("wg_ip"), "host": n.get("host"), "role": n.get("role")})
    return out

def chat_messages(since=None, limit=300):
    t = swarm_truth()
    msgs = swarm_chat.messages(t, since, limit)
    msgs = msgs + approval_messages()
    msgs.sort(key=lambda m: (m.get("ts", 0), m.get("id", "")))
    return {"messages": msgs, "who": swarm_who(t), "me": swarm_registry.node_name()}

def chat_deliver(t, msg):
    me = swarm_registry.node_name()
    if int((msg.get("extra") or {}).get("depth") or 0) > 6:
        return  # stop ping-pong loops between agents
    for node, url in swarm_chat.targets(t, msg):
        if node == me:
            CHAT_QUEUE.put(msg)
        else:
            try: swarm_chat.post_json(url + "/api/chat/inbox", {"message": msg}, timeout=3)
            except Exception: pass  # node catches up from the truth store

def chat_report(orig, kind, text, trace_of=None, extra=None):
    t = swarm_truth()
    me = swarm_registry.node_name()
    depth = int((orig.get("extra") or {}).get("depth") or 0) + 1
    merged = {"depth": depth}
    if isinstance(extra, dict):
        merged.update(extra)
    if swarm_registry.master_info(t).get("master") == me:
        msg = swarm_chat.post(t, me, text, kind=kind, reply_to=orig.get("id"),
                              trace_of=trace_of, extra=merged)
        chat_deliver(t, msg)
        return msg
    try:
        return swarm_chat.post_json(swarm_chat.master_url(t) + "/api/chat/ingest",
            {"from_node": me, "text": text, "kind": kind, "reply_to": orig.get("id"),
             "trace_of": trace_of, "depth": depth,
             "extra": extra if isinstance(extra, dict) else {}})
    except Exception:
        return {}

def chat_fetch_files(msg):
    files = msg.get("files") or []
    if not files: return []
    base = swarm_chat.master_url(swarm_truth())
    d = os.path.join(chat_runtime_dir(), "files", msg["id"]); os.makedirs(d, exist_ok=True)
    out = []
    for f in files:
        url = f.get("url") or ""
        if not url: continue
        full = url if url.startswith("http") else (base or "") + url
        dest = os.path.join(d, os.path.basename(f.get("stored") or f.get("name") or "file"))
        try:
            with urllib.request.urlopen(full, timeout=15) as r, open(dest, "wb") as fh:
                shutil.copyfileobj(r, fh)
            out.append(dest)
        except Exception:
            pass
    return out

def _last_assistant_model(msgs):
    data = msgs.get("data", msgs) if isinstance(msgs, dict) else msgs
    if isinstance(data, dict):
        data = data.get("messages") or []
    for m in reversed(data or []):
        if isinstance(m, dict) and m.get("type") == "assistant" and isinstance(m.get("model"), dict):
            return m["model"]
    return None

def _chat_turn(oc, me, prompt, model):
    """One fresh short-lived chat session; returns (outcome, error, text, traces, model)."""
    sid = None
    try:
        title = f"swarm chat ({me})"
        s = oc.create_session(title=title, model=model) if model else oc.create_session(title=title)
        sid = s["id"]
        oc.prompt(sid, prompt)
        oc.wait(sid, timeout=900)
        msgs = oc.messages(sid)
        outcome, error = idle_outcome(msgs)
        return (outcome, error, assistant_text(msgs) or error or "(no reply)",
                swarm_chat.extract_traces(msgs), _last_assistant_model(msgs))
    finally:
        if sid:
            try:
                oc._req("DELETE", f"/api/session/{urllib.parse.quote(sid, safe='')}")
            except Exception:
                pass

def handle_chat(msg):
    me = swarm_registry.node_name()
    if msg.get("from") == me: return
    with CHAT_SEEN_LOCK:
        if msg.get("id") in CHAT_SEEN: return
        CHAT_SEEN.add(msg.get("id"))
    t = swarm_truth()
    oc = swarm_dispatch.OC("127.0.0.1", swarm_dispatch.local_port(), timeout=120)
    # Model control commands answer locally with no LLM call.
    cmds = [c for c in parse_model_commands(msg.get("text") or "", [me]) if c.get("node") == me]
    if cmds:
        try:
            handle_model_command(oc, msg, cmds[0], me)
        except Exception as e:
            chat_report(msg, "error", f"model command failed: {e}")
        return
    files = chat_fetch_files(msg)
    recent = chat_recent_context(t, msg)
    prompt = (f"[swarm chat] message from {msg.get('from')}:\n{msg.get('text') or ''}\n\n"
              + (f"Recent #swarm messages (oldest to newest; context only — do not repeat old lines):\n{recent}\n\n" if recent else "")
              + f"You are {me}. Reply briefly to the latest message only. "
                f"If another node should act, mention it as @name "
                f"(only when you really need it - do not mention @master just to answer)."
              + (f"\nFiles sent with this message are at: {', '.join(files)}" if files else ""))
    # Fresh session per reply with clean context rebuilt from Redis chat, so
    # stale hidden session memory cannot bleed into new answers.
    chosen = chat_model_state()
    outcome, error, text, traces, used = _chat_turn(oc, me, prompt, chosen)
    if outcome == "failed" and error and chosen and ("limit" in error.lower() or "429" in error):
        # The picked model is out of quota: retry once on the node default so
        # chat still answers instead of showing a bare quota error.
        f_outcome, f_error, f_text, f_traces, f_used = _chat_turn(oc, me, prompt, None)
        if f_outcome != "failed":
            outcome, error, traces, used = f_outcome, f_error, f_traces, f_used
            text = (f_text or "").rstrip() + f"\n\n(fallback: {chosen.get('id')} hit a quota limit; answered with the node default model)"
    if outcome == "failed" and error and ("limit" in error.lower() or "429" in error):
        n = CHAT_RETRIES.get(msg.get("id"), 0)
        if n < 3:  # quota usually resets within the hour: retry with backoff
            CHAT_RETRIES[msg["id"]] = n + 1
            with CHAT_SEEN_LOCK:
                CHAT_SEEN.discard(msg.get("id"))
            threading.Timer(300 * (n + 1), CHAT_QUEUE.put, args=(msg,)).start()
    reply = chat_report(msg, "error" if outcome == "failed" else "agent", text,
                        extra={"model": used} if used else None)
    for tr in traces:
        chat_report(msg, "trace", f"{tr['tool']} {tr['detail']}".strip(), trace_of=reply.get("id"))

def chat_agent_loop():
    while True:
        msg = CHAT_QUEUE.get()
        try:
            handle_chat(msg)
        except Exception as e:
            try: chat_report(msg, "error", f"chat agent error: {e}")
            except Exception: pass


TOPO_CACHE = {"ts": 0, "data": None}


def swarm_topology():
    now = time.time()
    if TOPO_CACHE["data"] and now - TOPO_CACHE["ts"] < 4:
        return TOPO_CACHE["data"]
    t = swarm_truth()
    me = swarm_registry.node_name()
    m = swarm_registry.master_info(t)
    nodes = []
    backups = {}
    try:
        for b in swarm_session_backup.list_backups():
            backups[b.get("node")] = b
    except Exception:
        pass
    for n in swarm_registry.list_nodes(t):
        name = n["name"]
        host, port, scheme = swarm_dispatch.endpoint_for(t, name)
        try:
            oc = swarm_dispatch.OC(host, port, scheme=scheme, timeout=1.5)
            online = bool(oc.online())
        except Exception:
            online = False
        dash_host = "127.0.0.1" if name == me else (n.get("wg_ip") or n.get("host"))
        dash = True if name == me else probe_tcp(dash_host, 8787, 0.3)
        b = backups.get(name)
        nodes.append({
            "name": name, "role": n.get("role") or "servant", "host": n.get("host"),
            "port": n.get("port"), "wg_ip": n.get("wg_ip"), "online": online,
            "is_master": name == m.get("master"), "is_me": name == me,
            "dashboard": dash, "http": f"{n.get('host')}:{n.get('port')}",
            "last_backup": b, "age_key": bool(n.get("age_pubkey")),
        })
    redis_ok = False
    chat_count = 0
    redis_err = None
    try:
        redis_ok = True
        chat_count = swarm_redis_chat.count(timeout=1)
    except Exception as e:
        redis_ok = False
        redis_err = str(e)[:120]
    try:
        last_commit = redact(t.git("log", "-1", "--format=%h %s %ar", check=False).stdout.strip())
    except Exception:
        last_commit = ""
    tasks = []
    for r in swarm_registry.recent_tasks(t, 30):
        item = swarm_registry.task_summary(r)
        tasks.append({
            "id": item.get("id"), "title": item.get("title") or (item.get("prompt") or "")[:80],
            "node": item.get("node"), "kind": item.get("kind"), "status": item.get("status"),
            "progress": max(0, min(100, int(item.get("progress") or 0))),
            "steps": item.get("steps") or [], "steps_done": item.get("steps_done"),
            "steps_total": item.get("steps_total"), "steps_failed": item.get("steps_failed"),
            "created": item.get("created"), "updated": item.get("updated"),
            "parent_id": item.get("parent_id"),
            "prompt": (item.get("prompt") or "")[:400],
            "result": (item.get("result") or "")[:500],
        })
    data = {
        "ts": now, "me": me, "master": m,
        "lease_valid": swarm_registry.lease_valid(m),
        "nodes": nodes,
        "services": {
            "redis": {"online": redis_ok, "host": "10.77.0.4:6379",
                      "chat_messages": chat_count, "error": redis_err,
                      "session_backups": len(backups)},
            "truth": {"root": t.root, "repo": t.remote_url(), "last_commit": last_commit},
            "dashboard": {"port": 8787, "host": os.environ.get("SWARM_DASHBOARD_HOST", "0.0.0.0")},
            "github": {"configured": bool(t.remote_url())},
        },
        "tasks": tasks,
    }
    TOPO_CACHE.update(ts=now, data=data)
    return data


def _cookie_token(header):
    if not header:
        return ""
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == "swarm_token":
            return v
    return ""


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, str): body = body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        for k, v in (extra or []): self.send_header(k, v)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def _json_body(self):
        ln = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(ln) or b"{}") if ln else {}
    def _is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")
    def _authorized(self):
        if self._is_local(): return True
        try:
            tok = swarm_chat.token()
            if not tok:
                return False
            if self.headers.get("X-Swarm-Token") == tok:
                return True
            return _cookie_token(self.headers.get("Cookie")) == tok
        except Exception:
            return False
    def _proxy_to_master(self, path):
        """Serve a file that lives on another node (uploads/media).

        Try master first, then other nodes. This keeps /files/ and /media/ URLs
        working across nodes when an upload was stored on a different dashboard.
        """
        bases = []
        try:
            if SWARM_OK:
                t = swarm_truth()
                mbase = swarm_chat.master_url(t)
                if mbase and not mbase.startswith("http://127.0.0.1"):
                    bases.append(mbase)
                me = swarm_registry.node_name()
                for n in swarm_registry.list_nodes(t):
                    if n.get("name") == me:
                        continue
                    host = n.get("wg_ip") or n.get("host")
                    if not host:
                        continue
                    base = f"http://{host}:{int(os.environ.get('SWARM_DASHBOARD_PORT', '8787'))}"
                    if base not in bases:
                        bases.append(base)
        except Exception:
            bases = []
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _fetch(base):
            req = urllib.request.Request(base + path)
            req.add_header("X-Swarm-Token", swarm_chat.token())
            req.add_header("X-Swarm-Proxy", "1")  # stop proxy loops between nodes
            with urllib.request.urlopen(req, timeout=5) as r:
                return (r.read(), r.headers.get("Content-Type") or "application/octet-stream",
                        [("Cache-Control", r.headers.get("Cache-Control") or "public, max-age=300")]
                        + ([("Content-Disposition", r.headers["Content-Disposition"])] if r.headers.get("Content-Disposition") else []))

        if bases:
            ex = ThreadPoolExecutor(max_workers=len(bases))
            futs = {ex.submit(_fetch, b): b for b in bases}
            try:
                for fut in as_completed(futs, timeout=6):
                    try:
                        data, ctype, extra = fut.result()
                    except Exception:
                        continue
                    self._send(200, data, ctype, extra)
                    ex.shutdown(wait=False, cancel_futures=True)
                    return
            except Exception:
                pass
            ex.shutdown(wait=False, cancel_futures=True)
        self._send(404, "not found", "text/plain")
    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/state": self._send(200, json.dumps(state()))
        elif p == "/api/chat": self._send(200, json.dumps(read_chat()))
        elif p == "/api/chat/messages":
            try:
                q = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                since = (q.get("since") or [None])[0]
                limit = int((q.get("limit") or [300])[0])
                self._send(200, json.dumps(chat_messages(since, limit)))
            except Exception as e: self._send(500, json.dumps({"error": str(e)[:300]}))
        elif p == "/api/chat/who":
            try: self._send(200, json.dumps(swarm_who(swarm_truth())))
            except Exception as e: self._send(500, json.dumps({"error": str(e)[:300]}))
        elif p == "/api/approvals": self._send(200, json.dumps(read_appr()))
        elif p == "/api/swarm":
            try: self._send(200, json.dumps(swarm_state()))
            except Exception as e: self._send(500, json.dumps({"error": str(e)[:300]}))
        elif p == "/api/swarm/topology":
            try: self._send(200, json.dumps(swarm_topology()))
            except Exception as e: self._send(500, json.dumps({"error": str(e)[:300]}))
        elif p.startswith("/api/swarm/sessions/"):
            rest = p[len("/api/swarm/sessions/"):].split("/")
            node = urllib.parse.unquote(rest[0])
            try:
                if len(rest) >= 2 and rest[1]:
                    sid = urllib.parse.unquote(rest[1])
                    qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                    limit = int((qs.get("limit") or ["200"])[0])
                    self._send(200, json.dumps(swarm_session_messages(node, sid, limit)))
                else:
                    self._send(200, json.dumps(swarm_sessions(node)))
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)[:300]}))
        elif p.startswith("/api/swarm/secret/"):
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            name = urllib.parse.unquote(p.rsplit("/", 1)[1])
            try: self._send(200, json.dumps({"name": name, "value": swarm_secrets.get_secret(swarm_truth(), name)}))
            except Exception as e: self._send(404, json.dumps({"error": str(e)[:300]}))
        elif p == "/api/swarm/identity":
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                self._send(200, json.dumps({"public_key": swarm_secrets.public_key(),
                                            "private_key": open(swarm_secrets.KEY_FILE).read()}))
            except Exception as e: self._send(404, json.dumps({"error": str(e)[:300]}))
        elif p == "/api/swarm/bootstrap":
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                t = swarm_truth(); repo = t.remote_url()
                try: token = swarm_secrets.get_secret(t, "github")
                except Exception: token = "<GITHUB_TOKEN>"
                cmd = ("curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | bash\n"
                       f"swarm up --repo {repo} --token {token}")
                self._send(200, json.dumps({"repo": repo, "command": cmd}))
            except Exception as e: self._send(500, json.dumps({"error": str(e)[:300]}))
        elif p.startswith("/api/swarm/pair-go/"):
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                node = urllib.parse.unquote(p.rsplit("/", 1)[1])
                t = swarm_truth()
                host, port, scheme = swarm_dispatch.endpoint_for(t, node)
                code = swarm_dispatch.OC(host, port, scheme=scheme, timeout=10).pair().get("code")
                n = swarm_registry.get_node(t, node) or {}
                pub = f"http://{n.get('host')}:{n.get('port')}" if n.get("host") else f"http://{host}:{port}"
                self._send(302, b"", "text/plain", [("Location", f"{pub}/auth/connect/{code}"),
                                                     ("Cache-Control", "no-store")])
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)[:300]}))
        elif p.startswith("/api/swarm/pair/"):
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                node = p.rsplit("/", 1)[1]
                t = swarm_truth()
                host, port, scheme = swarm_dispatch.endpoint_for(t, node)
                code = swarm_dispatch.OC(host, port, scheme=scheme, timeout=10).pair().get("code")
                n = swarm_registry.get_node(t, node) or {}
                pub = f"http://{n.get('host')}:{n.get('port')}" if n.get("host") else f"http://{host}:{port}"
                mesh_url = f"http://{n['wg_ip']}:{n.get('port')}/auth/connect/{code}" if n.get("wg_ip") else None
                self._send(200, json.dumps({"code": code, "expires_in": 300,
                                            "url": f"{pub}/auth/connect/{code}", "mesh_url": mesh_url}))
            except Exception as e:
                self._send(502, json.dumps({"error": str(e)[:300]}))
        elif p.startswith("/media/"):
            fn = os.path.basename(p); fp = os.path.join(BASE, "media", fn)
            if os.path.isfile(fp):
                self._send(200, open(fp, "rb").read(), MEDIA_TYPES.get(os.path.splitext(fn)[1].lower(), "application/octet-stream"),
                           [("Cache-Control", "public, max-age=86400")])
            elif self.headers.get("X-Swarm-Proxy"):
                self._send(404, "not found", "text/plain")
            else: self._proxy_to_master(p)
        elif p == "/api/files":
            out = []
            for fn in sorted(os.listdir(UPLOAD_DIR), key=lambda f: os.path.getmtime(os.path.join(UPLOAD_DIR, f)), reverse=True):
                fp = os.path.join(UPLOAD_DIR, fn)
                if not os.path.isfile(fp): continue
                orig = fn.split("-", 2)[2] if fn.count("-") >= 2 else fn
                out.append({"stored": fn, "original": orig, "size": os.path.getsize(fp), "ts": int(os.path.getmtime(fp) * 1000)})
            self._send(200, json.dumps(out))
        elif p.startswith("/files/"):
            fn = os.path.basename(p); fp = os.path.join(UPLOAD_DIR, fn)
            if os.path.isfile(fp):
                self._send(200, open(fp, "rb").read(), "application/octet-stream",
                           [("Content-Disposition", f'attachment; filename="{fn}"')])
            elif self.headers.get("X-Swarm-Proxy"):
                self._send(404, "not found", "text/plain")
            else: self._proxy_to_master(p)
        elif p.startswith("/preview/"):
            rel = p[len("/preview/"):]
            fp = os.path.normpath(os.path.join(BASE, "preview", rel))
            if fp.startswith(os.path.join(BASE, "preview")) and os.path.isfile(fp):
                ctype = "text/html; charset=utf-8" if fp.endswith(".html") else ("image/svg+xml" if fp.endswith(".svg") else ("image/png" if fp.endswith(".png") else "application/octet-stream"))
                self._send(200, open(fp, "rb").read(), ctype)
            else: self._send(404, "not found", "text/plain")
        elif p in ("/", "/index.html"):
            extra = []
            try:
                if SWARM_OK:
                    extra = [("Set-Cookie", "swarm_token=" + swarm_chat.token() + "; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000")]
            except Exception:
                pass
            self._send(200, open(os.path.join(BASE, "index.html"), "rb").read(), "text/html; charset=utf-8", extra)
        else: self._send(404, "not found", "text/plain")
    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/upload":
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD + 1024 * 1024:
                self._send(413, json.dumps({"error": "file too large (max 50MB)"})); return
            raw = self.rfile.read(length) if length else b""
            m = re.search(r"boundary=([^;]+)", self.headers.get("Content-Type", ""))
            if not m:
                self._send(400, json.dumps({"error": "expected multipart/form-data"})); return
            boundary = m.group(1).strip().strip('"').encode()
            saved = []
            for part in raw.split(b"--" + boundary):
                if b"Content-Disposition" not in part or b"filename=" not in part: continue
                head, _, content = part.partition(b"\r\n\r\n")
                if content.endswith(b"\r\n"): content = content[:-2]
                fm = re.search(rb'filename="([^"]*)"', head)
                if not fm: continue
                orig = fm.group(1).decode("utf-8", "replace").replace("\\", "/").split("/")[-1]
                san = re.sub(r"[^A-Za-z0-9._-]+", "-", orig).strip("-.") or "file"
                if len(content) > MAX_UPLOAD:
                    self._send(413, json.dumps({"error": "file too large (max 50MB)"})); return
                stored = f"{int(time.time())}-{uuid.uuid4().hex[:8]}-{san}"
                with open(os.path.join(UPLOAD_DIR, stored), "wb") as f: f.write(content)
                saved.append({"stored": stored, "original": orig, "size": len(content)})
            if not saved:
                self._send(400, json.dumps({"error": "no file part named file"})); return
            names = ", ".join(f"{s['original']} ({s['size']} bytes) -> uploads/{s['stored']}" for s in saved)
            append_chat({"from": "upload", "node": "you", "text": f"📎 Uploaded file(s): {names}", "image_url": None, "ts": int(time.time() * 1000)})
            self._send(200, json.dumps({"files": saved})); return
        try: body = self._json_body()
        except Exception: body = {}
        if p == "/api/chat":
            m = {"from": str(body.get("from", "agent"))[:80], "node": str(body.get("node", ""))[:40],
                 "text": str(body.get("text", ""))[:4000], "image_url": (str(body["image_url"])[:500] if body.get("image_url") else None),
                 "ts": now_ms()}
            append_chat(m); self._send(200, json.dumps(m))
        elif p == "/api/approvals":
            item = {"id": "appr-" + uuid.uuid4().hex[:6], "from": str(body.get("from", "agent"))[:80],
                    "title": str(body.get("title", "Approval needed"))[:200], "body": str(body.get("body", ""))[:4000],
                    "image_url": (str(body["image_url"])[:500] if body.get("image_url") else None),
                    "images": [str(x)[:500] for x in (body.get("images") or [])][:8] or None,
                    "options": body.get("options") or [{"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"}],
                    "status": "pending", "choice": None, "ts": now_ms()}
            items = read_appr(); items.insert(0, item); write_appr(items); self._send(200, json.dumps(item))
        elif p.startswith("/api/approvals/") and p.endswith("/decide"):
            aid = p.split("/")[3]; items = read_appr()
            for it in items:
                if it["id"] == aid:
                    it["status"] = "decided"; it["choice"] = str(body.get("choice", ""))[:80]; it["decided_at"] = now_ms()
            write_appr(items); self._send(200, json.dumps({"ok": True, "id": aid, "choice": body.get("choice")}))
        elif p.startswith("/api/swarm/"):
            if not SWARM_OK:
                self._send(503, json.dumps({"error": "swarm library unavailable: " + SWARM_ERR})); return
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                t = swarm_truth()
                if p == "/api/swarm/secret":
                    rec = swarm_secrets.set_secret(
                        t, str(body.get("name", "")).strip(), str(body.get("value", "")),
                        service=str(body.get("service", "")),
                        grants=[str(g) for g in (body.get("grants") or [])])
                    self._send(200, json.dumps({"ok": True, "credential": rec}))
                elif p == "/api/swarm/secret/revoke":
                    rec = swarm_secrets.revoke(t, str(body.get("name", "")))
                    self._send(200, json.dumps({"ok": True, "credential": rec}))
                elif p == "/api/swarm/secret/grant":
                    name, node = str(body.get("name", "")), str(body.get("node", ""))
                    rec = (swarm_secrets.ungrant(t, name, node) if body.get("action") == "ungrant"
                           else swarm_secrets.grant(t, name, node))
                    self._send(200, json.dumps({"ok": True, "credential": rec}))
                elif p == "/api/swarm/master":
                    name = swarm_registry.node_name()
                    swarm_secrets.ensure_identity()
                    swarm_registry.register_node(
                        t, name, host=swarm_registry.local_ip(), port=swarm_dispatch.local_port(),
                        role="master", age_pubkey=swarm_secrets.public_key())
                    m = swarm_registry.claim_master(t, name, force=bool(body.get("force")))
                    self._send(200, json.dumps({"ok": True, "master": m}))
                elif p == "/api/swarm/command":
                    prompt, node = str(body.get("prompt", "")).strip(), str(body.get("node", ""))
                    if not prompt or not node:
                        self._send(400, json.dumps({"error": "node and prompt required"})); return
                    out = swarm_dispatch.dispatch(t, node, prompt, agent=body.get("agent") or None)
                    swarm_dispatch.track_async(out["task"]["id"], node, out["session"])
                    self._send(200, json.dumps({"ok": True, "task": out["task"], "session": out["session"], "node": out["node"]}))
                elif p == "/api/swarm/run":
                    goal = str(body.get("goal", "")).strip()
                    if not goal:
                        self._send(400, json.dumps({"error": "goal required"})); return
                    nodes = [str(x) for x in (body.get("nodes") or []) if str(x)]
                    rec = swarm_orchestrator.start(t, goal, nodes=nodes or None, background=True)
                    self._send(200, json.dumps({"ok": True, "task": rec}))
                else:
                    self._send(404, "not found", "text/plain")
            except Exception as e:
                self._send(400, json.dumps({"error": str(e)[:500]}))
        elif p == "/api/chat/messages":
            if not SWARM_OK:
                self._send(503, json.dumps({"error": "swarm library unavailable"})); return
            if not self._authorized():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                t = swarm_truth(); me = swarm_registry.node_name()
                text = str(body.get("text", ""))[:8000]; files = body.get("files") or []
                if swarm_registry.master_info(t).get("master") != me:
                    res = swarm_chat.post_json(swarm_chat.master_url(t) + "/api/chat/messages",
                                               {"text": text, "files": files})
                    self._send(200, json.dumps(res))
                else:
                    msg = swarm_chat.post(t, "Rafy", text, files=files)
                    chat_deliver(t, msg)
                    self._send(200, json.dumps({"ok": True, "message": msg}))
            except Exception as e:
                self._send(400, json.dumps({"error": str(e)[:300]}))
        elif p == "/api/chat/inbox":
            if not SWARM_OK or self.headers.get("X-Swarm-Token") != swarm_chat.token():
                self._send(403, json.dumps({"error": "forbidden"})); return
            CHAT_QUEUE.put(body.get("message") or body)
            self._send(200, json.dumps({"ok": True}))
        elif p == "/api/chat/ingest":
            if not SWARM_OK or self.headers.get("X-Swarm-Token") != swarm_chat.token():
                self._send(403, json.dumps({"error": "forbidden"})); return
            try:
                t = swarm_truth()
                extra_in = body.get("extra") if isinstance(body.get("extra"), dict) else {}
                extra = dict(extra_in)
                extra["depth"] = int(body.get("depth") or 0)
                msg = swarm_chat.post(t, str(body.get("from_node") or "agent"), str(body.get("text") or ""),
                                      kind=str(body.get("kind") or "agent"), reply_to=body.get("reply_to"),
                                      trace_of=body.get("trace_of"),
                                      extra=extra)
                chat_deliver(t, msg)
                self._send(200, json.dumps(msg))
            except Exception as e:
                self._send(400, json.dumps({"error": str(e)[:300]}))
        else: self._send(404, "not found", "text/plain")
    def log_message(self, *a): pass

def reconcile_prompt_tasks():
    """Resume result tracking for dashboard-dispatched prompt tasks after a restart."""
    try:
        t = swarm_truth()
        for rec in swarm_registry.recent_tasks(t, 50):
            if (rec.get("kind") in (None, "prompt") and rec.get("status") in ("running", "dispatched")
                    and rec.get("session_id") and rec.get("node")):
                swarm_dispatch.track_async(rec["id"], rec["node"], rec["session_id"])
    except Exception:
        pass


if __name__ == "__main__":
    seed_store()
    if SWARM_OK:
        threading.Thread(target=chat_agent_loop, daemon=True).start()
        threading.Thread(target=reconcile_prompt_tasks, daemon=True).start()
    host = os.environ.get("SWARM_DASHBOARD_HOST", "0.0.0.0")
    port = int(os.environ.get("SWARM_DASHBOARD_PORT", "8787"))
    ThreadingHTTPServer((host, port), H).serve_forever()

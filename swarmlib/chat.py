"""Swarm chat: deterministic mention routing on top of the truth store.

Every message is a file in the truth repo (chat/messages/<id>.json), written by
the node that authored it. The master is the chat hub: it resolves mentions and
pushes each message to the mentioned nodes. A node only acts on a message when
its own name is in `mentions` - there is no fallback.
"""
import json
import os
import urllib.request

from . import registry
from . import chat_store as store
from . import redis_chat
from .chat_mentions import parse_model_commands, resolve_mentions

DASHBOARD_PORT = int(os.environ.get("SWARM_DASHBOARD_PORT", "8787"))


def node_names(t):
    return [n["name"] for n in registry.list_nodes(t)]


def resolve(t, text):
    return resolve_mentions(text or "", node_names(t), registry.master_info(t).get("master"))


_migrated = False


def _write_message(t, msg, commit=True):
    global _migrated
    try:
        if not _migrated:
            try:
                redis_chat.migrate_from_dir(t.root)
            except Exception:
                pass
            _migrated = True
        redis_chat.add(msg)
        return "redis"
    except Exception:
        store.write_message(t.root, msg)
        if commit:
            t.commit(f"chat: {msg['id']} from {msg.get('from')}",
                     f"chat/messages/{msg['id']}.json")
        return "file"


def post(t, from_node, text, kind="user", files=None, reply_to=None,
         approval_id=None, trace_of=None, extra=None, commit=True):
    """Write a chat message (Redis fast path, file fallback), resolving mentions."""
    r = resolve(t, text)
    model_commands = parse_model_commands(text or "", node_names(t))
    extra = {**(extra or {}), "unknown_mentions": r["unknown"], "all": r["all"]}
    if model_commands:
        extra["model_commands"] = [
            {"node": c["node"], "action": c["action"], "model": c["model"]}
            for c in model_commands
        ]
    msg = store.new_message(
        from_node, text or "", kind=kind, mentions=r["mentions"], files=files,
        reply_to=reply_to, approval_id=approval_id, trace_of=trace_of,
        extra=extra)
    _write_message(t, msg, commit=commit)
    if r["unknown"]:
        note = store.new_message(
            "swarm", "Unknown mention(s): " + ", ".join("@" + u for u in r["unknown"])
            + " - not routed.", kind="system")
        _write_message(t, note, commit=commit)
    return msg


def messages(t, since=None, limit=200):
    global _migrated
    try:
        if not _migrated:
            try:
                redis_chat.migrate_from_dir(t.root)
            except Exception:
                pass
            _migrated = True
        return redis_chat.messages(since=since, limit=limit)
    except Exception:
        return store.list_messages(t.root, since, limit)


def message(t, msg_id):
    try:
        return redis_chat.get(msg_id) or store.get_message(t.root, msg_id)
    except Exception:
        return store.get_message(t.root, msg_id)


def token():
    """Shared secret for node-to-node dashboard calls.

    Prefer /root/fleet/secrets/swarm.token (distributed out of band, never in
    git); fall back to the local OpenCode service password.
    """
    path = os.environ.get("SWARM_TOKEN_FILE", "/root/fleet/secrets/swarm.token")
    try:
        with open(path) as f:
            tok = f.read().strip()
        if tok:
            return tok
    except OSError:
        pass
    from .oc import password
    return password() or ""


def master_url(t):
    """Base URL of the master's dashboard, reachable over the mesh."""
    m = registry.master_info(t)
    name = m.get("master")
    if not name:
        return None
    if name == registry.node_name():
        return f"http://127.0.0.1:{DASHBOARD_PORT}"
    n = registry.get_node(t, name)
    if not n:
        return None
    host = n.get("wg_ip") or n.get("host")
    return f"http://{host}:{DASHBOARD_PORT}" if host else None


def targets(t, msg):
    """[(node, base_url)] for each mentioned node (excluding the sender)."""
    out = []
    me = registry.node_name()
    for name in msg.get("mentions") or []:
        n = registry.get_node(t, name)
        if not n:
            continue
        if name == me:
            out.append((name, f"http://127.0.0.1:{DASHBOARD_PORT}"))
        else:
            host = n.get("wg_ip") or n.get("host")
            if host:
                out.append((name, f"http://{host}:{DASHBOARD_PORT}"))
    return out


def post_json(url, payload, timeout=5):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Swarm-Token", token())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw.strip() else {}


def extract_traces(oc_messages, limit=20):
    """Best-effort list of tool calls from a SessionMessagesResponse."""
    out = []

    def walk(x):
        if len(out) >= limit:
            return
        if isinstance(x, dict):
            typ = x.get("type")
            if typ in ("tool", "tool-call", "tool-result"):
                tool = x.get("tool") or x.get("name") or (x.get("call") or {}).get("name") or "tool"
                state = x.get("state") or {}
                detail = state.get("input") if isinstance(state, dict) else None
                if detail is None:
                    detail = x.get("input") or x.get("args") or ""
                out.append({"tool": str(tool), "detail": json.dumps(detail)[:400] if detail else ""})
                return
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(oc_messages)
    return out

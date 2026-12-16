"""Dispatch prompts from a master to any node's OpenCode and record the task."""
import os

from . import registry
from .oc import OC, assistant_text, idle_outcome


def local_port():
    if os.environ.get("SWARM_LOCAL_PORT"):
        return int(os.environ["SWARM_LOCAL_PORT"])
    for p in (49374, 4096):
        if OC("127.0.0.1", p).online():
            return p
    return 4096


def endpoint_for(t, name):
    n = registry.get_node(t, name)
    if not n:
        raise RuntimeError(f"node '{name}' is not registered (swarm nodes add ...)")
    if name == registry.node_name():
        return "127.0.0.1", local_port(), "http"
    return n.get("wg_ip") or n.get("host") or "127.0.0.1", int(n.get("port") or 4096), n.get("scheme") or "http"


def dispatch(t, node, prompt, agent=None, wait=False, timeout=1800,
             parent_id=None, title=None, kind="prompt"):
    """Create a session on `node`, send `prompt`, optionally wait for the result."""
    host, port, scheme = endpoint_for(t, node)
    oc = OC(host, port, scheme=scheme, timeout=min(timeout, 120))
    info = oc.info()  # raises if the node is unreachable
    s = oc.create_session(title=title or f"swarm task from {registry.node_name()}", agent=agent)
    sid = s.get("id")
    rec = registry.new_task(t, node, prompt, session_id=sid, parent_id=parent_id,
                            title=title, kind=kind)
    try:
        oc.prompt(sid, prompt)
        registry.update_task(t, rec["id"], status="running")
    except Exception as e:
        registry.update_task(t, rec["id"], status="failed", result=str(e)[:1000])
        raise
    out = {"task": rec, "session": sid, "node": node,
           "version": info.get("version"), "endpoint": f"{host}:{port}"}
    if wait:
        oc.wait(sid, timeout=timeout)
        msgs = oc.messages(sid)
        outcome, error = idle_outcome(msgs)
        text = assistant_text(msgs)
        status = "failed" if outcome == "failed" else "done"
        registry.update_task(t, rec["id"], status=status,
                             result=(error if status == "failed" else text))
        out.update(status=status, outcome=outcome, error=error, text=text)
        if status == "failed":
            raise RuntimeError(error or "agent run failed")
    return out

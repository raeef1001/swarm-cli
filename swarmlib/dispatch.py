"""Dispatch prompts from a master to any node's OpenCode and record the task."""
import os
import threading

from . import registry
from .oc import OC, assistant_text, idle_outcome


def local_port():
    if os.environ.get("SWARM_LOCAL_PORT"):
        return int(os.environ["SWARM_LOCAL_PORT"])
    # Prefer the systemd OpenCode port (4096); legacy hosts may only run 49374.
    for p in (4096, 49374):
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


def track_async(task_id, node, session_id, timeout=3600):
    """Wait for an already-dispatched prompt in a daemon thread and finalize its task.

    Used by the dashboard when it sends a prompt with wait=False so the task card
    moves from running to done/failed with the assistant's result.
    """
    def run():
        t = None
        try:
            from .truth import Truth
            t = Truth().ensure()
            registry.update_task(t, task_id, status="running", progress=5)
            host, port, scheme = endpoint_for(t, node)
            oc = OC(host, port, scheme=scheme, timeout=min(timeout, 120))
            oc.wait(session_id, timeout=timeout)
            msgs = oc.messages(session_id)
            outcome, error = idle_outcome(msgs)
            text = assistant_text(msgs)
            status = "failed" if outcome == "failed" else "done"
            registry.update_task(t, task_id, status=status, progress=100,
                                 result=(error if status == "failed" else text))
        except Exception as e:
            try:
                if t is None:
                    from .truth import Truth
                    t = Truth().ensure()
                registry.update_task(t, task_id, status="failed", progress=100,
                                     result=str(e)[:1000])
            except Exception:
                pass
    th = threading.Thread(target=run, name="swarm-track-" + task_id, daemon=True)
    th.start()
    return th

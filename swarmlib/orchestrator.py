"""Swarm orchestrator: plan a goal, dispatch steps across nodes, track progress.

A goal becomes one parent task record with `steps[]`. Steps are executed on the
nodes of the swarm through their OpenCode HTTP APIs. Every state change updates
the truth-store task file (so the dashboard progress bar is live) and posts a
short status line to swarm chat (Redis).

No external deps. Planner uses the local OpenCode agent if reachable and falls
back to a single-step plan on the master.
"""
import json
import re
import threading
import time

from . import chat as swarm_chat
from . import dispatch as swarm_dispatch
from . import registry
from .oc import OC, assistant_text, idle_outcome
from .truth import Truth


def _online_nodes(t, names=None):
    out = []
    for n in registry.list_nodes(t):
        if names and n["name"] not in names:
            continue
        host, port, scheme = swarm_dispatch.endpoint_for(t, n["name"])
        try:
            if OC(host, port, scheme=scheme, timeout=1.5).online():
                out.append(n["name"])
        except Exception:
            continue
    return out


def _chat(t, text, kind="system", extra=None):
    try:
        message = swarm_chat.post(t, registry.node_name(), text, kind=kind,
                                  extra=extra or {})
        return message
    except Exception:
        return None


def _extract_json(text):
    if not text:
        return None
    # fenced block first, then first {...} / [...]
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", text, re.S):
        try:
            return json.loads(m.group(1).strip())
        except Exception:
            pass
    for m in re.finditer(r"(\{.*\}|\[.*\])", text, re.S):
        try:
            return json.loads(m.group(1))
        except Exception:
            continue
    return None


def _normalize_steps(raw, allowed, fallback_node):
    steps = []
    if isinstance(raw, dict):
        raw = raw.get("steps") or raw.get("tasks") or raw.get("plan") or []
    if not isinstance(raw, list):
        raw = []
    for i, st in enumerate(raw):
        if isinstance(st, str):
            st = {"title": st[:80], "prompt": st}
        if not isinstance(st, dict):
            continue
        prompt = str(st.get("prompt") or st.get("task") or st.get("title") or "").strip()
        if not prompt:
            continue
        title = str(st.get("title") or prompt[:60]).strip()[:120]
        node = str(st.get("node") or st.get("worker") or "").strip()
        if node not in allowed:
            node = fallback_node
        steps.append({
            "id": "s%d" % (len(steps) + 1),
            "title": title,
            "prompt": prompt,
            "node": node,
            "status": "pending",
            "session_id": None,
            "started": None,
            "finished": None,
            "result": None,
        })
    return steps


def make_plan(t, goal, allowed, planner_timeout=120):
    """Ask the master (local OpenCode) for a JSON plan; fall back safely."""
    me = registry.node_name()
    fallback_node = me if me in allowed else (allowed[0] if allowed else me)
    fallback = [{"title": goal[:80], "prompt": goal, "node": fallback_node}]
    try:
        host, port, scheme = swarm_dispatch.endpoint_for(t, fallback_node)
        oc = OC(host, port, scheme=scheme, timeout=30)
        if not oc.online():
            return _normalize_steps(fallback, allowed, fallback_node), "fallback-offline"
        prompt = (
            "You are the master planner of a distributed coding-agent swarm. "
            "Break the GOAL below into 1-5 concrete, sequential steps that together fully "
            "complete it. You may distribute the steps across these nodes: "
            + ", ".join(allowed) + ".\n"
            "Each step will run as an independent OpenCode agent prompt on its assigned node, "
            "so every step prompt must be self-contained (explain enough context; no reference "
            "to 'the previous agent' unless the agent lives on the same machine).\n"
            "Reply with ONLY compact JSON in exactly this shape:\n"
            '{"steps":[{"title":"short title","prompt":"self-contained instructions","node":"node-name"}]}\n\n'
            "GOAL:\n" + goal
        )
        s = oc.create_session(title="swarm planner: " + goal[:60])
        sid = s["id"]
        try:
            oc.prompt(sid, prompt)
            oc.wait(sid, timeout=planner_timeout)
            msgs = oc.messages(sid)
            outcome, error = idle_outcome(msgs)
            text = assistant_text(msgs)
            raw = _extract_json(text)
            steps = _normalize_steps(raw, allowed, fallback_node)
            if steps:
                return steps[:5], "planner"
        finally:
            try:
                oc._req("DELETE", f"/api/session/{sid}")
            except Exception:
                pass
    except Exception:
        pass
    return _normalize_steps(fallback, allowed, fallback_node), "fallback"


def _set_progress(t, tid, **kw):
    try:
        return registry.update_task(t, tid, **kw)
    except Exception:
        return None


def _execute(tid, goal, nodes=None, planner_timeout=120, retries=1):
    t = Truth().ensure()
    allowed = nodes or [n["name"] for n in registry.list_nodes(t)]
    if not allowed:
        allowed = [registry.node_name()]
    try:
        steps, plan_source = make_plan(t, goal, allowed, planner_timeout=planner_timeout)
        _set_progress(t, tid, status="running", steps=steps, progress=0,
                      meta={"nodes": allowed, "plan_source": plan_source})
        _chat(t, "🧭 Swarm task %s started (%d steps): %s" % (tid, len(steps), goal[:200]),
              extra={"task_id": tid, "event": "task.started"})
        total = len(steps)
        results = []
        for idx, step in enumerate(steps):
            step["status"] = "running"
            step["started"] = time.time()
            _set_progress(t, tid, steps=steps, progress=int(100 * idx / total))
            _chat(t, "▶ %s [%d/%d] %s → @%s" % (tid, idx + 1, total, step["title"], step["node"]),
                  extra={"task_id": tid, "step": step["id"], "node": step["node"], "event": "step.started"})
            prompt = step["prompt"]
            if "reply with" not in prompt.lower() and "return" not in prompt.lower()[-80:]:
                prompt = prompt + "\n\nWhen finished, reply with a concise summary of what you changed/verified."
            outcome_ok = False
            error_text = None
            for attempt in range(retries + 1):
                node = step["node"]
                try:
                    out = swarm_dispatch.dispatch(t, node, prompt, wait=True,
                                                  parent_id=tid, title=step["title"],
                                                  kind="goal-step")
                    step["session_id"] = out.get("session")
                    if out.get("status") == "failed":
                        outcome_ok = False
                        error_text = out.get("error") or out.get("text") or "step failed"
                    else:
                        outcome_ok = True
                        step["result"] = (out.get("text") or "")[-3000:]
                        break
                except Exception as e:
                    outcome_ok = False
                    error_text = str(e)[:500]
                if attempt < retries:
                    # retry on another online node when possible
                    candidates = [n for n in allowed if n != node]
                    replacement = None
                    for c in candidates:
                        h, p, sc = swarm_dispatch.endpoint_for(t, c)
                        try:
                            if OC(h, p, scheme=sc, timeout=1.5).online():
                                replacement = c
                                break
                        except Exception:
                            continue
                    if replacement:
                        step["node"] = replacement
                        _chat(t, "↻ %s step %s retrying on @%s" % (tid, step["id"], replacement),
                              extra={"task_id": tid, "step": step["id"], "event": "step.retry"})
            step["finished"] = time.time()
            if outcome_ok:
                step["status"] = "done"
                _chat(t, "✓ %s [%d/%d] %s on @%s finished" % (tid, idx + 1, total, step["title"], step["node"]),
                      extra={"task_id": tid, "step": step["id"], "node": step["node"], "event": "step.done"})
            else:
                step["status"] = "failed"
                step["result"] = (error_text or "failed")[-1000:]
                _chat(t, "✗ %s [%d/%d] %s on @%s failed: %s" % (
                    tid, idx + 1, total, step["title"], step["node"], (error_text or "")[:250]),
                      extra={"task_id": tid, "step": step["id"], "node": step["node"], "event": "step.failed"})
            results.append({"id": step["id"], "title": step["title"], "node": step["node"],
                            "status": step["status"], "result": step.get("result")})
            done = sum(1 for s in steps if s.get("status") == "done")
            _set_progress(t, tid, steps=steps, progress=int(100 * (idx + 1) / total))
        done = sum(1 for s in steps if s.get("status") == "done")
        failed = sum(1 for s in steps if s.get("status") == "failed")
        status = "done" if failed == 0 and done == len(steps) else ("failed" if done == 0 else "done")
        summary_lines = []
        for r in results:
            summary_lines.append("[%s] %s (%s): %s" % (
                r["status"], r["title"], r["node"],
                (r.get("result") or "").strip()[:1200]))
        summary = "\n".join(summary_lines) or "no steps executed"
        _set_progress(t, tid, status=status, progress=100, steps=steps, result=summary[:8000],
                      meta={"nodes": allowed, "plan_source": plan_source,
                            "done": done, "failed": failed, "finished": time.time()})
        mark = "✅" if status == "done" else "❌"
        _chat(t, "%s Swarm task %s %s: %d/%d steps done, %d failed. Summary:\n%s" % (
            mark, tid, status, done, len(steps), failed, summary[:1500]),
              kind="agent", extra={"task_id": tid, "event": "task.finished", "status": status})
    except Exception as e:
        _set_progress(t, tid, status="failed", result="orchestrator error: " + str(e)[:1000])
        _chat(t, "✗ Swarm task %s failed to run: %s" % (tid, str(e)[:300]),
              extra={"task_id": tid, "event": "task.failed"})


def start(t, goal, nodes=None, planner_timeout=120, background=True):
    """Create a task record and start executing the goal across the swarm."""
    rec = registry.new_task(t, "swarm", goal, kind="goal", title=goal[:120],
                            status="queued", progress=0, steps=[],
                            meta={"nodes": nodes or []})
    tid = rec["id"]
    if background:
        th = threading.Thread(target=_execute, args=(tid, goal, nodes, planner_timeout),
                              daemon=True, name="swarm-orchestrator-" + tid)
        th.start()
        return rec
    _execute(tid, goal, nodes, planner_timeout)
    return registry.get_task(t, tid)

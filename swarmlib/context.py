"""Generate the swarm context block that every OpenCode session reads.

Installed into /root/AGENTS.md (auto-discovered by OpenCode from the workspace
directory) and refreshed by `swarm sync`, so a brand-new session on any node
immediately knows which node it is, who the master is and how to reach the peers.
"""
from . import registry

START = "<!-- SWARM-CONTEXT:START (managed by swarm sync) -->"
END = "<!-- SWARM-CONTEXT:END -->"


def render(t):
    me = registry.node_name()
    n = registry.get_node(t, me) or {}
    m = registry.master_info(t)
    master = m.get("master") or "none"
    valid = registry.lease_valid(m)
    nodes = registry.list_nodes(t)
    lines = [
        START,
        "# Swarm context (auto-generated - do not edit inside this block)",
        "",
        f"You are running on node **{me}** of a {len(nodes)}-node agent swarm.",
        f"- This node: role **{'master' if master == me else 'servant'}**, "
        f"mesh `{n.get('wg_ip') or '-'}`, public `{n.get('host') or '-'}`",
        f"- Current master: **{master}** ({'lease valid' if valid else 'lease expired'})",
        "- Truth store: `/root/fleet/truth` (git-backed, mirrored to GitHub)",
        "- Dashboard: `http://127.0.0.1:8787` (OpenCode server on the local port)",
        "- Private network: WireGuard `10.77.0.0/24`",
        "- Memory: OpenCode sessions live in `/root/.local/share/opencode/opencode.db`; "
        "a new session starts empty, old sessions are in the session list",
        "",
        "Peers:",
    ]
    for x in nodes:
        if x["name"] == me:
            continue
        lines.append(f"- {x['name']} - mesh `{x.get('wg_ip') or '-'}` - {x.get('role') or 'servant'} - `ssh root@{x.get('host')}`")
    lines += [
        "",
        "Useful commands: `swarm status`, `swarm run \"goal\"` (master plans and dispatches "
        "across the swarm with progress), `swarm tasks --watch`, `swarm task \"...\" --node <node>`, "
        "`swarm mesh status`, `swarm session list`, `swarm secret list`.",
        "Swarm chat and session backups are Redis-backed on rafy-a3 (10.77.0.4:6379).",
        "Chat model control: `@node-showmodel` shows a node's model with a picker; "
        "`@node-modelswitch-<model-id>` switches it.",
        "Task routing: any task the owner gives the master from OpenCode, chat or the dashboard "
        "must be executed through the swarm (orchestrator / `swarm run` / `swarm task`), not only locally.",
        "Narrate master work in swarm chat with `swarm say \"...\"` (start, progress, done) so the "
        "owner can follow every task there.",
        "",
        "Rules: never print secret values; a node only acts on a chat message that mentions it "
        "(`@name`); the master is a lease, not a fixed machine.",
        END,
    ]
    return "\n".join(lines)


def install(t, path="/root/AGENTS.md"):
    block = render(t)
    try:
        cur = open(path).read()
    except OSError:
        cur = ""
    if START in cur and END in cur:
        pre = cur.split(START)[0]
        post = cur.split(END, 1)[1]
        new = pre + block + post
    else:
        new = (cur.rstrip() + "\n\n" if cur.strip() else "") + block + "\n"
    if new != cur:
        with open(path, "w") as f:
            f.write(new)
        return True
    return False

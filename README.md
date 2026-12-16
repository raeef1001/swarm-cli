# swarm-cli

The Rafy swarm starter kit: one command turns any Linux instance into a node of
a self-hosted coding-agent swarm, and this repo contains all the boilerplate
needed to recreate or extend the system.

## What is in this repo

| Path | Purpose |
|---|---|
| `swarm` | The CLI (`up`, `join`, `run`, `tasks`, `task`, `secret`, `mesh`, `session`, `dashboard`, `sync`, `context`, ...) |
| `swarmlib/` | Core library: git-backed truth store, node registry + master lease, OpenCode HTTP dispatch, orchestrator, Redis chat, session backups, WireGuard mesh, age-encrypted credentials, GitHub secret recovery |
| `dashboard/server.py` | Dashboard backend (stdlib Python): chat, swarm state, task progress, topology, credentials, approvals, OpenCode session transcripts, fresh pairing redirects |
| `dashboard/index.html` | Dashboard UI: Swarm Chat, Swarm & Keys, goal runner + progress bars, live system map, sessions viewer, approvals, traces, costs |
| `systemd/` | Units/timers: OpenCode worker, dashboard, 2-minute truth sync, 5-minute session backup to Redis |
| `scripts/provision.sh` | Idempotent host setup: OS packages, OpenCode binary/config, forwarding |
| `install.sh` | One-command installer: downloads/copies boilerplate, installs units, optionally joins the swarm |

## Architecture in plain terms

- **5 nodes** share a private WireGuard mesh `10.77.0.0/24`.
- One node holds the **master lease** (`registry/master.json`, TTL 600s,
  heartbeat every 2 minutes via `swarm-sync.timer`). The master is a role, not a
  fixed machine: any node can claim it with `swarm master` once the lease expires
  (or with `--force`).
- **Truth store** = a private git repo (`<owner>/swarm-truth`) mirrored to GitHub.
  Each node writes only its own registry file (`registry/nodes/<node>.json`) so
  rebases don't conflict. It stores nodes, master lease, tasks, events, and
  age-encrypted credentials.
- **OpenCode** runs on every node (`:4096`, vultr uses `:49374`) and is driven
  by the master over its HTTP API using a shared OpenCode password.
- **Swarm chat + session backups are Redis-backed** on `rafy-a3`
  (`10.77.0.4:6379`, private mesh). Chat messages live in Redis lists/hashes for
  millisecond latency; the old file-backed chat is only a fallback and is
  migrated automatically. Every node snapshots its OpenCode SQLite DB to Redis
  every 5 minutes (`swarm session list/get`). Redis has AOF persistence enabled.
- **Recovery secrets** live in a separate private repo `<owner>/swarm-secrets`:
  `age.key`, `opencode-password` (shared OpenCode server password),
  `redis.password`, `swarm.token`, `vultr.env`. A fresh node only needs a GitHub
  token to restore everything.

## Fresh master (from scratch)

```bash
curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | bash
swarm up --repo https://github.com/<owner>/swarm-truth.git --token <github-token>
```

`swarm up`:
1. clones the private truth repo with the token,
2. restores recovery secrets from `<owner>/swarm-secrets` into `/root/fleet/secrets` and `/root/.config/opencode`,
3. starts/restarts OpenCode and the dashboard if needed,
4. claims the master lease and prints the dashboard/OpenCode URLs.

## Add a new node (one command, no SSH needed)

```bash
curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | \
  bash -s -- --repo https://github.com/<owner>/swarm-truth.git \
            --token <github-token> --name rafy-a5
```

This installs packages/OpenCode/CLI/dashboard/systemd units, clones truth,
restores shared secrets, registers the node as a servant, and starts services.
After adding a node, run `swarm mesh sync` on existing nodes to distribute the
WireGuard config.

Installer options:
- `--join <master-ip>` — legacy SSH join path (use `--with-key` to copy `age.key` over SSH)
- `--repo <url> --token <token>` — bootstrap via GitHub, no SSH to master
- `--name <node>` — persist node name in `/root/fleet/node-name`
- `--secrets-repo <owner/repo>` — override recovery repo (default `<owner>/swarm-secrets`)
- `--no-provision` — skip package/OpenCode installation
- `--no-systemd` — skip unit installation/start

## Recreate the whole swarm after disaster

1. Provision one machine with the installer above.
2. Run `swarm up --repo https://github.com/<owner>/swarm-truth.git --token <github-token>` on it.
3. On each new worker run the one-command installer with a unique `--name`.
4. Run `swarm mesh sync` after adding nodes.
5. Restore session databases when needed:
   ```bash
   swarm session list
   swarm session get rafy-a3 --out /tmp/opencode/session-rafy-a3.db
   ```
6. Re-grant encrypted credentials to nodes as needed (`swarm secret list`,
   `swarm secret grant <name> <node>`). The shared `age.key` is restored from
   the private recovery repo, so existing grants remain decryptable.

## Dashboard

Open the dashboard over its allowed IP/port (see private `swarm-truth` README
for the current URL). Visiting `/` sets an `HttpOnly`, `SameSite=Lax` cookie used
to authorize browser POSTs and sensitive dashboard reads (secret reveal, age
identity, bootstrap command, OpenCode UI pairing); local requests work without
the cookie. Keep UFW on port 8787 restricted to your browser IP and the mesh.

Views:
- **Swarm Chat** — `#swarm`, mention routing (`@node`, `@all`, `@master`), model control (`@node-showmodel` + dropdown, `@node-modelswitch-<model-id>`), files, approvals, traces. Backed by Redis; each reply runs in a fresh short-lived OpenCode session seeded only with recent Redis chat so stale hidden memory cannot leak in.
- **Swarm & Keys** — master lease, node cards (OpenCode UI fresh pairing links, sessions transcript viewer), **“Give the master a goal — the swarm plans and runs it”** form with live per-task progress bars and per-step chips, single-node dispatch, credentials (age-encrypted metadata; secret values only via local/reveal controls), bootstrap panel.
- **Monitor → Topology** — live system map: browser, master dashboard/OpenCode, workers, GitHub truth repo, Redis chat + session backups, health and backup freshness, task progress; plus node registry table.
- **Agent Runs**, **Approvals**, **Traces**, **Errors**, **Evaluations**, **Cost**, **Files**.
- Fresh **OpenCode UI** pairing buttons generate one-time `/auth/connect/<code>` links via `/api/swarm/pair-go/<node>` (cookie-authenticated).

## Orchestrator: give the master a goal

CLI:
```bash
swarm run "check disk space on every node and summarize"
swarm tasks --watch
swarm tasks <task-id>
```

or dashboard Swarm view → “Run with swarm”.

Flow:
1. Creates a parent task record (`kind: goal`) in the truth store.
2. Master's local OpenCode is asked for a compact JSON plan (1–5 self-contained
   steps assigned across registered nodes). If planning fails or is unavailable,
   it falls back to a single step on the master.
3. Each step dispatches to its node via OpenCode HTTP, with one retry on another
   online node when available.
4. Parent task records `steps[]` with status/session/result, updates `progress`
   (0–100), and emits status messages to swarm chat.
5. Final summary is stored in the parent task result and posted to chat.

## Useful commands

```bash
swarm status                      # master lease, nodes, credentials, tasks with progress
swarm nodes list
swarm nodes add <name> --host <ip> --port 4096
swarm task "do X" --node rafy-a1 [--agent name] [--wait]
swarm task-status <task-id>
swarm say "deploying dashboard to all nodes"   # post progress to swarm chat
swarm session backup --force      # snapshot this node's OpenCode DB to Redis
swarm session list
swarm session get <node> --out /tmp/opencode/session.db
swarm secret set NAME --service svc --stdin --grant rafy-a1
swarm secret list | grant NAME NODE | revoke NAME
swarm mesh status | join | sync | up | down
swarm sync                        # pull --rebase + push truth, heartbeat, refresh AGENTS.md
swarm context [--install]
swarm dashboard
```

Master lease failover (manual today):
```bash
swarm master            # claim if lease expired
swarm master --force    # take over an active lease
swarm release
```
In the browser, open any node's dashboard (port 8787 is allowed from the
owner IP + mesh on every node), then use **Become master** once the lease
expires or **Force takeover** for an immediate manual failover.

## Redis keys

- `swarm:chat:messages` — list of JSON chat messages (trimmed to last 10,000)
- `swarm:chat:msg` — hash `message-id -> JSON`
- `swarm:chat:migrated` — migration marker from legacy `chat/messages/*.json`
- `swarm:session:<node>:latest` — gzipped SQLite snapshot of that node's OpenCode DB
- `swarm:sessions` — hash `node -> backup metadata {ts, sha256, size, db_size}`

Connection settings come from `SWARM_REDIS_HOST` (default `10.77.0.4`),
`SWARM_REDIS_PORT` (default `6379`), and password file
`/root/fleet/secrets/redis.password`.

## Current limits / notes

- **Failover is manual**: if the master machine dies, another node must run
  `swarm master` after lease expiry (or `--force`); there is no automatic election yet.
- **Redis is a single instance** on `rafy-a3` with AOF persistence, but no
  replica. If that machine is lost, chat/session-backup access stops until it
  recovers or is rebuilt.
- **Planner depends on master's OpenCode/model quota**; failure falls back to a
  single step on the master.
- **Legacy chat history**: older file-backed messages may contain past secrets in
  plain text; rotate anything sensitive.
- **Dashboard-local state**: approvals, uploaded files, legacy chat files and the Vultr billing cache live on each dashboard host; tasks, nodes, credentials, chat (Redis) and session transcripts are shared. To fail over with identical approvals/files, centralize them in truth/Redis or move to the new master.
- **Secret hygiene**: never commit plaintext secrets to `swarm-cli` or
  `swarm-truth`. Recovery files belong only in the private `swarm-secrets` repo.

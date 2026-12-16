# swarm-cli

One command turns any Linux instance into a node of the Rafy agent swarm.
This repo is the **boilerplate** needed to recreate or extend the system:
CLI (`swarm`), `swarmlib`, the dashboard, systemd units, and a host provisioner.

## Files

- `swarm`, `swarmlib/` — CLI, truth store, OpenCode HTTP dispatch, orchestrator,
  Redis chat + session backup, WireGuard mesh, age-encrypted secrets, GitHub
  bootstrap/secret recovery.
- `dashboard/` — live control plane (chat, swarm tasks/progress, topology map,
  credentials, approvals, traces).
- `systemd/` — OpenCode worker, dashboard, 2-minute truth sync, 5-minute
  session backup to Redis.
- `scripts/provision.sh` — idempotent OS packages + OpenCode binary/config.
- `install.sh` — one-command installer.

## Fresh master (from scratch)

```bash
curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | bash
swarm up --repo https://github.com/raeef1001/swarm-truth.git --token <github-token>
```

`swarm up` clones the private truth repo, restores recovery secrets from
`<owner>/swarm-secrets` (`age.key`, shared OpenCode password, Redis password,
swarm token, Vultr env), starts OpenCode + dashboard, and claims the master lease.

## Add a new node (one command)

```bash
curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | \
  bash -s -- --repo https://github.com/raeef1001/swarm-truth.git \
            --token <github-token> --name rafy-a5
```

Then on the master/nodes sync the WireGuard mesh:

```bash
swarm mesh sync
```

## Add a node without the installer (existing server)

```bash
curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | \
  bash -s -- --no-provision --repo https://github.com/raeef1001/swarm-truth.git \
            --token <github-token> --name rafy-a5
```

## Recreate the whole swarm after disaster

1. Provision one machine with the installer command above.
2. On it: `swarm up --repo https://github.com/raeef1001/swarm-truth.git --token <github-token>`.
3. On each new worker: run the "Add a new node" installer command with a unique `--name`.
4. `swarm mesh sync` after adding a node (uses truth registry, allocates mesh IPs).
5. Restore session databases if needed:

```bash
swarm session list
swarm session get rafy-a3 --out /tmp/opencode/session-rafy-a3.db
```

## Commands

`up`, `join` (SSH or `--repo` GitHub), `run "<goal>"` (master plans + dispatches
across swarm with progress bars), `tasks [--watch]`, `task`, `task-status`,
`status`, `nodes`, `secret`, `mesh`, `sync`, `session`, `dashboard`, `context`.

## Swarm chat + session backups on Redis

Chat messages are stored in Redis (`10.77.0.4:6379`, password from
`/root/fleet/secrets/redis.password`) for fast reads/writes; the old file store
is only a fallback and is migrated automatically. Every node snapshots its
OpenCode SQLite DB into Redis every 5 minutes.

## Recovery secrets

`<owner>/swarm-secrets` is a **private** repo holding the files a fresh node
needs before it can read anything: `age.key`, `opencode-password` (the shared
OpenCode server password), `redis.password`, `swarm.token`, `vultr.env`.
Only the GitHub token is needed to bootstrap; keep it safe.

# swarm-cli

The `swarm` CLI: one command turns any instance into the master of the swarm,
drives every servant's OpenCode over HTTP, and manages a WireGuard mesh plus
age-encrypted credentials kept in a private truth repo.

```bash
curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | bash
swarm up --repo https://github.com/<owner>/swarm-truth.git --token <github-token>
```

Commands: `up`, `master`, `join`, `status`, `nodes`, `task`, `task-status`,
`secret`, `mesh`, `sync`, `dashboard`.

"""swarmlib - shared library for the Rafy agent swarm.

Modules:
  truth     git-backed single source of truth (files, registry, tasks, events)
  registry  node registry, master lease, task records
  secrets   age-encrypted credential store stored in the truth repo
  oc        OpenCode V2 HTTP API client (master -> servant control)
"""

__version__ = "0.1.0"

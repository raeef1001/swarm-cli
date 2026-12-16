#!/usr/bin/env bash
# One-command swarm node installer.
#
# Fresh machine (installs deps, CLI, dashboard, systemd units, OpenCode):
#   curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | bash
# Then make this node the master (pulls truth + recovery secrets from GitHub):
#   swarm up --repo https://github.com/raeef1001/swarm-truth.git --token <github-token>
#
# Or install AND join an existing swarm in one command (no SSH needed):
#   curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | \
#     bash -s -- --repo https://github.com/raeef1001/swarm-truth.git --token <github-token> --name rafy-a5
#
# Options:
#   --join <master-ip>       join via SSH to an existing master (legacy path)
#   --repo <url>             truth repo URL on GitHub (join/bootstrap via GitHub)
#   --token <token>          GitHub token for private truth + swarm-secrets repos
#   --name <node-name>       node name persisted to /root/fleet/node-name
#   --secrets-repo <owner/repo>  override recovery secrets repo (default <owner>/swarm-secrets)
#   --with-key               with --join <master-ip>: copy the master age key over SSH
#   --no-provision           skip OS package / OpenCode installation
#   --no-systemd             do not install/start systemd services
set -euo pipefail

REPO="${SWARM_CLI_REPO:-raeef1001/swarm-cli}"
REF="${SWARM_CLI_REF:-main}"
DEST="${SWARM_HOME:-/root/swarm}"
DASH="${SWARM_DASHBOARD_DIR:-/root/swarm-dashboard}"
JOIN_MASTER="" JOIN_REPO="" JOIN_TOKEN="" JOIN_NAME="" SECRETS_REPO=""
WITH_KEY=0 NO_PROVISION=0 NO_SYSTEMD=0

while [ $# -gt 0 ]; do
  case "$1" in
    --join) JOIN_MASTER="${2:?}"; shift 2 ;;
    --repo) JOIN_REPO="${2:?}"; shift 2 ;;
    --token) JOIN_TOKEN="${2:?}"; shift 2 ;;
    --name) JOIN_NAME="${2:?}"; shift 2 ;;
    --secrets-repo) SECRETS_REPO="${2:?}"; shift 2 ;;
    --with-key) WITH_KEY=1; shift ;;
    --no-provision) NO_PROVISION=1; shift ;;
    --no-systemd) NO_SYSTEMD=1; shift ;;
    -h|--help) sed -n '2,25p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -d "$(dirname "${BASH_SOURCE[0]}")/swarmlib" ]; then
  SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
else
  echo "Downloading $REPO@$REF ..."
  curl -fsSL "https://github.com/$REPO/archive/refs/heads/$REF.tar.gz" | tar -xz -C "$TMP"
  SRC="$TMP/$(basename "$REPO")-$REF"
fi

if [ "$NO_PROVISION" = "0" ] && [ -f "$SRC/scripts/provision.sh" ]; then
  bash "$SRC/scripts/provision.sh"
fi

mkdir -p "$DEST" "$DASH"
rm -rf "$DEST/swarmlib"
cp -r "$SRC/swarm" "$SRC/swarmlib" "$DEST/"
cp "$SRC/dashboard/server.py" "$SRC/dashboard/index.html" "$DASH/"
chmod +x "$DEST/swarm"
mkdir -p /usr/local/bin
ln -sf "$DEST/swarm" /usr/local/bin/swarm
echo "installed $DEST/swarm -> /usr/local/bin/swarm (dashboard: $DASH)"

if [ "$NO_SYSTEMD" = "0" ] && [ -d /run/systemd/system ] && [ -d "$SRC/systemd" ]; then
  cp "$SRC"/systemd/*.service "$SRC"/systemd/*.timer /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now opencode-swarm.service swarm-dashboard.service \
    swarm-sync.timer swarm-session-backup.timer
fi

if [ -n "$JOIN_REPO" ] || [ -n "$JOIN_MASTER" ]; then
  args=()
  [ -n "$JOIN_MASTER" ] && args+=("$JOIN_MASTER")
  [ -n "$JOIN_REPO" ] && args+=(--repo "$JOIN_REPO")
  [ -n "$JOIN_TOKEN" ] && args+=(--token "$JOIN_TOKEN")
  [ -n "$JOIN_NAME" ] && args+=(--name "$JOIN_NAME")
  [ -n "$SECRETS_REPO" ] && args+=(--secrets-repo "$SECRETS_REPO")
  [ "$WITH_KEY" = "1" ] && args+=(--with-key)
  if [ "$NO_SYSTEMD" = "1" ]; then export SWARM_NO_SYSTEMD=1; fi
  "$DEST/swarm" join "${args[@]}"
fi

swarm --help | head -4

#!/usr/bin/env bash
# Install the swarm CLI on any instance.
#
#   from a checkout:   ./install.sh
#   from GitHub:       curl -fsSL https://raw.githubusercontent.com/raeef1001/swarm-cli/main/install.sh | bash
#
# Then bootstrap the swarm:
#   swarm up --repo https://github.com/<owner>/swarm-truth.git --token <github-token>
set -euo pipefail

REPO="${SWARM_CLI_REPO:-raeef1001/swarm-cli}"
REF="${SWARM_CLI_REF:-main}"
DEST="${SWARM_HOME:-/root/swarm}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

if [ -n "${BASH_SOURCE[0]:-}" ] && [ -d "$(dirname "${BASH_SOURCE[0]}")/swarmlib" ]; then
  SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
else
  echo "Downloading $REPO@$REF ..."
  curl -fsSL "https://github.com/$REPO/archive/refs/heads/$REF.tar.gz" | tar -xz -C "$TMP"
  SRC="$TMP/$(basename "$REPO")-$REF"
fi

mkdir -p "$DEST"
rm -rf "$DEST/swarmlib"
cp -r "$SRC/swarm" "$SRC/swarmlib" "$DEST/"
chmod +x "$DEST/swarm"
mkdir -p /usr/local/bin
ln -sf "$DEST/swarm" /usr/local/bin/swarm
echo "installed $DEST/swarm -> /usr/local/bin/swarm"
swarm --help | head -4

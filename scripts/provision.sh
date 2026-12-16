#!/usr/bin/env bash
# Idempotent host preparation for a swarm node: OS packages + OpenCode binary.
# Run automatically by install.sh, or manually (sudo bash scripts/provision.sh).
set -euo pipefail

need=0
for c in git curl python3 age wg wg-quick; do
  command -v "$c" >/dev/null 2>&1 || need=1
done
if [ "$need" = "1" ]; then
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y git curl ca-certificates python3 age wireguard-tools sqlite3 jq unzip iproute2
  else
    echo "WARN: install git curl python3 age wireguard-tools manually on this distro" >&2
  fi
fi

if [ ! -x /root/.opencode/bin/opencode ] && ! command -v opencode >/dev/null 2>&1; then
  echo "Installing OpenCode ..."
  if ! (curl -fsSL https://opencode.ai/install | bash); then
    echo "WARN: automatic OpenCode install failed; install OpenCode manually and put it at /root/.opencode/bin/opencode" >&2
  fi
fi

OC_DIR="${OPENCODE_CONFIG_DIR:-/root/.config/opencode}"
mkdir -p "$OC_DIR"
chmod 700 "$OC_DIR"
if [ ! -f "$OC_DIR/opencode.jsonc" ]; then
  cat > "$OC_DIR/opencode.jsonc" <<'JSON'
{
  "$schema": "https://opencode.ai/config.json"
}
JSON
fi
if [ ! -f "$OC_DIR/package.json" ]; then
  cat > "$OC_DIR/package.json" <<'JSON'
{
  "dependencies": {
    "@opencode-ai/plugin": "1.19.6"
  }
}
JSON
fi
# Placeholder credentials; `swarm up` / `swarm join` replaces them with the
# shared password from the private swarm-secrets repo.
if [ ! -f "$OC_DIR/service.json" ]; then
  python3 - "$OC_DIR" <<'PY'
import json, os, secrets, sys
d = sys.argv[1]
pw = secrets.token_urlsafe(32)
with open(os.path.join(d, "service.json"), "w") as f:
    json.dump({"password": pw}, f)
os.chmod(os.path.join(d, "service.json"), 0o600)
with open(os.path.join(d, "opencode.env"), "w") as f:
    f.write("OPENCODE_PASSWORD=" + pw + "\n")
os.chmod(os.path.join(d, "opencode.env"), 0o600)
PY
fi
if [ ! -f "$OC_DIR/opencode.env" ] && [ -f "$OC_DIR/service.json" ]; then
  python3 - "$OC_DIR" <<'PY'
import json, os, sys
d = sys.argv[1]
pw = json.load(open(os.path.join(d, "service.json")))["password"]
with open(os.path.join(d, "opencode.env"), "w") as f:
    f.write("OPENCODE_PASSWORD=" + pw + "\n")
os.chmod(os.path.join(d, "opencode.env"), 0o600)
PY
fi
# Enable forwarding for the WireGuard mesh (best effort).
if command -v sysctl >/dev/null 2>&1; then
  sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
fi
echo "provision: host packages + OpenCode config ready"

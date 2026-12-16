"""WireGuard mesh for the swarm.

Every node gets one address on a private /24 (default 10.77.0.x) on `wg0`.
Private keys never leave the node (/etc/wireguard/wg0.key, 0600); only public
keys, mesh addresses and public endpoints go into the truth registry.

  swarm mesh join     # generate keys, register this node, write config, bring up
  swarm mesh sync     # rebuild the config from the registry and reload
  swarm mesh status   # registry peers + live wg show
  swarm mesh down
"""
import os
import shutil
import subprocess

from . import registry

IFACE = os.environ.get("SWARM_WG_IFACE", "wg0")
WG_DIR = os.environ.get("SWARM_WG_DIR", "/etc/wireguard")
SUBNET = os.environ.get("SWARM_MESH_SUBNET", "10.77.0")
PORT = int(os.environ.get("SWARM_WG_PORT", "51820"))


def wg_available():
    return bool(shutil.which("wg") and shutil.which("wg-quick"))


def require_wg():
    if not wg_available():
        raise RuntimeError("wireguard-tools is missing: apt-get install -y wireguard-tools")


def key_path():
    return os.path.join(WG_DIR, f"{IFACE}.key")


def conf_path():
    return os.path.join(WG_DIR, f"{IFACE}.conf")


def ensure_keys():
    require_wg()
    os.makedirs(WG_DIR, mode=0o700, exist_ok=True)
    if not os.path.exists(key_path()):
        priv = subprocess.run(["wg", "genkey"], check=True, capture_output=True, text=True).stdout
        with open(key_path(), "w") as f:
            f.write(priv)
        os.chmod(key_path(), 0o600)
    priv = open(key_path()).read()
    pub = subprocess.run(["wg", "pubkey"], input=priv, capture_output=True, text=True, check=True).stdout.strip()
    return pub


def allocate_ip(t, name):
    n = registry.get_node(t, name) or {}
    if n.get("wg_ip"):
        return n["wg_ip"]
    used = {x.get("wg_ip") for x in registry.list_nodes(t) if x.get("wg_ip")}
    for i in range(1, 255):
        ip = f"{SUBNET}.{i}"
        if ip not in used:
            return ip
    raise RuntimeError("mesh subnet is full")


def join(t, name=None):
    name = name or registry.node_name()
    pub = ensure_keys()
    with t.lock():
        ip = allocate_ip(t, name)
        old = registry.get_node(t, name) or {}
        registry.register_node(t, name,
                               host=old.get("host") or registry.local_ip(),
                               port=old.get("port"),
                               role=old.get("role", "servant"),
                               wg_pubkey=pub, wg_ip=ip)
    t.sync()  # share the new key/address with the rest of the swarm
    return {"name": name, "wg_pubkey": pub, "wg_ip": ip}


def _peers(t, name):
    return [n for n in registry.list_nodes(t)
            if n.get("name") != name and n.get("wg_pubkey") and n.get("wg_ip")]


def render(t, name):
    me = registry.get_node(t, name)
    if not me or not me.get("wg_ip"):
        raise RuntimeError("this node has no mesh address yet: run 'swarm mesh join'")
    if not os.path.exists(key_path()):
        raise RuntimeError("no WireGuard private key here: run 'swarm mesh join'")
    priv = open(key_path()).read().strip()
    lines = ["[Interface]",
             f"Address = {me['wg_ip']}/24",
             f"ListenPort = {PORT}",
             f"PrivateKey = {priv}",
             ""]
    for n in _peers(t, name):
        lines += ["[Peer]", f"# {n['name']}",
                  f"PublicKey = {n['wg_pubkey']}",
                  f"AllowedIPs = {n['wg_ip']}/32"]
        host = n.get("host")
        if host and host not in ("127.0.0.1", "localhost"):
            lines += [f"Endpoint = {host}:{PORT}", "PersistentKeepalive = 25"]
        lines.append("")
    return "\n".join(lines)


def write_config(t, name):
    os.makedirs(WG_DIR, mode=0o700, exist_ok=True)
    with open(conf_path(), "w") as f:
        f.write(render(t, name))
    os.chmod(conf_path(), 0o600)
    return conf_path()


def iface_up():
    return subprocess.run(["wg", "show", IFACE], capture_output=True).returncode == 0


def up(t, name):
    require_wg()
    write_config(t, name)
    if iface_up():
        return reload_config()
    subprocess.run(["wg-quick", "up", IFACE], check=True, capture_output=True, text=True)
    return {"ok": True, "interface": IFACE, "action": "up"}


def reload_config():
    r = subprocess.run(["bash", "-c", f"wg syncconf {IFACE} <(wg-quick strip {IFACE})"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout)[-400:])
    return {"ok": True, "interface": IFACE, "action": "sync"}


def down():
    if not iface_up():
        return {"ok": True, "skipped": "interface not up"}
    subprocess.run(["wg-quick", "down", IFACE], check=True, capture_output=True, text=True)
    return {"ok": True, "interface": IFACE, "action": "down"}


def status(t):
    rows = []
    for n in registry.list_nodes(t):
        rows.append([n["name"], n.get("wg_ip") or "-", (n.get("wg_pubkey") or "-")[:16],
                     f"{n.get('host')}:{PORT}" if n.get("host") else "-"])
    live = ""
    if wg_available() and iface_up():
        live = subprocess.run(["wg", "show"], capture_output=True, text=True).stdout
    return {"peers": rows, "live": live}

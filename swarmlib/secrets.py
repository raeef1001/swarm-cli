"""age-encrypted credential store kept inside the truth repo.

Values are NEVER written in plaintext to git or to the metadata registry.
Each blob is encrypted to the master's age public key plus every node the
credential is granted to, so:

  * `swarm secret grant cal.com rafy-a2` lets that node decrypt it locally
  * an ungranted node (or a leaked repo) cannot read it
  * `swarm secret revoke` deletes the blob and marks it revoked

The age identity lives outside the repo (/root/fleet/secrets/age.key, 0600).
"""
import json
import os
import re
import subprocess
import tempfile
import time

KEY_FILE = os.environ.get("SWARM_AGE_KEY", "/root/fleet/secrets/age.key")
META = "credentials/registry.json"
BLOB_DIR = "credentials"


# ------------------------------------------------------------------- identity
def has_identity():
    return os.path.exists(KEY_FILE)


def ensure_identity(path=KEY_FILE):
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        r = subprocess.run(["age-keygen", "-o", path], check=True,
                           capture_output=True, text=True)
        os.chmod(path, 0o600)
    os.chmod(path, 0o600)
    return public_key(path)


def public_key(path=KEY_FILE):
    r = subprocess.run(["age-keygen", "-y", path], check=True,
                       capture_output=True, text=True)
    return r.stdout.strip()


# -------------------------------------------------------------------- helpers
def safe_name(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._") or "secret"


def blob_rel(name):
    return f"{BLOB_DIR}/{safe_name(name)}.age"


def load_meta(t):
    return t.read_json(META, {}) or {}


def save_meta(t, meta, msg="credentials: registry"):
    t.write_json(META, meta, msg=msg)


def list_secrets(t):
    meta = load_meta(t)
    out = []
    for name, rec in sorted(meta.items()):
        rec = dict(rec)
        rec["name"] = name
        out.append(rec)
    return out


# ------------------------------------------------------------------ crypto ops
def encrypt_text(text, recipients):
    if not recipients:
        raise RuntimeError("no recipients (run 'swarm master' and register node keys)")
    args = ["age", "-e"]
    for r in recipients:
        args += ["-r", r]
    p = subprocess.run(args, input=text.encode(), capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("age encrypt failed: " + p.stderr.decode(errors="replace")[:300])
    return p.stdout


def decrypt_text(blob):
    if not has_identity():
        raise RuntimeError(f"no age identity at {KEY_FILE}")
    p = subprocess.run(["age", "-d", "-i", KEY_FILE], input=blob, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("cannot decrypt: this node is not a recipient "
                           "(or the age key is missing)")
    return p.stdout.decode()


def read_blob(t, name):
    p = t.path(blob_rel(name))
    if not os.path.exists(p):
        raise FileNotFoundError(name)
    with open(p, "rb") as f:
        return f.read()


def _recipients(t, grants):
    from . import registry
    rec = []
    m = registry.master_info(t)
    if m.get("master"):
        n = registry.get_node(t, m["master"])
        if n and n.get("age_pubkey"):
            rec.append(n["age_pubkey"])
    if has_identity():
        pk = public_key()
        if pk not in rec:
            rec.append(pk)
    for g in grants:
        n = registry.get_node(t, g)
        if not n:
            raise RuntimeError(f"unknown node '{g}'")
        if not n.get("age_pubkey"):
            raise RuntimeError(f"node '{g}' has no age public key (re-run 'swarm join' from it)")
        if n["age_pubkey"] not in rec:
            rec.append(n["age_pubkey"])
    if not rec:
        raise RuntimeError("no recipients: claim master and register a node key first")
    return rec


# ------------------------------------------------------------------ public API
def set_secret(t, name, value, service="", grants=None, notes=""):
    grants = sorted(set(grants or []))
    recips = _recipients(t, grants)
    blob = encrypt_text(value, recips)
    t.write_bytes(blob_rel(name), blob)
    meta = load_meta(t)
    old = meta.get(name, {})
    meta[name] = {
        "name": name,
        "service": service or old.get("service", ""),
        "status": "active",
        "grants": grants,
        "notes": notes or old.get("notes", ""),
        "created": old.get("created", time.time()),
        "updated": time.time(),
        "recipients": len(recips),
    }
    save_meta(t, meta)
    t.append_event("credential.set", {"name": name, "service": service, "grants": grants})
    t.commit(f"credentials: set {name} ({service or 'generic'}) grants={grants}",
             blob_rel(name), META, "events/events.jsonl")
    return meta[name]


def reencrypt(t, name, grants):
    plain = decrypt_text(read_blob(t, name))
    recips = _recipients(t, grants)
    blob = encrypt_text(plain, recips)
    t.write_bytes(blob_rel(name), blob)
    meta = load_meta(t)
    rec = meta.get(name, {"name": name})
    rec.update(grants=sorted(set(grants)), recipients=len(recips), updated=time.time())
    meta[name] = rec
    save_meta(t, meta)
    t.append_event("credential.grant", {"name": name, "grants": sorted(set(grants))})
    t.commit(f"credentials: {name} grants={sorted(set(grants))}", blob_rel(name), META,
             "events/events.jsonl")
    return rec


def grant(t, name, node):
    meta = load_meta(t)
    if name not in meta:
        raise KeyError(name)
    grants = set(meta[name].get("grants") or [])
    grants.add(node)
    return reencrypt(t, name, grants)


def ungrant(t, name, node):
    meta = load_meta(t)
    if name not in meta:
        raise KeyError(name)
    grants = set(meta[name].get("grants") or [])
    grants.discard(node)
    return reencrypt(t, name, grants)


def revoke(t, name):
    meta = load_meta(t)
    if name not in meta:
        raise KeyError(name)
    rel = blob_rel(name)
    p = t.path(rel)
    if os.path.exists(p):
        os.unlink(p)
    rec = meta[name]
    rec.update(status="revoked", grants=[], revoked_at=time.time(), updated=time.time())
    meta[name] = rec
    save_meta(t, meta)
    t.append_event("credential.revoke", {"name": name})
    t.commit(f"credentials: revoke {name}", rel, META, "events/events.jsonl")
    return rec


def get_secret(t, name):
    return decrypt_text(read_blob(t, name))


def export_to_file(t, name, path, mode=0o600):
    text = get_secret(t, name)
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return path

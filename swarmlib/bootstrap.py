"""Bootstrap helpers: clone the truth repo with a GitHub token and restore secrets.

The private recovery repo (default `<owner>/swarm-secrets`) holds the files that
must exist before a fresh node can decrypt the truth store:

    age.key  redis.password  swarm.token  vultr.env

Only the GitHub token is needed to start: with it, `swarm up` / `swarm join`
can clone the truth repo and fetch those files into /root/fleet/secrets (0600).
"""
import base64
import json
import os
import subprocess
import urllib.error
import urllib.request

SECRETS_DIR = os.environ.get("SWARM_SECRETS_DIR", "/root/fleet/secrets")
SECRET_FILES = ("age.key", "redis.password", "swarm.token", "vultr.env", "opencode-password")
OPENCODE_DIR = os.environ.get("OPENCODE_CONFIG_DIR", "/root/.config/opencode")


def repo_owner(repo_url):
    u = (repo_url or "").rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    if "github.com" in u:
        tail = u.split("github.com", 1)[1].lstrip("/:")
        parts = tail.split("/")
        if parts and parts[0]:
            return parts[0]
    return "raeef1001"


def secrets_repo_name(repo_url, override=None):
    if override:
        return override
    return repo_owner(repo_url) + "/swarm-secrets"


def _api(method, path, token, data=None, timeout=20):
    req = urllib.request.Request(
        "https://api.github.com" + path, method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode()[:300]}
    except Exception as e:
        return 0, {"error": str(e)[:200]}


def restore_secrets(repo_url, token=None, secrets_repo=None, force=False):
    """Fetch recovery secret files from the private swarm-secrets repo."""
    token = token or os.environ.get("SWARM_GH_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        p = os.path.join(SECRETS_DIR, "github.token")
        if os.path.exists(p):
            token = open(p).read().strip()
    restored, skipped, errors = [], [], []
    result_changed = [False]
    os.makedirs(SECRETS_DIR, mode=0o700, exist_ok=True)
    if token:
        gp = os.path.join(SECRETS_DIR, "github.token")
        if force or not os.path.exists(gp) or not open(gp).read().strip():
            with open(gp, "w") as f:
                f.write(token)
            os.chmod(gp, 0o600)
    if not token:
        return {"ok": False, "error": "no GitHub token", "restored": [], "skipped": [], "errors": []}
    repo = secrets_repo_name(repo_url, secrets_repo)
    for fn in SECRET_FILES:
        dest = os.path.join(SECRETS_DIR, fn)
        if fn != "opencode-password" and not force and os.path.exists(dest) and os.path.getsize(dest) > 0:
            skipped.append(fn)
            continue
        st, res = _api("GET", f"/repos/{repo}/contents/{fn}", token)
        if st != 200 or not isinstance(res, dict) or "content" not in res:
            errors.append(fn + ": HTTP " + str(st))
            continue
        try:
            data = base64.b64decode(res["content"])
            if fn == "opencode-password":
                pw = data.decode().strip()
                os.makedirs(OPENCODE_DIR, mode=0o700, exist_ok=True)
                sp = os.path.join(OPENCODE_DIR, "service.json")
                old_pw = None
                try:
                    old_pw = json.load(open(sp)).get("password")
                except Exception:
                    pass
                if old_pw != pw:
                    result_changed[0] = True
                with open(sp, "w") as f:
                    json.dump({"password": pw}, f)
                os.chmod(sp, 0o600)
                ep = os.path.join(OPENCODE_DIR, "opencode.env")
                with open(ep, "w") as f:
                    f.write("OPENCODE_PASSWORD=" + pw + "\n")
                os.chmod(ep, 0o600)
            else:
                with open(dest, "wb") as f:
                    f.write(data)
                os.chmod(dest, 0o600)
            restored.append(fn)
        except Exception as e:
            errors.append(fn + ": " + str(e)[:100])
    return {"ok": not errors or bool(restored), "repo": repo, "restored": restored,
            "skipped": skipped, "errors": errors,
            "opencode_password_changed": result_changed[0]}


def clone_truth(repo, token, root):
    """Clone the truth repo using a token without storing it in .git/config."""
    if token:
        b64 = base64.b64encode(("x-access-token:" + token).encode()).decode()
        args = ["git", "-c", "http.extraHeader=AUTHORIZATION: basic " + b64,
                "clone", repo, root]
    else:
        args = ["git", "clone", repo, root]
    subprocess.run(args, check=True)

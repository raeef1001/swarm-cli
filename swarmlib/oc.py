"""OpenCode V2 HTTP API client: the master uses this to drive servant nodes.

Auth is HTTP Basic with username `opencode` and the server password
(OPENCODE_PASSWORD, or the local service password file).

Core flow for a slave task:
    s = oc.create_session(title=...)
    oc.prompt(s["id"], text)          # enqueues the prompt (async)
    oc.wait(s["id"])                 # blocks until the agent is idle
    msgs = oc.messages(s["id"])       # read the transcript
"""
import base64
import json
import os
import urllib.error
import urllib.request

PASSWORD_FILE = os.environ.get("OPENCODE_SERVICE_FILE", "/root/.config/opencode/service.json")


def password():
    pw = os.environ.get("OPENCODE_PASSWORD")
    if pw:
        return pw
    try:
        with open(PASSWORD_FILE) as f:
            return json.load(f)["password"]
    except Exception:
        return ""


class OCError(RuntimeError):
    def __init__(self, status, body, path):
        self.status = status
        self.body = body
        self.path = path
        super().__init__(f"HTTP {status} {path}: {str(body)[:300]}")


class OC:
    def __init__(self, host="127.0.0.1", port=49374, scheme="http", password=None, timeout=20):
        self.host = host
        self.port = int(port)
        self.scheme = scheme or "http"
        self.password = password if password is not None else globals()["password"]()
        self.timeout = timeout

    @property
    def base(self):
        return f"{self.scheme}://{self.host}:{self.port}"

    def _req(self, method, path, body=None, timeout=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.password:
            tok = base64.b64encode(f"opencode:{self.password}".encode()).decode()
            req.add_header("Authorization", "Basic " + tok)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                raw = json.loads(raw)
            except Exception:
                pass
            raise OCError(e.code, raw, path) from None

    # ------------------------------------------------------------------ server
    def info(self):
        return self._req("GET", "/api/info", timeout=4)

    def urls(self):
        return self.info().get("urls") or []

    def pair(self):
        """Create a one-time browser pairing code (expires in 5 minutes)."""
        return self._req("POST", "/api/pair")

    def online(self):
        try:
            self.info()
            return True
        except Exception:
            return False

    # ----------------------------------------------------------------- session
    def sessions(self):
        return self._req("GET", "/api/session")

    def create_session(self, title=None, agent=None, model=None, parent=None, metadata=None):
        body = {}
        if title:
            body["title"] = title
        if agent:
            body["agent"] = agent
        if model:
            body["model"] = model
        if parent:
            body["parentID"] = parent
        if metadata:
            body["metadata"] = metadata
        return self._req("POST", "/api/session", body).get("data", {})

    def prompt(self, session_id, text, delivery=None, files=None):
        body = {"text": text}
        if delivery:
            body["delivery"] = delivery
        if files:
            body["files"] = files
        return self._req("POST", f"/api/session/{session_id}/prompt", body)

    def wait(self, session_id, timeout=1800):
        return self._req("POST", f"/api/experimental/session/{session_id}/wait", timeout=timeout)

    def messages(self, session_id):
        return self._req("GET", f"/api/session/{session_id}/message")

    def interrupt(self, session_id):
        return self._req("POST", f"/api/session/{session_id}/interrupt")


def _message_list(messages):
    if isinstance(messages, dict):
        d = messages.get("data", messages)
        if isinstance(d, list):
            return d
        if isinstance(d, dict) and isinstance(d.get("messages"), list):
            return d["messages"]
    return messages if isinstance(messages, list) else []


def assistant_text(messages, limit=4000):
    """Best-effort flatten of a SessionMessagesResponse into assistant text."""
    chunks = []

    def walk(x):
        if isinstance(x, dict):
            typ = x.get("type")
            if typ == "text" and isinstance(x.get("text"), str):
                chunks.append(x["text"])
            elif typ in ("reasoning", "tool", "tool-call", "tool-result"):
                return
            else:
                for v in x.values():
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(_message_list(messages))
    text = "\n".join(c for c in chunks if c.strip())
    return text[-limit:]


def idle_outcome(messages):
    """Return (outcome, error_message) from the last idle message, if any."""
    for m in reversed(_message_list(messages)):
        if isinstance(m, dict) and m.get("type") == "idle":
            err = m.get("error") or {}
            return m.get("outcome"), (err.get("message") if isinstance(err, dict) else str(err))
    return None, None

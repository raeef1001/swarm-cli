"""Redis-backed swarm chat store (fast path).

All chat messages are kept in a Redis list (chronological) plus a hash for
lookups, so every node reads/writes chat in ~1 ms over the mesh. The old
file-backed truth store is kept only as an automatic fallback when Redis is
unreachable (and as a migration source for pre-existing messages).

Keys:
  swarm:chat:messages   list of JSON messages (trimmed to the last MAXLEN)
  swarm:chat:msg        hash id -> JSON message
  swarm:chat:migrated   flag set after importing legacy chat/messages files
"""
import json
import os

from .redis_client import Redis

KEY_LIST = "swarm:chat:messages"
KEY_HASH = "swarm:chat:msg"
KEY_MIGRATED = "swarm:chat:migrated"
MAXLEN = 10000


def _decode(v):
    return v.decode() if isinstance(v, bytes) else v


def add(msg, timeout=2):
    raw = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
    with Redis(timeout=timeout) as r:
        r.cmd("RPUSH", KEY_LIST, raw)
        r.cmd("HSET", KEY_HASH, msg["id"], raw)
        r.cmd("LTRIM", KEY_LIST, -MAXLEN, -1)
    return msg


def get(msg_id, timeout=2):
    with Redis(timeout=timeout) as r:
        raw = r.cmd("HGET", KEY_HASH, msg_id)
    if raw is None:
        return None
    try:
        return json.loads(_decode(raw))
    except Exception:
        return None


def messages(since=None, limit=300, timeout=2):
    with Redis(timeout=timeout) as r:
        flat = r.cmd("LRANGE", KEY_LIST, -MAXLEN, -1) or []
    out = []
    for raw in flat:
        try:
            m = json.loads(_decode(raw))
            if isinstance(m, dict) and "id" in m and "ts" in m:
                out.append(m)
        except Exception:
            continue
    out.sort(key=lambda m: (m.get("ts", 0), m.get("id", "")))
    if since:
        found = False
        for i, m in enumerate(out):
            if m.get("id") == since:
                out = out[i + 1:]
                found = True
                break
        if not found:
            # unknown cursor: return the latest `limit` messages
            pass
    if limit is not None and len(out) > limit:
        out = out[-int(limit):]
    return out


def count(timeout=2):
    with Redis(timeout=timeout) as r:
        return int(r.cmd("LLEN", KEY_LIST) or 0)


def ping(timeout=2):
    with Redis(timeout=timeout) as r:
        return _decode(r.cmd("PING"))


def migrate_from_dir(root, timeout=3):
    """Import legacy chat/messages/*.json files into Redis (once)."""
    with Redis(timeout=timeout) as r:
        if r.cmd("GET", KEY_MIGRATED) is not None:
            return 0
        msg_dir = os.path.join(root, "chat", "messages")
        count = 0
        if os.path.isdir(msg_dir):
            files = sorted(os.listdir(msg_dir))
            for name in files:
                if not name.endswith(".json"):
                    continue
                try:
                    msg = json.load(open(os.path.join(msg_dir, name), encoding="utf-8"))
                    if not isinstance(msg, dict) or "id" not in msg or "ts" not in msg:
                        continue
                    raw = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
                    r.cmd("RPUSH", KEY_LIST, raw)
                    r.cmd("HSET", KEY_HASH, msg["id"], raw)
                    count += 1
                except Exception:
                    continue
            if count:
                r.cmd("LTRIM", KEY_LIST, -MAXLEN, -1)
        r.cmd("SET", KEY_MIGRATED, str(count))
        return count

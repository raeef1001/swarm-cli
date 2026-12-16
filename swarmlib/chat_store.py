import json
import os
import tempfile
import time
import uuid
from typing import Any, Optional


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _atomic_write_json(path: str, data: Any, mode: int = 0o600) -> None:
    directory = os.path.dirname(path)
    _ensure_dir(directory)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def new_message(
    from_node: str,
    text: str,
    kind: str = "user",
    mentions: Optional[list] = None,
    files: Optional[list] = None,
    reply_to: Optional[str] = None,
    approval_id: Optional[str] = None,
    trace_of: Optional[str] = None,
    extra: Optional[dict] = None,
) -> dict:
    return {
        "id": "msg-" + uuid.uuid4().hex[:12],
        "ts": int(time.time() * 1000),
        "from": from_node,
        "kind": kind,
        "text": text,
        "mentions": mentions if mentions is not None else [],
        "files": files if files is not None else [],
        "reply_to": reply_to,
        "approval_id": approval_id,
        "trace_of": trace_of,
        "extra": extra if extra is not None else {},
    }


def validate(msg: dict) -> dict:
    if not isinstance(msg, dict):
        raise ValueError("message must be a dict")
    for key in ("id", "ts", "from", "kind", "text"):
        if key not in msg:
            raise ValueError(f"missing required field: {key}")
    if not isinstance(msg["id"], str):
        raise ValueError("id must be a string")
    if not isinstance(msg["ts"], int):
        raise ValueError("ts must be an int")
    if not isinstance(msg["from"], str):
        raise ValueError("from must be a string")
    if not isinstance(msg["kind"], str):
        raise ValueError("kind must be a string")
    if not isinstance(msg["text"], str):
        raise ValueError("text must be a string")
    return msg


def _messages_dir(root: str) -> str:
    return os.path.join(root, "chat", "messages")


def _read_dir(root: str) -> str:
    return os.path.join(root, "chat", "read")


def write_message(root: str, msg: dict) -> str:
    validate(msg)
    msg_dir = _messages_dir(root)
    _ensure_dir(msg_dir)
    path = os.path.join(msg_dir, f"{msg['id']}.json")
    _atomic_write_json(path, msg, mode=0o600)
    return path


def get_message(root: str, msg_id: str) -> Optional[dict]:
    path = os.path.join(_messages_dir(root), f"{msg_id}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError):
        return None


def list_messages(root: str, since: Optional[str] = None, limit: int = 200) -> list:
    msg_dir = _messages_dir(root)
    if not os.path.isdir(msg_dir):
        return []
    messages = []
    for name in os.listdir(msg_dir):
        if not name.endswith(".json"):
            continue
        path = os.path.join(msg_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                msg = json.load(f)
            if isinstance(msg, dict) and "id" in msg and "ts" in msg:
                messages.append(msg)
        except (json.JSONDecodeError, OSError, ValueError):
            # ignore corrupt JSON files
            continue
    messages.sort(key=lambda m: (m.get("ts", 0), m.get("id", "")))
    if since is not None:
        # return messages after `since` id (exclusive)
        found = False
        start = 0
        for i, m in enumerate(messages):
            if m.get("id") == since:
                start = i + 1
                found = True
                break
        if found:
            messages = messages[start:]
        else:
            # if since id not found, return messages with (ts,id) after? 
            # Spec says "after `since` id (exclusive)". If not found, safest is return all
            # but better to interpret as: skip until seen. If not seen, return from beginning? 
            # Common behavior: if cursor unknown, return all. We'll keep all.
            pass
    if limit is None:
        return messages
    return messages[:limit]


def read_cursor(root: str, node: str) -> Optional[str]:
    path = os.path.join(_read_dir(root), f"{node}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            last = data.get("last")
            if last is None or isinstance(last, str):
                return last
        return None
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError):
        return None


def set_cursor(root: str, node: str, msg_id: str) -> None:
    path = os.path.join(_read_dir(root), f"{node}.json")
    _atomic_write_json(path, {"last": msg_id}, mode=0o600)


def mark_read(root: str, node: str, messages: list) -> Optional[str]:
    if not messages:
        return read_cursor(root, node)
    last_id = messages[-1]["id"]
    set_cursor(root, node, last_id)
    return last_id


def add_trace(root: str, reply_id: str, from_node: str, tool: str, detail: Any) -> dict:
    msg = new_message(
        from_node=from_node,
        text=f"trace:{tool}",
        kind="trace",
        trace_of=reply_id,
        extra={"tool": tool, "detail": detail},
    )
    write_message(root, msg)
    return msg


if __name__ == "__main__":
    import shutil

    root = tempfile.mkdtemp(prefix="chat_store_test_")
    try:
        # write 3 messages
        m1 = new_message("node-a", "hello one", kind="user")
        m2 = new_message("node-b", "hello two", kind="user", mentions=["node-a"])
        m3 = new_message("node-a", "hello three", kind="user", reply_to=m1["id"])
        # ensure ordering by ts
        m1["ts"] = 1000
        m2["ts"] = 2000
        m3["ts"] = 3000
        p1 = write_message(root, m1)
        p2 = write_message(root, m2)
        p3 = write_message(root, m3)
        assert os.path.exists(p1)
        assert os.path.exists(p2)
        assert os.path.exists(p3)

        # check file mode is 0600
        st = os.stat(p1)
        assert (st.st_mode & 0o777) == 0o600, oct(st.st_mode & 0o777)

        # list them
        all_msgs = list_messages(root)
        assert [m["id"] for m in all_msgs] == [m1["id"], m2["id"], m3["id"]]

        # test since
        after_m1 = list_messages(root, since=m1["id"])
        assert [m["id"] for m in after_m1] == [m2["id"], m3["id"]]
        after_m2 = list_messages(root, since=m2["id"])
        assert [m["id"] for m in after_m2] == [m3["id"]]
        after_m3 = list_messages(root, since=m3["id"])
        assert after_m3 == []
        limited = list_messages(root, limit=2)
        assert len(limited) == 2
        assert limited[0]["id"] == m1["id"]

        # test get_message
        got = get_message(root, m2["id"])
        assert got is not None
        assert got["text"] == "hello two"
        assert get_message(root, "msg-nonexistent") is None

        # test cursor get/set
        assert read_cursor(root, "node-x") is None
        set_cursor(root, "node-x", m1["id"])
        assert read_cursor(root, "node-x") == m1["id"]
        # cursor file mode
        cursor_path = os.path.join(root, "chat", "read", "node-x.json")
        stc = os.stat(cursor_path)
        # cursor files also written atomically with 0600 by our helper
        assert (stc.st_mode & 0o777) == 0o600

        # test mark_read
        last = mark_read(root, "node-y", [m1, m2])
        assert last == m2["id"]
        assert read_cursor(root, "node-y") == m2["id"]
        # mark_read with empty list returns current cursor
        assert mark_read(root, "node-y", []) == m2["id"]

        # test add_trace
        tr = add_trace(root, m3["id"], "node-b", "shell", {"cmd": "ls"})
        assert tr["kind"] == "trace"
        assert tr["trace_of"] == m3["id"]
        assert tr["from"] == "node-b"
        assert tr["extra"]["tool"] == "shell"
        # trace should be persisted
        got_tr = get_message(root, tr["id"])
        assert got_tr is not None
        assert got_tr["kind"] == "trace"

        # test validate
        good = {"id": "msg-1", "ts": 1, "from": "n", "kind": "user", "text": "hi"}
        assert validate(good) == good
        bad_cases = [
            {},
            {"id": 1, "ts": 1, "from": "n", "kind": "user", "text": "hi"},
            {"id": "x", "ts": "1", "from": "n", "kind": "user", "text": "hi"},
            {"id": "x", "ts": 1, "from": 1, "kind": "user", "text": "hi"},
            {"id": "x", "ts": 1, "from": "n", "kind": 1, "text": "hi"},
            {"id": "x", "ts": 1, "from": "n", "kind": "user", "text": 1},
        ]
        for bad in bad_cases:
            try:
                validate(bad)
                raise AssertionError(f"expected ValueError for {bad!r}")
            except ValueError:
                pass

        # test corrupt json ignored in list_messages
        corrupt_path = os.path.join(root, "chat", "messages", "msg-corrupt.json")
        with open(corrupt_path, "w", encoding="utf-8") as f:
            f.write("{not json")
        msgs_after_corrupt = list_messages(root)
        assert [m["id"] for m in msgs_after_corrupt] == [m1["id"], m2["id"], m3["id"], tr["id"]]

        print("SELFTEST OK")
    finally:
        shutil.rmtree(root, ignore_errors=True)

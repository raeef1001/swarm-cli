"""Shared minimal Redis (RESP) client for the swarm.

Lives on rafy-a3 at 10.77.0.4:6379 over the WireGuard mesh. Password comes from
/root/fleet/secrets/redis.password (never committed). Stdlib only.
"""
import os
import socket

REDIS_HOST = os.environ.get("SWARM_REDIS_HOST", "10.77.0.4")
REDIS_PORT = int(os.environ.get("SWARM_REDIS_PORT", "6379"))
PASSWORD_FILE = os.environ.get("SWARM_REDIS_PASSWORD_FILE", "/root/fleet/secrets/redis.password")


def redis_password():
    try:
        return open(PASSWORD_FILE).read().strip()
    except OSError:
        return ""


class RedisError(RuntimeError):
    pass


class Redis:
    def __init__(self, host=None, port=None, pw=None, timeout=5):
        self.sock = socket.create_connection((host or REDIS_HOST, int(port or REDIS_PORT)),
                                             timeout=timeout)
        self.f = self.sock.makefile("rb")
        pw = redis_password() if pw is None else pw
        if pw:
            self.cmd("AUTH", pw)

    def _encode(self, args):
        out = [b"*%d\r\n" % len(args)]
        for a in args:
            if isinstance(a, bytes):
                b = a
            elif isinstance(a, str):
                b = a.encode()
            else:
                b = str(a).encode()
            out.append(b"$%d\r\n%s\r\n" % (len(b), b))
        return b"".join(out)

    def cmd(self, *args):
        try:
            self.sock.sendall(self._encode(args))
        except OSError as e:
            raise RedisError(str(e))
        line = self.f.readline()
        if not line:
            raise RedisError("redis closed the connection")
        t, rest = line[:1], line[1:-2]
        if t == b"+":
            return rest.decode()
        if t == b"-":
            raise RedisError(rest.decode())
        if t == b":":
            return int(rest)
        if t == b"$":
            n = int(rest)
            if n == -1:
                return None
            return self.f.read(n + 2)[:-2]
        if t == b"*":
            n = int(rest)
            if n == -1:
                return None
            return [self._read_reply() for _ in range(n)]
        raise RedisError("unexpected redis reply: %r" % line[:40])

    def _read_reply(self):
        line = self.f.readline()
        if not line:
            raise RedisError("redis closed the connection")
        t, rest = line[:1], line[1:-2]
        if t == b"$":
            n = int(rest)
            if n == -1:
                return None
            return self.f.read(n + 2)[:-2]
        if t == b":":
            return int(rest)
        if t == b"+":
            return rest.decode()
        if t == b"-":
            raise RedisError(rest.decode())
        if t == b"*":
            return [self._read_reply() for _ in range(int(rest))]
        raise RedisError("unexpected redis reply")

    def close(self):
        try:
            self.f.close()
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

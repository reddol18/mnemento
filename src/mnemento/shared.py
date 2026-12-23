"""One MCP server for all Claude Code sessions of a user: streamable HTTP on 127.0.0.1 (ADR-0032). Optional; the default
stays one stdio process per session (`mnemento-mcp`). Installed and started by `mnemento-service`.

Every request must carry the token. The server keeps nothing per session, so a restart is not noticed.

Imports at the top are few on purpose: Claude Code gives up on a closed port within about 7 seconds, but waits when the
port is open. So the port is opened first, and everything slow is loaded after that."""

from __future__ import annotations

import hmac
import json
import os
import socket
import sys
import time
from pathlib import Path

NAME = "mnemento"
PORT = 4992
MAX_BODY = 16 * 1024 * 1024  # ingest texts and series batches; stdio has no limit
# Python's default loop on Windows closes the listening port for good when a client hangs up before it is accepted
LOOP = "asyncio:SelectorEventLoop"
STOP_WAIT = 30  # seconds that calls in progress get when the server is asked to stop
LOG_MAX = 20_000


class ServiceError(Exception):
    """Shown to the user as it is."""


def folder() -> Path:
    """Settings with the token, the installed program and server.log. It lies beside the database, whose contents are
    worth more than the token, and has the same protection: the user's own profile."""
    d = Path(os.environ.get("MNEMENTO_SERVER_HOME") or Path.home() / ".mnemento" / "server")
    if not d.exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        d.mkdir(mode=0o700, exist_ok=True)
    return d


def settings(**change) -> dict:
    """{port, token, env: the MNEMENTO_* variables of the server, source}; made on first use, `change` is stored."""
    f = folder() / "settings.json"
    old = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    new = {"port": PORT, "env": {}, **old, **{k: v for k, v in change.items() if v is not None}}
    if not new.get("token"):
        import secrets

        new["token"] = secrets.token_urlsafe(32)
    if new != old:
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(f)
    return new


def note(text: str) -> None:
    """server.log: starts and stops, never anything from a request."""
    f = folder() / "server.log"
    try:
        old = f.read_text(encoding="utf-8")[-LOG_MAX:] if f.exists() else ""
        f.write_text(f"{old}{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n", encoding="utf-8")
    except OSError:
        pass


def ask(port: int, method: str, path: str, token: str = "", timeout: float = 2) -> dict | None:
    """One request to a server on this computer; None when nothing there answers like this program."""
    from http.client import HTTPConnection, HTTPException

    con = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        con.request(method, path, headers={"Authorization": f"Bearer {token}"} if token else {})
        d = json.loads(con.getresponse().read(10_000))
        return d if isinstance(d, dict) and d.get("name") == NAME else None
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        con.close()


class Guard:
    """Everything a request must pass before the MCP code sees it."""

    def __init__(self, app, port: int, token: str, running: set):
        self.app, self.running, self.server = app, running, None
        self.hosts = {f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()}
        self.auth = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return None
        seen: dict[bytes, list[bytes]] = {}
        for k, v in scope["headers"]:
            seen.setdefault(k.lower(), []).append(v)
        host, auth, what = seen.get(b"host", []), seen.get(b"authorization", []), (scope["method"], scope["path"])
        if len(host) != 1 or host[0].lower() not in self.hosts:  # a web page that points its name at 127.0.0.1
            return await self.reply(send, 421, error="wrong host")
        if b"origin" in seen:  # browsers send it, Claude Code does not
            return await self.reply(send, 403, error="not for browsers")
        if what == ("GET", "/health"):
            from . import __version__

            return await self.reply(send, 200, name=NAME, version=__version__, ready=True)
        if len(auth) != 1 or not hmac.compare_digest(auth[0], self.auth):
            return await self.reply(send, 401, error="token missing or wrong")
        if what == ("POST", "/stop"):
            import asyncio

            for _ in range(STOP_WAIT * 10):
                if not self.running:
                    break
                await asyncio.sleep(0.1)
            self.server.should_exit = True
            return await self.reply(send, 200, name=NAME, unfinished=len(self.running))
        return await self.app(scope, receive, send)

    @staticmethod
    async def reply(send, status: int, **body) -> None:
        data = json.dumps(body).encode()
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})


def bind(port: int) -> socket.socket:
    """The port, held exclusively. Done first, so that a second server stops at once and with a clear message."""
    s = socket.socket()
    if os.name == "nt":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)  # else another program could bind it as well
    else:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        s.listen(128)
        return s
    except OSError as e:
        s.close()
        there = ask(port, "GET", "/health")
        raise ServiceError(f"port {port} is not free: " + (
            f"{NAME} {there['version']} is already running there" if there else
            f"another program (or a server that is still starting) uses it, or Windows reserves it ({e.strerror})"
        )) from e


def serve() -> None:
    s = settings()
    port = s["port"]
    try:
        if not s["env"].get("MNEMENTO_DB"):
            raise ServiceError("no database set: run `mnemento-service install`")
        sock = bind(port)
    except ServiceError as e:
        note(f"not started: {e}")
        raise
    # what was chosen at installation, not what happens to be set where the server is started
    for k in [k for k in os.environ if k.startswith("MNEMENTO_") and k != "MNEMENTO_SERVER_HOME"]:
        del os.environ[k]
    os.environ.update(s["env"])
    import logging

    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    from . import mcp_server

    logging.disable(logging.CRITICAL)  # library messages may quote requests; server.log has only the lines below
    app = mcp_server.create_server(mcp_server.LazyKeeper()).streamable_http_app(  # type: ignore[arg-type]
        stateless_http=True, max_request_body_size=MAX_BODY,
        transport_security=TransportSecuritySettings(allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"]))
    guard = Guard(app, port, s["token"], mcp_server.RUNNING)
    guard.server = uvicorn.Server(uvicorn.Config(guard, log_config=None, access_log=False, server_header=False,
                                                 lifespan="on", timeout_graceful_shutdown=3, loop=LOOP))
    note(f"started on port {port}, pid {os.getpid()}")
    if sys.stderr:
        print(f"{NAME} on http://127.0.0.1:{port}/mcp", file=sys.stderr)
    try:
        guard.server.run(sockets=[sock])
    finally:
        left = len(mcp_server.RUNNING)
        note(f"stopped, pid {os.getpid()}" + (f", {left} call(s) cut off" if left else ""))
        if left:  # do not wait for their threads: what they were writing is undone as a whole
            os._exit(0)


if __name__ == "__main__":  # what the scheduled task starts
    try:
        serve()
    except ServiceError as e:
        sys.exit(str(e))

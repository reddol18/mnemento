"""ADR-0032: the optional shared server — who gets in, many sessions at once, start, stop, installation. Fictional data,
no model calls, no scheduled task is ever registered."""

import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from http.client import HTTPConnection
from pathlib import Path

import anyio
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mnemento import Ledger, service, shared
from mnemento.shared import ServiceError

ROOT = Path(__file__).resolve().parents[1]
TASK = {"name": "task", "version": 1, "description": "A to-do item (fictional).", "keywords": ["할 일"],
        "fields": {"title": {"type": "string", "description": "What to do.", "required": True, "indexed": True}}}
RUN = "import sys, time\nfrom mnemento import shared\n{}\nshared.serve()"
SLOW = ("from mnemento.keeper import Keeper; real = Keeper.record_series\n"
        "def slow(self, *a, **k):\n    time.sleep(3)\n    return real(self, *a, **k)\nKeeper.record_series = slow")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("MNEMENTO_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("MNEMENTO_SERVER_HOME", str(tmp_path / "server"))
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / "task.json").write_text(json.dumps(TASK), encoding="utf-8")
    shared.settings(port=free_port(), env={"MNEMENTO_DB": str(tmp_path / "t.db"), "MNEMENTO_LLM": "none",
                                           "MNEMENTO_SCHEMAS": str(tmp_path / "schemas")})
    return tmp_path


class Server:
    def __init__(self, extra=""):
        s = shared.settings()
        self.port, self.token, self.extra = s["port"], s["token"], extra
        self.start()

    def start(self, wait=True):
        # variables of the place it is started from, which must not count
        env = os.environ | {"MNEMENTO_DB": str(shared.folder() / "wrong.db"), "MNEMENTO_TZ": "nowhere"}
        self.p = subprocess.Popen([sys.executable, "-c", RUN.format(self.extra)], env=env, stderr=subprocess.PIPE)
        if wait:
            service.wait_ready(self.port)

    def raw(self, method="POST", path="/mcp", body=None, **headers):
        con = HTTPConnection("127.0.0.1", self.port, timeout=20)
        con.request(method, path, body=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
        r = con.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        con.close()
        return out

    @asynccontextmanager
    async def session(self):
        """call(tool, **arguments) of one client that stays connected."""
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, timeout=60) as http:
            async with Client(streamable_http_client(f"http://127.0.0.1:{self.port}/mcp", http_client=http)) as c:
                async def call(name, **args):
                    r = await c.call_tool(name, args)
                    return r.structured_content if not r.is_error else r.content[0].text
                yield call

    def sync(self, name, **args):
        async def go():
            async with self.session() as call:
                return await call(name, **args)
        return anyio.run(go)


@pytest.fixture
def server(home, request):
    s = Server(getattr(request, "param", ""))
    yield s
    s.p.kill()
    s.p.communicate()


# ---- who gets in ----------------------------------------------------------------------------------------------------------

def test_only_requests_with_the_token_from_programs_on_this_computer(server):
    good = {"Authorization": f"Bearer {server.token}", "Content_Type": "application/json",
            "Accept": "application/json, text/event-stream"}
    ask = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    status, headers, body = server.raw(body=ask, **good)
    assert status == 200 and b"ingest_apply" in body
    for change, want in [({"Authorization": "Bearer wrong"}, 401), ({"Authorization": ""}, 401),
                         ({"Authorization": server.token}, 401), ({"Host": "evil.example"}, 421),
                         ({"Host": f"evil.example:{server.port}"}, 421), ({"Host": "127.0.0.1:1"}, 421),
                         ({"Origin": "https://evil.example"}, 403), ({"Origin": "null"}, 403),
                         ({"Origin": f"http://127.0.0.1:{server.port}"}, 403)]:
        status, headers, body = server.raw(body=ask, **(good | change))
        assert status == want, change
        assert b"ingest_apply" not in body and server.token.encode() not in body
        assert not [h for h in headers if h.lower().startswith("access-control")]
    assert server.raw("OPTIONS", Origin="https://evil.example")[0] == 403
    assert server.raw("POST", "/stop")[0] == 401 and server.p.poll() is None
    assert server.raw(body=b"x" * (shared.MAX_BODY + 1), **good)[0] == 413


def test_health_needs_no_token_and_says_little(server):
    status, _, body = server.raw("GET", "/health")
    assert status == 200 and set(json.loads(body)) == {"name", "version", "ready"}
    assert server.raw("GET", "/health", Host="evil.example")[0] == 421


def test_consent_is_still_needed_and_only_full_paths_are_read(server, home):
    assert "explicit consent" in server.sync("ingest_apply", preview_id="x", approved_by="", user_answer="")
    assert "explicit consent" in server.sync("add_value_group", entity_type="task", field="title", phrase="p",
                                             values=["a"], approved_by="user", user_answer=" ")
    for path in ("notes", "./notes.md", "~/notes.md"):
        assert "full path" in server.sync("ingest_preview", path=path)
    (home / "empty").mkdir()
    assert "give text or path" in server.sync("ingest_preview", path=str(home / "empty"))


# ---- many sessions ---------------------------------------------------------------------------------------------------------

def test_nine_sessions_and_a_stdio_process_share_the_database(server, home):
    other = Ledger.open(home / "t.db")  # as a session that still runs its own process

    def direct():
        for i in range(20):
            other.record_event(f"task_d_{i}", "created", {"title": "d"}, "2026-10-01T10:00:00+09:00", "d",
                               entity_type="task")

    async def session(i, got):
        async with server.session() as call:
            for j in range(5):
                r = await call("record", by=f"s{i}", entity_type="task", kind="created",
                               entity_id=f"task_{i}_{j}", payload={"title": f"{i}-{j}"})
                q = await call("query", question="q", spec={"entity_type": "task", "mode": "count"})
                got.append((r["status"], q["status"]))

    async def go():
        got = []
        async with anyio.create_task_group() as tg:
            tg.start_soon(anyio.to_thread.run_sync, direct)
            for i in range(9):
                tg.start_soon(session, i, got)
        return got
    server.sync("list_schemas")  # registers the schema file
    assert anyio.run(go) == [("recorded", "answered")] * 45
    n = other.storage.fetch_all("SELECT (SELECT COUNT(*) FROM events) AS e, (SELECT COUNT(*) FROM entities) AS n, "
                                "(SELECT COUNT(*) FROM query_log) AS q")[0]
    assert (n["e"], n["n"], n["q"]) == (65, 65, 45)
    assert {r["caller"] for r in other.storage.fetch_all("SELECT caller FROM query_log")} == {"mcp/0.1.0"}
    assert not (shared.folder() / "wrong.db").exists()  # the settings count, not the environment
    other.close()


def test_the_query_log_names_a_client_that_only_sends_its_program_name(server, home):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "query", "arguments": {"question": "q", "spec": {"entity_type": "task", "mode": "count"}}}}
    status, _, body = server.raw(body=json.dumps(call), Authorization=f"Bearer {server.token}", User_Agent="some-agent/1.0 (x)",
                                 Content_Type="application/json", Accept="application/json, text/event-stream",
                                 MCP_Protocol_Version="2025-06-18")
    assert status == 200 and b"answered" in body
    ledger = Ledger.open(home / "t.db")
    assert ledger.storage.fetch_all("SELECT caller FROM query_log") == [{"caller": "some-agent/1.0"}]
    ledger.close()

@pytest.mark.parametrize("server", [SLOW], indirect=True)
def test_a_long_call_does_not_stop_the_others(server):
    done = {}
    t = threading.Thread(target=lambda: done.update(r=server.sync("record_series", by="a", entity_type="x", points=[],
                                                                  source="s")))
    t.start()
    time.sleep(1.5)
    assert server.sync("record", by="a", entity_type="task", kind="created", payload={"title": "a"})["status"] == "recorded"
    assert not done, "the long call should still be running"
    t.join()
    assert "x" in done["r"]


# ---- start and stop ----------------------------------------------------------------------------------------------------------

def test_second_server_on_the_port_stops_with_a_clear_message(server):
    r = subprocess.run([sys.executable, "-m", "mnemento.shared"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 1 and "already running there" in r.stderr and "Traceback" not in r.stderr
    assert server.raw("GET", "/health")[0] == 200
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        with pytest.raises(ServiceError, match="is not free: another program"):
            shared.bind(other.getsockname()[1])


def test_nothing_slow_is_loaded_before_the_port_is_open():
    code = ("import sys, mnemento.shared; "
            "print([m for m in ('mcp', 'uvicorn', 'jsonschema', 'pydantic', 'sqlite3', 'asyncio') if m in sys.modules])")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip() == "[]"


@pytest.mark.parametrize("server", ["real = shared.bind; shared.bind = lambda p: (real(p), time.sleep(4))[0]"],
                         indirect=True)
def test_early_clients_wait_and_a_lost_one_does_no_harm(server):
    service.stop(shared.settings())
    server.p.wait(20)
    server.start(wait=False)
    end, first = time.monotonic() + 20, None
    while not first and time.monotonic() < end:
        try:
            first = socket.create_connection(("127.0.0.1", server.port), timeout=1)
        except OSError:
            time.sleep(0.05)
    first.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH" if os.name == "nt" else "ii", 1, 0))
    first.close()  # a reset, while the server is still loading
    assert server.sync("list_schemas")["schemas"][0]["name"] == "task"
    assert shared.ask(server.port, "GET", "/health")


@pytest.mark.parametrize("server", [SLOW], indirect=True)
def test_stop_lets_a_call_finish_and_a_restart_is_not_noticed(server, home):
    done = {}
    t = threading.Thread(target=lambda: done.update(r=server.sync("record_series", by="a", entity_type="x", points=[],
                                                                  source="s")))
    t.start()
    time.sleep(1.5)
    assert service.stop(shared.settings())
    t.join()
    assert "x" in done["r"]  # its own answer: there is no such type
    assert server.p.wait(20) == 0 and service.stop(shared.settings()) is False

    async def go():
        async with server.session() as call:
            assert "schemas" in await call("list_schemas")
            await anyio.to_thread.run_sync(lambda: service.stop(shared.settings()))
            await anyio.to_thread.run_sync(server.start)
            assert "schemas" in await call("list_schemas")
    server.start()
    anyio.run(go)
    log = (shared.folder() / "server.log").read_text(encoding="utf-8")
    assert log.count("started") == 3 and server.token not in log and str(home) not in log and "record" not in log


@pytest.mark.parametrize("server", ["shared.STOP_WAIT = 0\n" + SLOW.replace("sleep(3)", "sleep(60)")], indirect=True)
def test_a_call_that_takes_too_long_does_not_keep_the_old_server_alive(server):
    t = threading.Thread(target=lambda: pytest.raises(Exception, server.sync, "record_series", by="a", entity_type="x",
                                                      points=[], source="s"), daemon=True)
    t.start()
    time.sleep(1.5)
    t0 = time.monotonic()
    assert service.stop(shared.settings())
    assert server.p.wait(20) == 0 and time.monotonic() - t0 < 15
    assert "1 call(s) cut off" in (shared.folder() / "server.log").read_text(encoding="utf-8")


# ---- installation ------------------------------------------------------------------------------------------------------------

def test_the_server_gets_the_settings_of_the_installation(home, monkeypatch):
    monkeypatch.setenv("MNEMENTO_MODEL", "haiku")
    monkeypatch.setenv("MNEMENTO_DB", str(home / "shell.db"))
    monkeypatch.setattr(service.shutil, "which", lambda n: "/somewhere/claude")
    first = service.server_env({}, None, None)
    assert first == {"MNEMENTO_DB": str((home / "shell.db").resolve()), "MNEMENTO_MODEL": "haiku",
                     "MNEMENTO_SCHEMAS": str(ROOT / "schemas"), "MNEMENTO_CLAUDE": "/somewhere/claude"}
    monkeypatch.setenv("MNEMENTO_DB", str(home / "another.db"))  # an update from another shell changes nothing
    assert service.server_env(first, None, None) == first
    assert service.server_env(first, str(home / "new.db"), None)["MNEMENTO_DB"] == str((home / "new.db").resolve())
    with pytest.raises(ServiceError, match="no such folder"):
        service.server_env({}, str(home / "no" / "t.db"), None)
    with pytest.raises(ServiceError, match="no such folder"):
        service.server_env({}, None, str(home / "no"))


def test_settings_stay_and_the_token_is_long_and_private(home):
    a = shared.settings()
    assert len(a["token"]) >= 40 and shared.settings(port=5000) == a | {"port": 5000}
    if os.name != "nt":
        assert shared.folder().stat().st_mode & 0o077 == 0
    assert shared.settings(token="")["token"] not in ("", a["token"])


def test_install_without_a_task_starts_nothing_and_does_not_show_the_token(home, monkeypatch, capsys):
    monkeypatch.setattr(service, "copy_program", lambda: None)
    monkeypatch.setattr(service, "powershell", lambda s: pytest.fail("no task was wanted"))
    service.install(port=free_port(), no_task=True)
    out = capsys.readouterr().out
    assert "not started" in out and re.search(r"claude mcp add -s user -t http mnemento http://127", out)
    assert shared.settings()["token"] not in out and str(home / "t.db") in out
    with pytest.raises(ServiceError, match="port"):
        service.install(port=80, no_task=True)
    assert service.main(["token"]) == 0 and capsys.readouterr().out.strip() == shared.settings()["token"]


def test_task_starts_python_directly_and_keeps_it_running(home):
    s = service.task_script()
    assert "pythonw.exe" in s or os.name != "nt"
    assert "'-I -m mnemento.shared'" in s and " uv " not in s and shared.settings()["token"] not in s
    for part in ("-AtLogOn", "RepetitionInterval (New-TimeSpan -Minutes 1)", "IgnoreNew",
                 "ExecutionTimeLimit ([TimeSpan]::Zero)"):
        assert part in s


@pytest.mark.skipif(os.name != "nt", reason="Task Scheduler")
def test_task_script_is_valid_up_to_the_registration(home):
    made = service.task_script().split("; Register-ScheduledTask")[0]
    out = service.powershell(made + "; $x = New-ScheduledTask -Action $a -Trigger $t -Settings $s -Principal $p; "
                             "'{0}|{1}|{2}|{3}' -f $x.Triggers[0].Repetition.Interval, $x.Settings.ExecutionTimeLimit, "
                             "$x.Settings.MultipleInstances, $x.Principal.RunLevel")
    assert out.strip() == "PT1M|PT0S|IgnoreNew|Limited", out
    assert service.powershell("Get-ScheduledTask -TaskName 'mnemento no such task' -ErrorAction SilentlyContinue") == ""
    with pytest.raises(ServiceError, match="Task Scheduler refused: .*no such task"):
        service.powershell("Get-ScheduledTask -TaskName 'mnemento no such task'")


@pytest.mark.skipif(os.name != "nt", reason="Task Scheduler")
def test_update_replaces_the_running_server_and_a_failed_one_brings_it_back(server, monkeypatch, capsys):
    asked, first = [], server.p

    def scheduler(script):  # everything but Task Scheduler itself, which a test must not touch
        asked.append(script)
        if "Register-ScheduledTask" in script:
            assert first.wait(10) == 0  # the old server ended before the new one starts
            server.start(wait=False)
    monkeypatch.setattr(service, "powershell", scheduler)
    monkeypatch.setattr(service, "python", lambda windowless=False: Path(sys.executable))
    monkeypatch.setattr(service, "copy_program", lambda: None)
    service.install()
    assert "Disable-ScheduledTask" in asked[0] and len(asked) == 2 and first is not server.p
    assert f"127.0.0.1:{server.port}/mcp" in capsys.readouterr().out

    def broken():
        raise ServiceError("uv could not install the program")
    first = server.p
    monkeypatch.setattr(service, "copy_program", broken)
    with pytest.raises(ServiceError, match="uv could not"):
        service.install()
    service.wait_ready(server.port)

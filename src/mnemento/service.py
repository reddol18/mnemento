"""`mnemento-service`: install the shared server (shared.py, ADR-0032) for this user. Running `install` again updates it.

  install [--db FILE] [--schemas DIR] [--port N] [--no-task]
  status | uninstall | token

Everything goes into ~/.mnemento/server: a copy of the program with the locked package versions, and the settings. The
MNEMENTO_* variables of the server are fixed there at installation. Claude Code's own configuration is not changed: the
commands to switch over are printed."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import shared
from .shared import NAME, ServiceError

TASK = "mnemento server"
ROOT = Path(__file__).resolve().parents[2]
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
SERVE = ["-I", "-m", "mnemento.shared"]  # -I: `python -m` must not import modules from the folder it is started in


def python(windowless: bool = False) -> Path:
    env = shared.folder() / "venv"
    if os.name == "nt":
        return env / "Scripts" / ("pythonw.exe" if windowless else "python.exe")
    return env / "bin" / "python"


def server_env(old: dict[str, str], db: str | None, schemas: str | None) -> dict[str, str]:
    """The server's MNEMENTO_* variables: what was given now, else what was installed before, else this shell's."""
    env = {k: v for k, v in os.environ.items() if k.startswith("MNEMENTO_") and k != "MNEMENTO_SERVER_HOME"} | old
    env["MNEMENTO_DB"] = full(db or env.get("MNEMENTO_DB") or Path.home() / ".mnemento" / "mnemento.db")
    if not Path(env["MNEMENTO_DB"]).parent.is_dir():
        raise ServiceError(f"no such folder: {Path(env['MNEMENTO_DB']).parent}")
    env["MNEMENTO_SCHEMAS"] = full(schemas or env.get("MNEMENTO_SCHEMAS") or ROOT / "schemas")
    if not Path(env["MNEMENTO_SCHEMAS"]).is_dir():
        raise ServiceError(f"no such folder: {env['MNEMENTO_SCHEMAS']}")
    if env.get("MNEMENTO_LLM", "claude-cli") == "claude-cli" and not Path(env.get("MNEMENTO_CLAUDE") or "").is_file():
        if claude := shutil.which("claude"):  # the PATH at logon may be another one
            env["MNEMENTO_CLAUDE"] = claude
    return env


def full(p: str | Path) -> str:
    return str(Path(p).expanduser().resolve())


def commit() -> str:
    """The commit of the source folder, "+" when files differ from it; "" without git."""
    try:
        def git(*a: str) -> str:
            return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True, check=True,
                                  **NO_WINDOW).stdout.strip()
        return git("rev-parse", "--short", "HEAD") + ("+" if git("status", "--porcelain", "src", "uv.lock") else "")
    except (OSError, subprocess.CalledProcessError):
        return ""


def install(db: str | None = None, schemas: str | None = None, port: int | None = None, no_task: bool = False) -> None:
    if not (ROOT / "uv.lock").is_file():
        raise ServiceError(f"run this from the source folder: uv --directory <folder of {NAME}> run {NAME}-service install")
    if port and not 1024 <= port <= 65535:
        raise ServiceError("port must be between 1024 and 65535")
    before = shared.settings()
    env = server_env(before["env"], db, schemas)
    task = os.name == "nt" and not no_task
    if task:
        powershell(f"Get-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue | Disable-ScheduledTask | Out-Null")
    stop(before)
    try:
        copy_program()
        shared.settings(port=port, env=env, source={"folder": str(ROOT), "commit": commit()})
    finally:  # a failed update must not leave the sessions without the old server
        if task and python(windowless=True).exists():
            powershell(task_script())
    now = shared.settings()
    if task:
        wait_ready(now["port"])
        print(f"running on http://127.0.0.1:{now['port']}/mcp and at every logon (scheduled task '{TASK}')")
    else:
        print("not started. Start command:\n  " + subprocess.list2cmdline([str(python()), *SERVE]))
    for k, v in sorted(env.items()):
        print(f"  {k} = {v}")
    print(f"""The first time, let Claude Code use it, then restart your sessions (the token is stored in ~/.claude.json):
  claude mcp remove {NAME} -s user
  claude mcp add -s user -t http {NAME} http://127.0.0.1:{now['port']}/mcp --header "Authorization: Bearer $({mine()} token)"
An entry of the same name in a project (claude mcp get {NAME}) goes before this one. Remove it, unless it is for another
database: this server has one database.""")


def mine() -> str:
    return f'uv --directory "{ROOT}" run --quiet {NAME}-service'


def uninstall() -> None:
    if os.name == "nt":
        powershell(f"Get-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue | "
                   "Unregister-ScheduledTask -Confirm:$false")
    s = shared.settings()
    print("stopped" if stop(s) else "was not running")
    shared.settings(token="")  # makes a new one: copies of the old token open nothing any more
    env = " ".join(f'-e {k}="{v}"' for k, v in sorted(s["env"].items()) if k != "MNEMENTO_CLAUDE")
    print(f"""To go back to one server per session, then restart your sessions:
  claude mcp remove {NAME} -s user
  claude mcp add {NAME} -s user {env} -- uv --directory "{ROOT}" run mnemento-mcp
After that, {shared.folder()} can be deleted. The database is not touched.""")


def status() -> int:
    s = shared.settings()
    up = shared.ask(s["port"], "GET", "/health")
    print(f"server: {up['name'] + ' ' + up['version'] + ' ready' if up else 'not answering'} on port {s['port']}")
    print(f"database: {s['env'].get('MNEMENTO_DB', 'not installed')}")
    src = s.get("source") or {}
    here = commit()
    print(f"installed from {src.get('folder', '-')} at commit {src.get('commit') or '-'}"
          + ("" if src.get("commit") == here else f"; {ROOT} is at {here or '-'}: run install to update"))
    if os.name == "nt":
        out = powershell(f"$t = Get-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue; "
                         "if ($t) { [string]$t.State } else { 'not registered' }")
        print(f"scheduled task '{TASK}': {out.strip()}")
    log = shared.folder() / "server.log"
    if log.exists():
        print("last lines of server.log:", *log.read_text(encoding="utf-8").splitlines()[-3:], sep="\n  ")
    return 0 if up else 1


def stop(s: dict) -> bool:
    """Ask a running server to finish its calls and exit, and wait until the port is free."""
    if not shared.ask(s["port"], "POST", "/stop", s["token"], timeout=shared.STOP_WAIT + 10):
        return False
    for _ in range(100):
        if not shared.ask(s["port"], "GET", "/health"):
            return True
        time.sleep(0.1)
    raise ServiceError("the running server did not stop")


def wait_ready(port: int, sec: int = 60) -> None:
    end = time.monotonic() + sec
    while not shared.ask(port, "GET", "/health"):
        if time.monotonic() > end:
            raise ServiceError(f"the server did not answer within {sec} s: see {shared.folder() / 'server.log'}")
        time.sleep(0.2)


def copy_program() -> None:
    """Not editable: later changes in the source folder do nothing until the next `install`."""
    cmd = ["uv", "sync", "--project", str(ROOT), "--frozen", "--no-dev", "--no-editable", "--reinstall-package", NAME,
           "--compile-bytecode", "--quiet"]
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    try:
        p = subprocess.run(cmd, env=env | {"UV_PROJECT_ENVIRONMENT": str(shared.folder() / "venv")})
    except OSError as e:
        raise ServiceError(f"uv could not run: {type(e).__name__}") from e
    if p.returncode:
        raise ServiceError("uv could not install the program (see above)")


def quote(s) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def task_script() -> str:
    """Per user, at logon, no time limit. The trigger repeats every minute and is ignored while the server runs, so a
    server that died for any reason is back within a minute."""
    return "; ".join([
        f"$a = New-ScheduledTaskAction -Execute {quote(python(windowless=True))} -Argument {quote(' '.join(SERVE))} "
        f"-WorkingDirectory {quote(shared.folder())}",
        "$t = New-ScheduledTaskTrigger -AtLogOn -User \"$env:USERDOMAIN\\$env:USERNAME\"",
        "$t.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date) "
        "-RepetitionInterval (New-TimeSpan -Minutes 1)).Repetition",
        "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Priority 5",
        "$p = New-ScheduledTaskPrincipal -UserId \"$env:USERDOMAIN\\$env:USERNAME\" -LogonType Interactive",
        f"Register-ScheduledTask -TaskName {quote(TASK)} -Action $a -Trigger $t -Settings $s -Principal $p -Force | Out-Null",
        f"Start-ScheduledTask -TaskName {quote(TASK)}",
    ])


def powershell(script: str) -> str:
    # "exit 0": else a task that was looked for and not found would count as a failure
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "$ErrorActionPreference = 'Stop'; " + script + "; exit 0"],
                       capture_output=True, text=True, timeout=60, **NO_WINDOW)
    if p.returncode:
        raise ServiceError(f"Task Scheduler refused: {p.stderr.strip()[:300]}")
    return p.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog=f"{NAME}-service", description="One Mnemento server for all Claude Code sessions.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install", help="install or update, start now and at every logon (Windows)")
    i.add_argument("--db", help="SQLite file (default: the installed one, MNEMENTO_DB, ~/.mnemento/mnemento.db)")
    i.add_argument("--schemas", help="folder of schema files (default: the installed one, MNEMENTO_SCHEMAS, this repository's)")
    i.add_argument("--port", type=int, help=f"default {shared.PORT}")
    i.add_argument("--no-task", action="store_true", help="register and start nothing, print the start command")
    sub.add_parser("status", help="is it running, for which database, from which commit")
    sub.add_parser("uninstall", help="stop it and remove the scheduled task")
    sub.add_parser("token", help="print the token (for `claude mcp add --header`)")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "install":
            install(a.db, a.schemas, a.port, a.no_task)
        elif a.cmd == "uninstall":
            uninstall()
        elif a.cmd == "token":
            print(shared.settings()["token"])
        else:
            return status()
    except ServiceError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

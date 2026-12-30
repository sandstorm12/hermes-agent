"""M3 lab jobs (S3-49): the agent's own named lab jobs — start, stop, status; a store with
an undo path.

Hamid's M3 milestone (S3_PERMISSIONS.md): "Do without asking: add/update calendar events and
reminders from a clear statement; write/edit vault notes; start/stop its own lab jobs;
read-only queries. Every action logged, undo path defined."

A lab job is one command started detached (its own session) and recorded in
``$HERMES_HOME/state/lab_jobs.json`` under ``jobs.<name>``::

    {"name": "nightly-scan", "command": ["python3", "/path/scan.py"], "cwd": "/path",
     "pid": 1234, "log": ".../state/lab_jobs/nightly-scan.log",
     "status": "running", "started": "2026-12-30T16:40:00"}

``start_job`` spawns it (stdin /dev/null, stdout+stderr appended to the job log),
``stop_job`` sends SIGTERM to its process group (SIGKILL after ``wait_s``) and marks the
record ``stopped`` — a pid that is already gone is still marked stopped — and ``job_status``
refreshes a running record whose pid is gone to ``exited``.

CLI (what the M3 standing-permission note names)::

    python3 lab_jobs.py start <name> -- <command...>
    python3 lab_jobs.py stop <name>
    python3 lab_jobs.py status <name>
    python3 lab_jobs.py list

Prints the JSON record (exit 2 and {"error": ...} when the name/command is wrong).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

STORE_NAME = "lab_jobs.json"

# The CLI runs by path (`python3 /opt/hermes/agent/lab_jobs.py ...`): sys.path[0] is the
# agent/ dir, so the repo root must be added for `hermes_constants`.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def state_dir() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "state"


def store_path() -> Path:
    return state_dir() / STORE_NAME


def jobs_dir() -> Path:
    return state_dir() / "lab_jobs"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load_store(path: str | Path | None = None) -> dict:
    """The job store; a missing or corrupt file is an empty store (never raises)."""
    p = Path(path) if path else store_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"jobs": {}}


def save_store(store: dict, path: str | Path | None = None) -> None:
    """Atomic write of the job store (tmp + replace)."""
    p = Path(path) if path else store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(store, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _argv(command) -> list:
    if isinstance(command, (list, tuple)):
        return [str(c) for c in command if str(c)]
    return shlex.split(str(command))


def pid_alive(pid) -> bool:
    """True when pid names a live process (a zombie — dead, not yet reaped — is not alive)."""
    try:
        pid = int(pid)
    except (ValueError, TypeError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def start_job(name: str, command, cwd: str | None = None, log: str | None = None,
              store: dict | None = None) -> dict:
    """Start a named lab job detached and record it in the store (status running)."""
    name = str(name).strip()
    if not name:
        raise ValueError("a lab job needs a name")
    argv = _argv(command)
    if not argv:
        raise ValueError("a lab job needs a command")
    if store is None:
        store = load_store()
    log_path = Path(log) if log else jobs_dir() / (name + ".log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as fh:
        proc = subprocess.Popen(argv, cwd=cwd or None, stdin=subprocess.DEVNULL,
                                stdout=fh, stderr=subprocess.STDOUT, close_fds=True,
                                start_new_session=True)
    record = {"name": name, "command": argv, "cwd": cwd or os.getcwd(), "pid": proc.pid,
              "log": str(log_path), "status": "running", "started": _now()}
    store.setdefault("jobs", {})[name] = record
    save_store(store)
    return record


def _signal_job(pid: int, sig: int) -> None:
    """Signal the job's process group (its own session), falling back to the pid."""
    try:
        os.killpg(pid, sig)
        return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def stop_job(name: str, store: dict | None = None, wait_s: float = 2.0) -> dict:
    """Stop a named lab job: SIGTERM its process group (SIGKILL after wait_s), mark it
    stopped. A pid that is already gone is still marked stopped."""
    if store is None:
        store = load_store()
    rec = store.setdefault("jobs", {}).get(name)
    if rec is None:
        raise KeyError(f"no lab job named {name!r}")
    pid = rec.get("pid")
    if pid and pid_alive(pid):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            _signal_job(int(pid), sig)
            deadline = time.time() + wait_s
            while time.time() < deadline and pid_alive(pid):
                time.sleep(0.05)
            if not pid_alive(pid):
                break
    if pid:
        try:  # reap the child when it is ours (in-process use), else ChildProcessError
            os.waitpid(int(pid), os.WNOHANG)
        except (ChildProcessError, OSError, ValueError, TypeError):
            pass
    rec["status"] = "stopped"
    rec["stopped"] = _now()
    save_store(store)
    return rec


def job_status(name: str, store: dict | None = None) -> dict:
    """Return one job's record, refreshing a dead running pid to exited."""
    if store is None:
        store = load_store()
    rec = store.setdefault("jobs", {}).get(name)
    if rec is None:
        raise KeyError(f"no lab job named {name!r}")
    if rec.get("status") == "running" and rec.get("pid") and not pid_alive(rec["pid"]):
        rec["status"] = "exited"
        rec["exited"] = _now()
        save_store(store)
    return rec


def list_jobs(store: dict | None = None) -> list:
    if store is None:
        store = load_store()
    return list(store.get("jobs", {}).values())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="lab_jobs", description="M3 lab jobs: start/stop.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start")
    p_start.add_argument("name")
    p_start.add_argument("--cwd", default=None)
    p_start.add_argument("command", nargs=argparse.REMAINDER,
                         help="-- <command...>")
    p_stop = sub.add_parser("stop")
    p_stop.add_argument("name")
    p_status = sub.add_parser("status")
    p_status.add_argument("name")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "start":
            cmd = list(a.command)
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            rec = start_job(a.name, cmd, cwd=a.cwd)
        elif a.cmd == "stop":
            rec = stop_job(a.name)
        elif a.cmd == "status":
            rec = job_status(a.name)
        else:
            rec = list_jobs()
    except (KeyError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    print(json.dumps(rec, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

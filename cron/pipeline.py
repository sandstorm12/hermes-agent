"""Declared multi-stage pipelines that advance themselves (S2-22).

A chain of long-running stages (systemd --user units or plain commands) lives in
``<HERMES_HOME>/state/pipeline.json`` — one entry per pipeline:

    {"id": "fetch", "status": "running", "deliver": "telegram:<chat>:<thread>",
     "stages": [{"name": "sample", "run": ["python3", "sample.py"], "cwd": "/path",
                 "log": "/path/sample.log", "done": "DONE sample"},
                {"name": "train", "run": ["systemd-run", "--user", "--unit=x", "--collect",
                 "python3", "train.py"], "log": "/path/train.log", "done": "DONE train",
                 "check": "systemctl --user is-active --quiet x", "timeout_s": 86400}],
     "cursor": 0, "attempts": 0, "max_attempts": 2}

``sweep()`` runs at the end of every scheduler tick under the tick lock (cron/scheduler_tick.py,
next to the stall detector), so the tick is the resident checker — no new daemon:

- the first sweep of a running pipeline starts its current stage (``run`` argv, stdout+stderr
  appended to ``log``; a shell wrapper appends a ``[pipeline-exit N]`` line when it ends);
- stage **success**: the ``done`` regex matches the current attempt's log (or, with no
  ``done``, the exit marker is 0) -> ``cursor += 1``, ``attempts = 0``; the last stage done ->
  ``status = "done"`` + one notice; else the next stage starts;
- stage **still running**: a ``check`` command exits 0 (e.g. ``systemctl --user is-active``),
  or with no ``check`` the exit marker is absent and the launched pid is alive;
- stage **failure** otherwise (ended without its done predicate, nonzero exit, timeout):
  ``attempts += 1``; below ``max_attempts`` (default 2) the stage is restarted, at the limit
  ``status = "failed"`` + one notice naming the stage and its log.

A missing ``pipeline.json`` is a no-op (idle ticks stay config-free); a corrupt file logs a
warning and is left untouched; ``done``/``failed``/``paused`` pipelines are never advanced.
Notices go to ``deliver`` through the scheduler's normal delivery lane
(``cron.scheduler._deliver_result``); no ``deliver`` -> no send.

``hermes pipeline add|list|show|pause|resume|rm`` (``hermes_cli/subcommands/pipeline.py``) is
the model-facing interface over the same store: it validates a declaration, writes it under
the same lock, and transitions status (a paused declaration is a shadow entry that never
advances until resumed). The store helpers are ``add_pipeline``, ``list_pipelines``,
``get_pipeline``, ``pause_pipeline``, ``resume_pipeline`` and ``remove_pipeline``.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shlex
import signal
import subprocess
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

STORE_NAME = "pipeline.json"
LOCK_NAME = "pipeline.lock"
DEFAULT_MAX_ATTEMPTS = 2
CHECK_TIMEOUT_S = 10.0

_START_RE = re.compile(r"^--- pipeline .* start .* ---$", re.M)
_EXIT_RE = re.compile(r"^\[pipeline-exit (-?\d+)\]\s*$", re.M)

# Popen handles this process launched, kept so finished children are reaped (no zombies in the
# gateway). A stage started by another process is checked by pid liveness / exit marker only.
_PROCS: dict[int, subprocess.Popen] = {}


def store_path() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "state" / STORE_NAME


def _reap() -> None:
    for pid, proc in list(_PROCS.items()):
        if proc.poll() is not None:
            _PROCS.pop(pid, None)


def _pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _kill_stage(pid: Any) -> None:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass


def _read_log(stage: dict) -> str:
    path = stage.get("log")
    if not path:
        return ""
    try:
        return Path(str(path)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _tail(text: str) -> str:
    """Text after the last stage-start marker: the current attempt only."""
    last = None
    for m in _START_RE.finditer(text):
        last = m
    return text[last.end():] if last else text


def _last_exit_code(tail: str) -> Optional[int]:
    code = None
    for m in _EXIT_RE.finditer(tail):
        try:
            code = int(m.group(1))
        except ValueError:
            continue
    return code


def _check_active(cmd: str) -> bool:
    try:
        r = subprocess.run(cmd, shell=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=CHECK_TIMEOUT_S)
        return r.returncode == 0
    except Exception:
        return False


def _since(iso: Any, now: datetime) -> Optional[float]:
    if not iso:
        return None
    try:
        at = datetime.fromisoformat(str(iso))
    except ValueError:
        return None
    if at.tzinfo is None and now.tzinfo is not None:
        at = at.replace(tzinfo=now.tzinfo)
    try:
        return (now - at).total_seconds()
    except Exception:
        return None


def _history(p: dict, event: str, now: datetime, **extra) -> None:
    row = {"ts": now.isoformat(), "event": event}
    row.update({k: v for k, v in extra.items() if v is not None})
    hist = p.setdefault("history", [])
    if isinstance(hist, list):
        hist.append(row)
        if len(hist) > 200:
            del hist[: len(hist) - 200]


def _default_log(p: dict, stage: dict) -> str:
    return str(store_path().parent / f"pipeline-{p.get('id', 'x')}-{stage.get('name', 'stage')}.log")


def _start_stage(p: dict, stage: dict, now: datetime, actions: list,
                 notify: Optional[Callable[[dict, str, bool], None]] = None) -> None:
    log_path = Path(str(stage.get("log") or _default_log(p, stage)))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    attempt = int(p.get("attempts") or 0) + 1
    argv = stage.get("run")
    if isinstance(argv, str):
        argv = shlex.split(argv)
    if not argv:
        _fail_stage(p, stage, now, "stage has no run command", actions, notify)
        return
    marker = (f"\n--- pipeline {p.get('id')} stage {stage.get('name')} "
              f"attempt {attempt} start {now.isoformat()} ---\n")
    wrapper = (f"{shlex.join([str(a) for a in argv])}; ec=$?; "
               f"printf '\\n[pipeline-exit %d]\\n' \"$ec\" >> {shlex.quote(str(log_path))}; exit $ec")
    try:
        with open(log_path, "ab") as fh:
            fh.write(marker.encode("utf-8"))
            proc = subprocess.Popen(
                ["/bin/sh", "-c", wrapper],
                cwd=str(stage["cwd"]) if stage.get("cwd") else None,
                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except Exception as exc:  # spawn failed: count it as a failed attempt
        _fail_stage(p, stage, now, f"could not start: {exc}", actions, notify)
        return
    _PROCS[proc.pid] = proc
    p["runtime"] = {"stage": stage.get("name"), "pid": proc.pid,
                    "started_at": now.isoformat(), "attempt": attempt}
    p["updated_at"] = now.isoformat()
    _history(p, "started", now, stage=stage.get("name"), attempt=attempt, pid=proc.pid)
    actions.append({"id": p.get("id"), "action": "started", "stage": stage.get("name"),
                    "attempt": attempt})


def _notify(p: dict, text: str, *, failure: bool,
            notify: Optional[Callable[[dict, str, bool], None]]) -> None:
    if notify is not None:
        notify(p, text, failure)
        return
    deliver = str(p.get("deliver") or "").strip()
    if not deliver or deliver == "local":
        return
    try:
        from cron import scheduler

        job = {"id": f"pipeline-{p.get('id')}", "name": f"Pipeline {p.get('id')}",
               "deliver": deliver}
        err = scheduler._deliver_result(dict(job), text, for_failure=failure)
        if err:
            logger.warning("Pipeline %s notice was not delivered: %s", p.get("id"), err)
    except Exception:
        logger.warning("Pipeline %s notice failed", p.get("id"), exc_info=True)


def _done_stage(p: dict, stage: dict, now: datetime, actions: list,
                notify: Optional[Callable[[dict, str, bool], None]]) -> None:
    cursor = int(p.get("cursor") or 0) + 1
    p["cursor"] = cursor
    p["attempts"] = 0
    p["runtime"] = {}
    p["updated_at"] = now.isoformat()
    _history(p, "done", now, stage=stage.get("name"))
    stages = p.get("stages") or []
    if cursor >= len(stages):
        p["status"] = "done"
        _history(p, "pipeline_done", now)
        _notify(p, f"✔ Pipeline '{p.get('id')}' done: {cursor} stage(s) complete.",
                failure=False, notify=notify)
        actions.append({"id": p.get("id"), "action": "done"})
        logger.info("Pipeline '%s' done (%d stages)", p.get("id"), cursor)
        return
    actions.append({"id": p.get("id"), "action": "stage_done", "stage": stage.get("name")})
    _start_stage(p, stages[cursor], now, actions, notify)


def _fail_stage(p: dict, stage: dict, now: datetime, reason: str, actions: list,
                notify: Optional[Callable[[dict, str, bool], None]] = None) -> None:
    attempts = int(p.get("attempts") or 0) + 1
    p["attempts"] = attempts
    try:
        max_attempts = max(1, int(p.get("max_attempts") or DEFAULT_MAX_ATTEMPTS))
    except (TypeError, ValueError):
        max_attempts = DEFAULT_MAX_ATTEMPTS
    p["updated_at"] = now.isoformat()
    _history(p, "failed", now, stage=stage.get("name"), attempt=attempts, reason=reason)
    if attempts < max_attempts:
        actions.append({"id": p.get("id"), "action": "retry", "stage": stage.get("name"),
                        "attempt": attempts, "reason": reason})
        logger.warning("Pipeline '%s' stage '%s' failed attempt %d/%d (%s) — retrying",
                       p.get("id"), stage.get("name"), attempts, max_attempts, reason)
        _start_stage(p, stage, now, actions, notify)
        return
    p["status"] = "failed"
    _history(p, "pipeline_failed", now)
    text = (f"⚠ Pipeline '{p.get('id')}' failed at stage '{stage.get('name')}' after "
            f"{attempts} attempt(s): {reason}. Log: {stage.get('log') or _default_log(p, stage)}")
    _notify(p, text, failure=True, notify=notify)
    actions.append({"id": p.get("id"), "action": "failed", "stage": stage.get("name"),
                    "attempts": attempts, "reason": reason})
    logger.warning("Pipeline '%s' failed at stage '%s': %s", p.get("id"),
                   stage.get("name"), reason)


def _advance(p: dict, now: datetime, actions: list,
             notify: Optional[Callable[[dict, str, bool], None]]) -> None:
    stages = p.get("stages") or []
    if not isinstance(stages, list) or not stages:
        return
    cursor = int(p.get("cursor") or 0)
    if cursor >= len(stages):
        p["status"] = "done"
        p["updated_at"] = now.isoformat()
        return
    stage = stages[cursor]
    if not isinstance(stage, dict):
        return
    rt = p.get("runtime") or {}
    if rt.get("stage") != stage.get("name"):
        _start_stage(p, stage, now, actions, notify)
        return
    text = _read_log(stage)
    tail = _tail(text)
    done_re = stage.get("done")
    if done_re and re.search(str(done_re), tail):
        _done_stage(p, stage, now, actions, notify)
        return
    exit_code = _last_exit_code(tail)
    check = stage.get("check")
    if check:
        if _check_active(str(check)):
            return
        if exit_code == 0 and not done_re:
            _done_stage(p, stage, now, actions, notify)
            return
        why = "check inactive, done predicate unmet" if done_re else f"check inactive, exit {exit_code}"
        _fail_stage(p, stage, now, why, actions, notify)
        return
    if exit_code is None:
        if _pid_alive(rt.get("pid")):
            timeout = stage.get("timeout_s")
            if timeout is not None:
                age = _since(rt.get("started_at"), now)
                try:
                    over = age is not None and age > float(timeout)
                except (TypeError, ValueError):
                    over = False
                if over:
                    _kill_stage(rt.get("pid"))
                    _fail_stage(p, stage, now, f"timeout after {timeout} s", actions, notify)
            return
        _fail_stage(p, stage, now, "process ended without an exit marker", actions, notify)
        return
    if exit_code == 0 and not done_re:
        _done_stage(p, stage, now, actions, notify)
        return
    why = (f"exit {exit_code}, done predicate unmet" if done_re
           else f"exit {exit_code}")
    _fail_stage(p, stage, now, why, actions, notify)


def _load(store: Path) -> Optional[dict]:
    try:
        text = store.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        logger.warning("Pipeline store %s is not valid JSON — left untouched", store)
        return None
    if isinstance(doc, list):
        doc = {"pipelines": doc}
    if not isinstance(doc, dict) or not isinstance(doc.get("pipelines"), list):
        logger.warning("Pipeline store %s has no pipelines list — left untouched", store)
        return None
    return doc


def _save(store: Path, doc: dict) -> None:
    store.parent.mkdir(parents=True, exist_ok=True)
    tmp = store.with_name(store.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, store)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Exclusive flock beside the store; the sweep and the CLI take the same lock."""
    lock_path = path.with_name(LOCK_NAME)
    try:
        lock_fh = open(lock_path, "a+")
    except OSError:
        lock_fh = None
    if lock_fh is not None:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        except OSError:
            lock_fh.close()
            lock_fh = None
    try:
        yield
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                lock_fh.close()


def sweep(now: Optional[datetime] = None,
          notify: Optional[Callable[[dict, str, bool], None]] = None,
          store: Optional[Path] = None) -> list[dict]:
    """One pipeline pass; returns the actions taken. ``now``/``notify``/``store`` are injectable."""
    _reap()
    path = Path(store) if store is not None else store_path()
    if not path.is_file():
        return []
    with _locked(path):
        doc = _load(path)
        if doc is None:
            return []
        if now is None:
            from hermes_time import now as _hermes_now

            now = _hermes_now()
        actions: list[dict] = []
        changed = False
        for p in doc["pipelines"]:
            if not isinstance(p, dict):
                continue
            if p.get("status", "running") != "running":
                continue
            before = json.dumps(p, sort_keys=True, default=str)
            _advance(p, now, actions, notify)
            if json.dumps(p, sort_keys=True, default=str) != before:
                changed = True
        if changed:
            _save(path, doc)
        return actions


# --- declaration interface (hermes pipeline) ------------------------------------------------

class PipelineError(ValueError):
    """A declaration or store operation was refused; the message is shown to the caller."""


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _default_now(now: Optional[datetime]) -> datetime:
    if now is not None:
        return now
    from hermes_time import now as _hermes_now

    return _hermes_now()


def validate_pipeline(spec: Any) -> list[str]:
    """Reasons ``spec`` cannot be declared; an empty list means valid."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["a pipeline spec must be a JSON object"]
    pid = spec.get("id")
    if not isinstance(pid, str) or not pid.strip():
        errors.append("missing string 'id'")
    elif not _ID_RE.match(pid):
        errors.append(f"id {pid!r} must match [A-Za-z0-9][A-Za-z0-9._-]*")
    stages = spec.get("stages")
    if not isinstance(stages, list) or not stages:
        errors.append("'stages' must be a non-empty list")
        stages = []
    names: set[str] = set()
    for i, stage in enumerate(stages):
        where = f"stage {i}"
        if not isinstance(stage, dict):
            errors.append(f"{where} must be an object")
            continue
        name = stage.get("name", f"stage{i + 1}")
        where = f"stage {i} ({name})"
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{where} has an empty name")
        elif name in names:
            errors.append(f"{where}: duplicate stage name")
        else:
            names.add(name)
        run = stage.get("run")
        if isinstance(run, str):
            run_ok = bool(run.strip())
        else:
            run_ok = (isinstance(run, list) and bool(run)
                      and all(isinstance(a, str) and a for a in run))
        if not run_ok:
            errors.append(f"{where}: 'run' must be a non-empty argv list or command string")
        done = stage.get("done")
        if done is not None:
            if not isinstance(done, str) or not done:
                errors.append(f"{where}: 'done' must be a non-empty regex string")
            else:
                try:
                    re.compile(done)
                except re.error as exc:
                    errors.append(f"{where}: 'done' regex does not compile: {exc}")
        timeout = stage.get("timeout_s")
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0
        ):
            errors.append(f"{where}: 'timeout_s' must be a positive number")
    max_attempts = spec.get("max_attempts")
    if max_attempts is not None and (
        isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1
    ):
        errors.append("'max_attempts' must be an integer >= 1")
    return errors


def _normalize_spec(spec: dict) -> dict:
    out = dict(spec)
    out["stages"] = [
        {**stage, "name": stage.get("name", f"stage{i + 1}")}
        for i, stage in enumerate(spec.get("stages") or [])
    ]
    return out


def _store_file(store: Optional[Path]) -> Path:
    return Path(store) if store is not None else store_path()


def _load_doc_or_raise(path: Path) -> dict:
    doc = _load(path)
    if doc is None:
        raise PipelineError(f"store {path} is not a valid pipeline store — left untouched")
    return doc


def add_pipeline(spec: dict, *, replace: bool = False, paused: bool = False,
                 now: Optional[datetime] = None, store: Optional[Path] = None) -> dict:
    """Write one declaration: status ``running`` (or ``paused`` for a shadow entry)."""
    errors = validate_pipeline(spec)
    if errors:
        raise PipelineError("; ".join(errors))
    path = _store_file(store)
    now = _default_now(now)
    with _locked(path):
        if path.is_file():
            doc = _load_doc_or_raise(path)
        else:
            doc = {"version": 1, "pipelines": []}
        entry = _normalize_spec(spec)
        pid = entry["id"]
        existing = next((p for p in doc["pipelines"]
                         if isinstance(p, dict) and p.get("id") == pid), None)
        if existing is not None and not replace:
            raise PipelineError(
                f"pipeline '{pid}' already declared (status="
                f"{existing.get('status', 'running')}) — use --replace")
        stamp = now.isoformat()
        entry.update({
            "status": "paused" if paused else "running",
            "cursor": 0,
            "attempts": 0,
            "runtime": {},
            "max_attempts": int(entry.get("max_attempts") or DEFAULT_MAX_ATTEMPTS),
            "created_at": stamp,
            "updated_at": stamp,
        })
        entry["history"] = [{"ts": stamp,
                             "event": "replaced" if existing is not None else "declared"}]
        if existing is not None:
            doc["pipelines"] = [p for p in doc["pipelines"]
                                if not (isinstance(p, dict) and p.get("id") == pid)]
        doc["pipelines"].append(entry)
        doc.setdefault("version", 1)
        _save(path, doc)
        return entry


def list_pipelines(*, store: Optional[Path] = None) -> list[dict]:
    """Every declared pipeline ([] when the store does not exist yet)."""
    path = _store_file(store)
    if not path.is_file():
        return []
    return [p for p in _load_doc_or_raise(path)["pipelines"] if isinstance(p, dict)]


def get_pipeline(pid: str, *, store: Optional[Path] = None) -> Optional[dict]:
    """One declared pipeline, or None when the store or the id is absent."""
    for p in list_pipelines(store=store):
        if p.get("id") == pid:
            return p
    return None


def _transition(pid: str, action: str, *, now: Optional[datetime] = None,
                store: Optional[Path] = None) -> dict:
    path = _store_file(store)
    now = _default_now(now)
    if not path.is_file():
        raise PipelineError(f"no pipeline store at {path}")
    with _locked(path):
        doc = _load_doc_or_raise(path)
        p = next((x for x in doc["pipelines"]
                  if isinstance(x, dict) and x.get("id") == pid), None)
        if p is None:
            raise PipelineError(f"no pipeline '{pid}'")
        status = p.get("status", "running")
        if action == "pause":
            if status != "running":
                raise PipelineError(f"pipeline '{pid}' is {status}, not running — nothing to pause")
            p["status"] = "paused"
        else:
            if status == "paused":
                p["status"] = "running"
            elif status == "failed":
                # retry the failed stage from scratch: clears the dead attempt's runtime marker
                p["status"] = "running"
                p["attempts"] = 0
                p["runtime"] = {}
            elif status == "running":
                raise PipelineError(f"pipeline '{pid}' is already running")
            else:
                raise PipelineError(f"pipeline '{pid}' is {status} — declare a new one with --replace")
        p["updated_at"] = now.isoformat()
        _history(p, "paused" if action == "pause" else "resumed", now)
        _save(path, doc)
        return p


def pause_pipeline(pid: str, *, now: Optional[datetime] = None,
                   store: Optional[Path] = None) -> dict:
    """Stop a running chain advancing (a stage already running keeps running)."""
    return _transition(pid, "pause", now=now, store=store)


def resume_pipeline(pid: str, *, now: Optional[datetime] = None,
                    store: Optional[Path] = None) -> dict:
    """Resume a paused chain, or retry a failed one from its failed stage."""
    return _transition(pid, "resume", now=now, store=store)


def remove_pipeline(pid: str, *, force: bool = False,
                    store: Optional[Path] = None) -> dict:
    """Delete one declaration; a running entry needs ``force`` (its stage keeps running)."""
    path = _store_file(store)
    if not path.is_file():
        raise PipelineError(f"no pipeline store at {path}")
    with _locked(path):
        doc = _load_doc_or_raise(path)
        p = next((x for x in doc["pipelines"]
                  if isinstance(x, dict) and x.get("id") == pid), None)
        if p is None:
            raise PipelineError(f"no pipeline '{pid}'")
        if p.get("status", "running") == "running" and not force:
            raise PipelineError(
                f"pipeline '{pid}' is running — `hermes pipeline rm {pid} --force` removes the "
                "entry anyway (a stage process it started keeps running)")
        doc["pipelines"] = [x for x in doc["pipelines"]
                            if not (isinstance(x, dict) and x.get("id") == pid)]
        _save(path, doc)
        return p

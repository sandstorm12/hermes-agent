"""``hermes pipeline`` — declare and inspect self-advancing multi-stage pipelines (S2-22).

A pipeline is a declared chain of long-running stages in ``<HERMES_HOME>/state/pipeline.json``;
the scheduler tick (``cron.pipeline.sweep``) starts the next stage when the current stage's
``done`` regex matches its log, retries a stage that ends without it up to ``max_attempts``,
and marks the pipeline failed with one notice. This subcommand is the model-facing interface
over that store: validate + write a declaration without hand-editing JSON, list what is
declared, pause/resume/remove.

    hermes pipeline add spec.json [--replace] [--paused]
    hermes pipeline list [--json]
    hermes pipeline show <id> [--json]
    hermes pipeline pause <id> | resume <id>
    hermes pipeline rm <id> [--force]

The spec file is one pipeline object, a list of them, or ``{"pipelines": [...]}``:

    {"id": "fetch", "deliver": "telegram:<chat>:<thread>", "max_attempts": 2,
     "stages": [
       {"name": "sample", "run": ["python3", "sample.py"], "cwd": "/path",
        "log": "/path/sample.log", "done": "DONE sample"},
       {"name": "train", "run": ["systemd-run", "--user", "--unit=fetch-train", "--collect",
                                 "python3", "train.py"], "log": "/path/train.log",
        "done": "DONE train", "check": "systemctl --user is-active --quiet fetch-train",
        "timeout_s": 86400}
     ]}

Stage keys: ``name``, ``run`` (argv list or command string), ``cwd``, ``log`` (stdout+stderr
are appended; default ``state/pipeline-<id>-<stage>.log``), ``done`` (regex searched in the
current attempt's log tail), ``check`` (command exiting 0 while the stage is active),
``timeout_s``. ``--paused`` writes a shadow declaration: listed, never advanced until
``resume``. ``resume`` also retries a ``failed`` pipeline from its failed stage.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _err(message: str) -> int:
    print(f"pipeline: {message}", file=sys.stderr)
    return 1


def _read_specs(path_text: str) -> list:
    path = Path(path_text).expanduser()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}")
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}")
    if isinstance(doc, dict) and isinstance(doc.get("pipelines"), list):
        return doc["pipelines"]
    if isinstance(doc, list):
        return doc
    return [doc]


def _run_text(run) -> str:
    if isinstance(run, list):
        return " ".join(str(a) for a in run)
    return str(run)


def _stage_state(i: int, p: dict) -> str:
    cursor = int(p.get("cursor") or 0)
    status = p.get("status", "running")
    if i < cursor:
        return "done"
    if i > cursor:
        return "pending"
    if status == "failed":
        return "failed"
    if status == "done":
        return "done"
    if status == "paused":
        return "paused"
    return "current"


def _history_line(row: dict) -> str:
    bits = [str(row.get("ts", "")), str(row.get("event", ""))]
    for key in ("stage", "attempt", "reason", "pid", "paused"):
        if row.get(key) not in (None, ""):
            bits.append(f"{key}={row[key]}")
    return "  ".join(bits)


def cmd_pipeline_add(args) -> int:
    from cron.pipeline import PipelineError, add_pipeline

    try:
        specs = _read_specs(args.spec)
    except ValueError as exc:
        return _err(str(exc))
    if not specs:
        return _err(f"{args.spec} declares no pipelines")
    for spec in specs:
        try:
            entry = add_pipeline(spec, replace=args.replace, paused=args.paused)
        except PipelineError as exc:
            return _err(str(exc))
        n = len(entry.get("stages") or [])
        print(f"declared pipeline '{entry['id']}': {n} stage(s), status={entry['status']}")
        if args.paused:
            print(f"  paused (shadow): it will not advance until `hermes pipeline resume "
                  f"{entry['id']}` — the scheduler tick starts stage 0 then.")
    return 0


def cmd_pipeline_list(args) -> int:
    from cron.pipeline import (DEFAULT_MAX_ATTEMPTS, PipelineError, list_pipelines,
                               store_path)

    try:
        pipelines = list_pipelines()
    except PipelineError as exc:
        return _err(str(exc))
    if args.json:
        print(json.dumps(pipelines, indent=1))
        return 0
    if not pipelines:
        print(f"no pipelines declared ({store_path()})")
        return 0
    print(f"{'id':<16} {'status':<8} {'stages':<7} {'attempts':<8} updated")
    for p in pipelines:
        stages = p.get("stages") or []
        cursor = int(p.get("cursor") or 0)
        attempts = int(p.get("attempts") or 0)
        max_attempts = int(p.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
        print(f"{str(p.get('id')):<16} {str(p.get('status', 'running')):<8} "
              f"{cursor}/{len(stages):<5} {attempts}/{max_attempts:<6} "
              f"{p.get('updated_at') or '-'}")
    return 0


def cmd_pipeline_show(args) -> int:
    from cron.pipeline import (DEFAULT_MAX_ATTEMPTS, PipelineError, get_pipeline)

    try:
        p = get_pipeline(args.id)
    except PipelineError as exc:
        return _err(str(exc))
    if p is None:
        return _err(f"no pipeline '{args.id}'")
    if args.json:
        print(json.dumps(p, indent=1))
        return 0
    stages = p.get("stages") or []
    cursor = int(p.get("cursor") or 0)
    attempts = int(p.get("attempts") or 0)
    max_attempts = int(p.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)
    print(f"id: {p.get('id')}   status: {p.get('status', 'running')}")
    print(f"stages: {cursor}/{len(stages)}   attempts: {attempts}/{max_attempts}   "
          f"updated: {p.get('updated_at') or '-'}")
    if p.get("deliver"):
        print(f"deliver: {p['deliver']}")
    for i, stage in enumerate(stages):
        if not isinstance(stage, dict):
            continue
        line = (f"stage {i}  {stage.get('name') or f'stage{i + 1}'}  "
                f"[{_stage_state(i, p)}]  run: {_run_text(stage.get('run'))}")
        for key in ("cwd", "log", "done", "check", "timeout_s"):
            if stage.get(key) not in (None, ""):
                line += f"  {key}: {stage[key]}"
        print(line)
    history = p.get("history") or []
    if history:
        print(f"history ({len(history)}, last 10):")
        for row in history[-10:]:
            if isinstance(row, dict):
                print(f"  {_history_line(row)}")
    return 0


def cmd_pipeline_pause(args) -> int:
    from cron.pipeline import PipelineError, pause_pipeline

    try:
        pause_pipeline(args.id)
    except PipelineError as exc:
        return _err(str(exc))
    print(f"paused pipeline '{args.id}' — a stage already running keeps running; the chain "
          f"will not advance until `hermes pipeline resume {args.id}`")
    return 0


def cmd_pipeline_resume(args) -> int:
    from cron.pipeline import PipelineError, resume_pipeline

    try:
        p = resume_pipeline(args.id)
    except PipelineError as exc:
        return _err(str(exc))
    print(f"resumed pipeline '{args.id}' (status={p.get('status', 'running')}) — the next "
          "scheduler tick advances it")
    return 0


def cmd_pipeline_rm(args) -> int:
    from cron.pipeline import PipelineError, remove_pipeline

    try:
        p = remove_pipeline(args.id, force=args.force)
    except PipelineError as exc:
        return _err(str(exc))
    print(f"removed pipeline '{args.id}' (was {p.get('status', 'running')})")
    return 0


def build_pipeline_parser(subparsers) -> None:
    """Attach the ``pipeline`` subcommand tree to ``subparsers``."""
    parser = subparsers.add_parser(
        "pipeline",
        help="Declare and inspect self-advancing multi-stage pipelines (state/pipeline.json)",
        description="A pipeline is a declared chain of long-running stages that keeps going "
            "without a session turn: the scheduler tick starts the next stage when the current "
            "stage's `done` regex matches its log, retries a stage that ends without it, and "
            "marks the pipeline failed with one notice to its `deliver` target.")
    subs = parser.add_subparsers(dest="pipeline_action", metavar="COMMAND")

    p_add = subs.add_parser("add", help="Declare a pipeline from a JSON spec file")
    p_add.add_argument(
        "spec", help="JSON file: one pipeline object, a list of them, or {\"pipelines\": [...]}")
    p_add.add_argument("--replace", action="store_true",
                       help="Replace an existing declaration with the same id")
    p_add.add_argument("--paused", action="store_true",
                       help="Declare paused (shadow entry: listed, never advanced until resume)")
    p_add.set_defaults(func=cmd_pipeline_add)

    p_list = subs.add_parser("list", help="List declared pipelines")
    p_list.add_argument("--json", action="store_true", help="Emit the pipelines as JSON")
    p_list.set_defaults(func=cmd_pipeline_list)

    p_show = subs.add_parser("show", help="Show one pipeline's stages and history")
    p_show.add_argument("id")
    p_show.add_argument("--json", action="store_true", help="Emit the pipeline as JSON")
    p_show.set_defaults(func=cmd_pipeline_show)

    p_pause = subs.add_parser("pause", help="Stop a running chain advancing")
    p_pause.add_argument("id")
    p_pause.set_defaults(func=cmd_pipeline_pause)

    p_resume = subs.add_parser(
        "resume", help="Resume a paused pipeline, or retry a failed one from its failed stage")
    p_resume.add_argument("id")
    p_resume.set_defaults(func=cmd_pipeline_resume)

    p_rm = subs.add_parser("rm", aliases=["remove"], help="Remove a declaration")
    p_rm.add_argument("id")
    p_rm.add_argument("--force", action="store_true",
                      help="Remove even while running (a stage process keeps running)")
    p_rm.set_defaults(func=cmd_pipeline_rm)

    def _usage(_args: argparse.Namespace) -> int:
        parser.print_help()
        return 2

    parser.set_defaults(func=_usage)

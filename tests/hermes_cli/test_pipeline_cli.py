"""S2-22d: ``hermes pipeline`` — the model-facing CLI over cron.pipeline's store.

add validates and writes a declaration (running, or --paused for a shadow entry); list/show
read it; pause/resume transition status (resume retries a failed pipeline from its failed
stage); rm refuses a running entry without --force; a corrupt store is never overwritten.
"""
import argparse
import contextlib
import io
import json

import pytest  # noqa: F401  (stubbed by the mini runner)

from cron import pipeline
from hermes_cli.subcommands import pipeline as cli


class _Args:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path / "state" / "pipeline.json"


def _spec(pid="fetch", **kw):
    spec = {
        "id": pid,
        "deliver": "telegram:1:2",
        "stages": [
            {"name": "sample", "run": ["python3", "sample.py"], "log": "/tmp/sample.log",
             "done": "DONE sample"},
            {"name": "train", "run": ["python3", "train.py"], "log": "/tmp/train.log",
             "done": "DONE train", "check": "systemctl --user is-active --quiet train"},
        ],
    }
    spec.update(kw)
    return spec


def _write_spec(tmp_path, spec, name="spec.json"):
    path = tmp_path / name
    path.write_text(json.dumps(spec), encoding="utf-8")
    return str(path)


def _run(fn, **kw):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fn(_Args(**kw))
    return rc, out.getvalue(), err.getvalue()


def _saved(path):
    doc = json.loads(path.read_text(encoding="utf-8"))
    return {p["id"]: p for p in doc["pipelines"]}


def test_add_list_show_roundtrip(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    spec_file = _write_spec(tmp_path, _spec())

    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)
    assert rc == 0, err
    assert "declared pipeline 'fetch'" in out and "2 stage(s), status=running" in out
    entry = _saved(store)["fetch"]
    assert entry["status"] == "running" and entry["cursor"] == 0 and entry["attempts"] == 0
    assert entry["max_attempts"] == 2 and entry["history"][0]["event"] == "declared"
    assert entry["stages"][1]["check"].startswith("systemctl")

    rc, out, err = _run(cli.cmd_pipeline_list, json=False)
    assert rc == 0 and "fetch" in out and "running" in out and "0/2" in out
    rc, out, err = _run(cli.cmd_pipeline_list, json=True)
    assert rc == 0 and json.loads(out)[0]["id"] == "fetch"

    rc, out, err = _run(cli.cmd_pipeline_show, id="fetch", json=False)
    assert rc == 0
    assert "status: running" in out and "stage 0  sample  [current]" in out
    assert "stage 1  train  [pending]" in out and "declared" in out
    rc, out, err = _run(cli.cmd_pipeline_show, id="fetch", json=True)
    assert rc == 0 and json.loads(out)["stages"][0]["name"] == "sample"

    rc, out, err = _run(cli.cmd_pipeline_show, id="nope", json=False)
    assert rc == 1 and "no pipeline 'nope'" in err


def test_add_duplicate_refuses_and_replace_resets(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    spec_file = _write_spec(tmp_path, _spec())
    assert _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)[0] == 0

    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)
    assert rc == 1 and "already declared" in err and "use --replace" in err
    assert len(_saved(store)) == 1

    # move the stored entry forward, then replace: a fresh declaration (cursor 0, new history)
    doc = json.loads(store.read_text(encoding="utf-8"))
    doc["pipelines"][0]["cursor"] = 1
    doc["pipelines"][0]["status"] = "failed"
    store.write_text(json.dumps(doc), encoding="utf-8")
    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=True, paused=False)
    assert rc == 0, err
    entry = _saved(store)["fetch"]
    assert entry["cursor"] == 0 and entry["status"] == "running"
    assert entry["history"] == [entry["history"][0]] and entry["history"][0]["event"] == "replaced"


def test_add_list_form_adds_every_pipeline(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    spec_file = _write_spec(tmp_path, {"pipelines": [_spec("a"), _spec("b", stages=_spec()["stages"][:1])]})
    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)
    assert rc == 0 and "declared pipeline 'a'" in out and "declared pipeline 'b'" in out
    assert set(_saved(store)) == {"a", "b"}


def test_add_paused_is_a_shadow_declaration(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    spec_file = _write_spec(tmp_path, _spec())
    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=True)
    assert rc == 0 and "status=paused" in out and "shadow" in out
    assert _saved(store)["fetch"]["status"] == "paused"

    # the sweep never advances a paused pipeline
    assert pipeline.sweep(store=store) == []
    assert _saved(store)["fetch"]["status"] == "paused"

    rc, out, err = _run(cli.cmd_pipeline_resume, id="fetch")
    assert rc == 0 and "status=running" in out
    assert _saved(store)["fetch"]["status"] == "running"


def test_add_validation_refuses_bad_specs_without_writing(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    bad = [
        {"stages": [{"run": ["true"]}]},                                  # no id
        {"id": "bad id", "stages": [{"run": ["true"]}]},                  # id charset
        {"id": "x", "stages": []},                                        # empty stages
        {"id": "x", "stages": [{"name": "a"}]},                           # no run
        {"id": "x", "stages": [{"name": "a", "run": ["true"], "done": "(("}]},  # bad regex
        {"id": "x", "stages": [{"name": "a", "run": ["true"]},
                               {"name": "a", "run": ["true"]}]},          # duplicate names
        {"id": "x", "max_attempts": 0, "stages": [{"run": ["true"]}]},    # max_attempts
        {"id": "x", "stages": [{"run": ["true"], "timeout_s": -5}]},      # timeout
        ["not", "an", "object"],                                          # wrong shape
    ]
    for i, spec in enumerate(bad):
        spec_file = _write_spec(tmp_path, spec, name=f"bad{i}.json")
        rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)
        assert rc == 1, spec
        assert "pipeline:" in err
        assert not store.exists(), spec
    # names default to stage1..N
    spec_file = _write_spec(tmp_path, {"id": "mini", "stages": [{"run": "echo hi"}]})
    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)
    assert rc == 0, err
    assert _saved(store)["mini"]["stages"][0]["name"] == "stage1"


def test_pause_resume_semantics(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    spec_file = _write_spec(tmp_path, _spec())
    assert _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)[0] == 0

    rc, out, err = _run(cli.cmd_pipeline_pause, id="fetch")
    assert rc == 0 and "paused pipeline 'fetch'" in out
    assert _saved(store)["fetch"]["status"] == "paused"
    rc, out, err = _run(cli.cmd_pipeline_pause, id="fetch")
    assert rc == 1 and "not running" in err

    rc, out, err = _run(cli.cmd_pipeline_resume, id="fetch")
    assert rc == 0 and _saved(store)["fetch"]["status"] == "running"
    rc, out, err = _run(cli.cmd_pipeline_resume, id="fetch")
    assert rc == 1 and "already running" in err

    # resume of a failed pipeline clears the dead attempt so the failed stage is retried
    doc = json.loads(store.read_text(encoding="utf-8"))
    p = doc["pipelines"][0]
    p.update({"status": "failed", "attempts": 2, "cursor": 1,
              "runtime": {"stage": "train", "pid": 999999, "attempt": 2}})
    store.write_text(json.dumps(doc), encoding="utf-8")
    rc, out, err = _run(cli.cmd_pipeline_resume, id="fetch")
    assert rc == 0, err
    p = _saved(store)["fetch"]
    assert p["status"] == "running" and p["attempts"] == 0 and p["runtime"] == {}
    assert p["cursor"] == 1

    doc = json.loads(store.read_text(encoding="utf-8"))
    doc["pipelines"][0].update({"status": "done", "cursor": 2})
    store.write_text(json.dumps(doc), encoding="utf-8")
    rc, out, err = _run(cli.cmd_pipeline_resume, id="fetch")
    assert rc == 1 and "done" in err and "--replace" in err


def test_rm_refuses_running_without_force(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    spec_file = _write_spec(tmp_path, _spec())
    assert _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)[0] == 0

    rc, out, err = _run(cli.cmd_pipeline_rm, id="fetch", force=False)
    assert rc == 1 and "is running" in err and "--force" in err
    assert "fetch" in _saved(store)

    rc, out, err = _run(cli.cmd_pipeline_rm, id="fetch", force=True)
    assert rc == 0 and "removed pipeline 'fetch'" in out
    assert _saved(store) == {}

    rc, out, err = _run(cli.cmd_pipeline_rm, id="fetch", force=True)
    assert rc == 1 and "no pipeline 'fetch'" in err

    # a paused declaration can be removed without --force
    assert _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=True)[0] == 0
    rc, out, err = _run(cli.cmd_pipeline_rm, id="fetch", force=False)
    assert rc == 0 and _saved(store) == {}


def test_corrupt_store_is_left_untouched(tmp_path, monkeypatch):
    store = _home(tmp_path, monkeypatch)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text("{not json", encoding="utf-8")
    spec_file = _write_spec(tmp_path, _spec())

    rc, out, err = _run(cli.cmd_pipeline_add, spec=spec_file, replace=False, paused=False)
    assert rc == 1 and "not a valid pipeline store" in err
    assert store.read_text(encoding="utf-8") == "{not json"

    rc, out, err = _run(cli.cmd_pipeline_list, json=False)
    assert rc == 1 and "not a valid pipeline store" in err
    rc, out, err = _run(cli.cmd_pipeline_show, id="fetch", json=False)
    assert rc == 1
    rc, out, err = _run(cli.cmd_pipeline_pause, id="fetch")
    assert rc == 1
    rc, out, err = _run(cli.cmd_pipeline_resume, id="fetch")
    assert rc == 1
    rc, out, err = _run(cli.cmd_pipeline_rm, id="fetch", force=True)
    assert rc == 1
    assert store.read_text(encoding="utf-8") == "{not json"


def test_empty_store_and_missing_file(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    rc, out, err = _run(cli.cmd_pipeline_list, json=False)
    assert rc == 0 and "no pipelines declared" in out
    rc, out, err = _run(cli.cmd_pipeline_list, json=True)
    assert rc == 0 and json.loads(out) == []
    rc, out, err = _run(cli.cmd_pipeline_pause, id="x")
    assert rc == 1 and "no pipeline store" in err


def test_parser_and_registry_wire_the_command():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    cli.build_pipeline_parser(sub)
    ns = parser.parse_args(["pipeline", "add", "spec.json", "--paused", "--replace"])
    assert ns.func is cli.cmd_pipeline_add and ns.paused and ns.replace and ns.spec == "spec.json"
    ns = parser.parse_args(["pipeline", "list", "--json"])
    assert ns.func is cli.cmd_pipeline_list and ns.json is True
    ns = parser.parse_args(["pipeline", "show", "fetch"])
    assert ns.func is cli.cmd_pipeline_show and ns.id == "fetch"
    ns = parser.parse_args(["pipeline", "rm", "fetch", "--force"])
    assert ns.func is cli.cmd_pipeline_rm and ns.force is True
    ns = parser.parse_args(["pipeline", "remove", "fetch"])
    assert ns.func is cli.cmd_pipeline_rm and ns.id == "fetch"
    ns = parser.parse_args(["pipeline"])
    assert ns.func is not None
    with contextlib.redirect_stdout(io.StringIO()):
        assert ns.func(ns) == 2

    from hermes_cli.subcommands._registry import SUBCOMMAND_ENTRIES, SUBCOMMAND_BY_NAME

    assert "pipeline" in SUBCOMMAND_BY_NAME
    assert any(e.names == ("pipeline",) for e in SUBCOMMAND_ENTRIES)

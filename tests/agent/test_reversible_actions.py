"""M3 reversible actions (S3-46, S3-47): the standing-permission note — flag gating, content, paths."""
import agent.reversible_actions as ra


def test_build_note_carries_permission_log_undo_and_restraint():
    note = ra.build_note("/opt/data/state/calendar.json",
                         "/opt/data/state/reversible_actions.jsonl",
                         "/opt/data/home/Documents/Obsidian Vault")
    assert "standing permission" in note
    assert "/opt/data/state/calendar.json" in note
    assert "/opt/data/state/reversible_actions.jsonl" in note
    assert "/opt/data/home/Documents/Obsidian Vault" in note
    assert "vault" in note and "obsidian" in note
    assert "do not ask" in note
    assert "undo" in note and "ONE line" in note
    assert "ambiguous" in note
    assert "task or a question" in note
    assert len(note) <= ra.MAX_NOTE_CHARS


def test_stage_flag_off_stages_nothing():
    class A:
        _reversible_actions = False

    a = A()
    assert ra.stage_reversible_actions_note(a) is False
    assert a._reversible_actions_note == ""


def test_stage_flag_on_stages_note():
    class A:
        _reversible_actions = True

    a = A()
    assert ra.stage_reversible_actions_note(a) is True
    assert "reversible_actions.jsonl" in a._reversible_actions_note
    assert "calendar.json" in a._reversible_actions_note
    assert "Obsidian Vault" in a._reversible_actions_note
    # the turn-note channel pops it (read then clear) so the next turn re-stages fresh
    note = a._reversible_actions_note
    a._reversible_actions_note = ""
    assert note and a._reversible_actions_note == ""


def test_stage_uses_explicit_paths():
    class A:
        _reversible_actions = True

    a = A()
    assert ra.stage_reversible_actions_note(
        a, calendar_path="/x/cal.json", log_path="/x/log.jsonl",
        vault_path="/x/vault") is True
    assert "/x/cal.json" in a._reversible_actions_note
    assert "/x/log.jsonl" in a._reversible_actions_note
    assert "/x/vault" in a._reversible_actions_note


def test_default_paths_under_hermes_home():
    cal, log, vault = ra.default_paths()
    assert cal.endswith("/state/calendar.json")
    assert log.endswith("/state/reversible_actions.jsonl")
    assert vault.endswith("/Documents/Obsidian Vault")


def test_build_note_covers_lab_jobs_and_kind_job():
    # S3-49: the note names the lab-jobs CLI, the job store and kind job
    note = ra.build_note("/x/state/calendar.json", "/x/state/reversible_actions.jsonl",
                         "/x/vault", "/opt/hermes/agent/lab_jobs.py")
    assert "lab job" in note
    assert "/opt/hermes/agent/lab_jobs.py start <name>" in note
    assert "/opt/hermes/agent/lab_jobs.py stop <name>" in note
    assert "/x/state/lab_jobs.json" in note
    assert "calendar|note|job" in note
    assert "start it again" in note
    assert len(note) <= ra.MAX_NOTE_CHARS


def test_default_jobs_cli_is_next_to_the_module():
    cli = ra.default_jobs_cli()
    assert cli.endswith("/agent/lab_jobs.py")
    # the default note carries that CLI path
    note = ra.build_note("/x/state/calendar.json", "/x/state/reversible_actions.jsonl")
    assert cli in note

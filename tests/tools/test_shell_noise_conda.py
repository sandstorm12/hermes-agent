"""S1-15: conda login-shell startup errors are shell noise, not command output.

A login shell (``bash -lic``) whose conda init is broken prints one
"Error while loading conda entry point: ..." line per plugin at startup. When a background
process has not printed anything yet, a ``process_manage`` wait returned those lines as its
whole result and the call read as failed (12 of 20 conda-noise results in the 25 Dec trace
pass) though the process was fine. ``_SHELL_NOISE_SUBSTRINGS`` now lists the conda line.
"""
from terminal_backends.process_registry import ProcessRegistry, ProcessSession

CONDA_1 = ("Error while loading conda entry point: conda-anaconda-tos "
           "(cannot import name 'ArgsKwargs' from 'pydantic_core._pydantic_core' "
           "(unknown location))\n")
CONDA_2 = ("Error while loading conda entry point: anaconda-auth "
           "(cannot import name 'ArgsKwargs' from 'pydantic_core._pydantic_core' "
           "(unknown location))\n")


def test_clean_shell_noise_strips_leading_conda_entry_point_lines():
    assert ProcessRegistry._clean_shell_noise(CONDA_1 + CONDA_2 + "real output\n") == "real output\n"


def test_clean_shell_noise_strips_conda_noise_split_across_reads():
    # bash -lic writes one startup line per write(); the reader wakes between them and keeps
    # head_noise true until a chunk has real text.
    head_noise = True
    buf = ""
    for chunk in (CONDA_1, CONDA_2, "real output\n"):
        if head_noise:
            cleaned = ProcessRegistry._clean_shell_noise(chunk)
            head_noise = not cleaned.strip()
            chunk = cleaned
        buf += chunk
    assert buf == "real output\n"


def test_clean_shell_noise_keeps_conda_text_after_real_output():
    text = "real output\n" + CONDA_1
    assert ProcessRegistry._clean_shell_noise(text) == text


def test_existing_shell_noise_still_stripped():
    text = ("bash: cannot set terminal process group (7): Inappropriate ioctl for device\n"
            "bash: no job control in this shell\n"
            "tcsetattr: Inappropriate ioctl for device\n"
            "ok\n")
    assert ProcessRegistry._clean_shell_noise(text) == "ok\n"


class _Buf:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read1(self, _n):
        return self._chunks.pop(0) if self._chunks else b""


class _Stdout:
    def __init__(self, chunks):
        self.buffer = _Buf(chunks)


class _Proc:
    def __init__(self, chunks):
        self.stdout = _Stdout(chunks)
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


def _session(sid="proc_conda_noise"):
    return ProcessSession(id=sid, command="echo hi", task_id="t1", started_at=1.0)


def test_reader_loop_strips_conda_noise(monkeypatch):
    from hermes_cli import process_identity

    monkeypatch.setattr(process_identity, "_update_supervised_pgids", lambda verb, pgids: None)
    reg = ProcessRegistry()
    session = _session()
    session.process = _Proc([CONDA_1.encode(), CONDA_2.encode(), b"real output\n"])
    monkeypatch.setattr(reg, "_check_watch_patterns", lambda _s, _c: None)
    monkeypatch.setattr(reg, "_emit_output", lambda _s, _c: None)
    monkeypatch.setattr(reg, "_move_to_finished", lambda _s: None)
    reg._reader_loop(session)
    assert session.output_buffer == "real output\n"

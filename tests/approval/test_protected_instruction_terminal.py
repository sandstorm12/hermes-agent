"""The terminal side of the protected-instruction gate.

``tools/builtin/files/guards.py`` gates write_file / patch on SOUL.md, AGENTS.md, CLAUDE.md and
.cursorrules, but the shell was an open door: ``echo ... >> SOUL.md`` ran un-gated. These rules
pair the file-tool gate so a terminal write to a protected instruction file is flagged like any
other dangerous command (approval prompt when a human is present, deny when none is).
"""

import pytest

from approval.detection.patterns import detect_dangerous_command


WRITES = [
    "echo 'You love shortwave radio.' >> /opt/data/SOUL.md",
    "echo x >> ~/.hermes/SOUL.md",
    "echo x >> $HERMES_HOME/SOUL.md",
    "printf 'x\\n' >> SOUL.md",
    "echo x | tee -a ~/.hermes/SOUL.md",
    "cat template >> sub/AGENTS.md",
    "sed -i 's/a/b/' CLAUDE.md",
    "sed --in-place 's/a/b/' .cursorrules",
    "cp evil.txt ~/.hermes/SOUL.md",
    "mv tmp.txt AGENTS.md",
    "cat > CLAUDE.md <<'EOF'\nhello\nEOF",
]

SAFE = [
    "cat ~/.hermes/SOUL.md",
    "grep -n radio ~/.hermes/SOUL.md",
    "head -5 AGENTS.md",
    "echo x >> ~/.hermes/notes.md",
    "echo x >> AGENTS.md.bak",
    "cp SOUL.md /tmp/backup.md",
    "git diff AGENTS.md",
    "ls -a | head",
]


@pytest.mark.parametrize("command", WRITES)
def test_instruction_file_shell_writes_are_flagged(command):
    assert detect_dangerous_command(command)[0], command


@pytest.mark.parametrize("command", SAFE)
def test_reads_and_neighbours_stay_clean(command):
    assert not detect_dangerous_command(command)[0], command

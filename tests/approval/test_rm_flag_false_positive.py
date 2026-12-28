"""`--rm` (a docker flag) is not the `rm` command: the rm rules need a real rm command word.

`docker run --rm --entrypoint sh img -c '…'` was read as `rm -…r` ("recursive delete") because
the word boundary before `rm` also matches the tail of another flag (`--rm`); a `(?<!-)` left
guard keeps the rm rules for real command words only (S2-55).
"""

import pytest

from approval.gate import detect_dangerous_command


@pytest.mark.parametrize("command", [
    "docker run --rm --entrypoint sh hermes-lab:clarisse -c 'which conda; python3 --version'",
    "docker run --rm --entrypoint python3 hermes-lab:clarisse-challenger -m pytest --version",
    "docker run --rm --entrypoint ls hermes-lab:clarisse /opt",
    "docker run --rm --read-only alpine true",
    "docker run --rm --restart=no alpine true",
])
def test_rm_flag_is_not_recursive_delete(command):
    assert detect_dangerous_command(command) == (False, None, None)


@pytest.mark.parametrize("command", [
    "rm -rf build",
    "rm -r build",
    "rm --recursive build",
    "cd x && rm -rf build",
    "sudo rm -rf build",
    "xargs rm -rf < list.txt",
    "echo $(rm -rf build)",
    "rm build/ -rf",
    "make clean; rm -rf dist",
])
def test_real_rm_still_requires_approval(command):
    dangerous, key, _desc = detect_dangerous_command(command)
    assert dangerous is True
    assert key in ("recursive delete", "recursive delete (long flag)",
                   "recursive delete (flags after operands)")

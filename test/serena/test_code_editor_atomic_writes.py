"""File integrity guarantees for edits through Serena's code editor."""

import stat
import sys
from pathlib import Path

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import LineEnding
from serena.repl.api.edit_api import EditApi


def test_save_writes_through_a_symlinked_source_file(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    target = tmp_path / "shared.py"
    target.write_text("old\n", encoding="utf-8")
    link = tmp_path / "module.py"
    try:
        link.symlink_to(target)
    except OSError as e:
        pytest.skip(f"Cannot create symlinks on this platform: {e}")

    EditApi(file_editing_agent).replace_content("module.py", "old", "new", mode="literal")

    assert link.is_symlink()
    assert target.read_text(encoding="utf-8") == "new\n"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not model POSIX permission bits")
def test_save_preserves_the_executable_bit(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    script.chmod(0o755)

    EditApi(file_editing_agent).replace_content("run.sh", "old", "new", mode="literal")

    assert stat.S_IMODE(script.stat().st_mode) == 0o755


def test_save_respects_encoding_and_line_endings(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    project = file_editing_agent.get_active_project_or_raise()
    project.project_config.encoding = "latin-1"
    project.line_ending = LineEnding.CRLF
    source = tmp_path / "pkg" / "module.py"
    source.parent.mkdir()
    source.write_bytes(b"old\n")

    EditApi(file_editing_agent).replace_content("pkg/module.py", "old", "café", mode="literal")

    assert source.read_bytes() == "café\r\n".encode("latin-1")


@pytest.mark.parametrize("line_ending, newline", [(LineEnding.CRLF, b"\r\n"), (LineEnding.LF, b"\n")])
def test_save_applies_line_ending_to_crlf_input(
    file_editing_agent: SerenaAgent, tmp_path: Path, line_ending: LineEnding, newline: bytes
) -> None:
    file_editing_agent.get_active_project_or_raise().line_ending = line_ending
    source = tmp_path / "module.py"
    source.write_bytes(b"def f():\n    return 1\n")

    EditApi(file_editing_agent).replace_content("module.py", "    return 1", "    x = 1\r\n    return x", mode="literal")

    assert source.read_bytes() == b"def f():\n    x = 1\n    return x\n".replace(b"\n", newline)

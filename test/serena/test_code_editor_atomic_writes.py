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


def test_insert_before_symbol_preserves_leading_bom(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from serena.code_editor import CodeEditor
    from serena.symbol import PositionInFile

    class _DummyEditedFile(CodeEditor.EditedFile):
        def __init__(self, relative_path: str, contents: str) -> None:
            super().__init__(relative_path)
            self._contents = contents

        def get_contents(self) -> str:
            return self._contents

        def set_contents(self, contents: str) -> None:
            self._contents = contents

        def delete_text_between_positions(self, start_pos: PositionInFile, end_pos: PositionInFile) -> None:
            raise NotImplementedError

        def insert_text_at_position(self, pos: PositionInFile, text: str) -> None:
            assert pos.line == 0
            self._contents = self._contents[: pos.col] + text + self._contents[pos.col :]

    class _DummyCodeEditor(CodeEditor):
        def __init__(self, initial: str) -> None:
            super().__init__(file_editing_agent.get_active_project_or_raise())
            self.edited = _DummyEditedFile("bom.py", initial)

        def _get_code_file_content(self, relative_path: str) -> str:
            return self.edited.get_contents()

        @contextmanager
        def _open_file_context(self, relative_path: str):
            yield self.edited

        def _find_unique_symbol(self, name_path: str, relative_file_path: str):
            sym = MagicMock()
            sym.get_body_start_position_or_raise.return_value = PositionInFile(line=0, col=0)
            sym.is_neighbouring_definition_separated_by_empty_line.return_value = False
            return sym

        def _on_file_created(self, relative_path: str) -> None:
            pass

        def rename_symbol(self, name_path: str, relative_path: str, new_name: str) -> str:
            raise NotImplementedError

    target = tmp_path / "bom.py"
    initial = "\ufeffdef foo():\n    return 1\n"
    target.write_text(initial, encoding="utf-8")
    editor = _DummyCodeEditor(initial)

    editor.insert_before_symbol("foo", "bom.py", "# header\n")

    result = target.read_text(encoding="utf-8")
    assert result.startswith("\ufeff# header\ndef foo():\n")
    assert "\ufeff" not in result[1:]
    compile(result.lstrip("\ufeff"), "bom.py", "exec")

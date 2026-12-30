"""Workspace RenameFile edits must honour LSP overwrite / ignoreIfExists options."""
# SPDX-License-Identifier: GPL-3.0-or-later

import os
from pathlib import Path

import pytest

from serena.code_editor import LanguageServerCodeEditor
from solidlsp.ls_utils import PathUtils


class _RenameEditor:
    def __init__(self, project_root: Path) -> None:
        self.project_root = str(project_root)

    def _relative_path_from_uri(self, uri: str) -> str:
        return os.path.relpath(PathUtils.uri_to_path(uri), self.project_root)


def _uri(path: Path) -> str:
    return PathUtils.path_to_uri(str(path))


def test_rename_file_moves_when_destination_is_free(tmp_path: Path) -> None:
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n", encoding="utf-8")

    LanguageServerCodeEditor.EditOperationRenameFile(_RenameEditor(tmp_path), _uri(source), _uri(destination)).apply()

    assert not source.exists()
    assert destination.read_text(encoding="utf-8") == "source\n"


def test_rename_file_refuses_to_overwrite_an_existing_destination(tmp_path: Path) -> None:
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n", encoding="utf-8")
    destination.write_text("keep me\n", encoding="utf-8")

    operation = LanguageServerCodeEditor.EditOperationRenameFile(_RenameEditor(tmp_path), _uri(source), _uri(destination))

    with pytest.raises(FileExistsError, match="destination already exists"):
        operation.apply()

    assert source.read_text(encoding="utf-8") == "source\n"
    assert destination.read_text(encoding="utf-8") == "keep me\n"


def test_rename_file_overwrites_when_the_language_server_asks(tmp_path: Path) -> None:
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n", encoding="utf-8")
    destination.write_text("replace me\n", encoding="utf-8")

    LanguageServerCodeEditor.EditOperationRenameFile(_RenameEditor(tmp_path), _uri(source), _uri(destination), {"overwrite": True}).apply()

    assert not source.exists()
    assert destination.read_text(encoding="utf-8") == "source\n"


def test_rename_file_skips_when_ignore_if_exists_and_destination_is_present(tmp_path: Path) -> None:
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n", encoding="utf-8")
    destination.write_text("keep me\n", encoding="utf-8")

    LanguageServerCodeEditor.EditOperationRenameFile(
        _RenameEditor(tmp_path), _uri(source), _uri(destination), {"ignoreIfExists": True}
    ).apply()

    assert source.read_text(encoding="utf-8") == "source\n"
    assert destination.read_text(encoding="utf-8") == "keep me\n"


def test_rename_file_overwrite_wins_over_ignore_if_exists(tmp_path: Path) -> None:
    source = tmp_path / "old.py"
    destination = tmp_path / "new.py"
    source.write_text("source\n", encoding="utf-8")
    destination.write_text("replace me\n", encoding="utf-8")

    LanguageServerCodeEditor.EditOperationRenameFile(
        _RenameEditor(tmp_path),
        _uri(source),
        _uri(destination),
        {"overwrite": True, "ignoreIfExists": True},
    ).apply()

    assert not source.exists()
    assert destination.read_text(encoding="utf-8") == "source\n"

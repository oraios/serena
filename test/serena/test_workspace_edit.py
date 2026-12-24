"""Regression tests for LanguageServerCodeEditor WorkspaceEdit handling."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.code_editor import LanguageServerCodeEditor
from solidlsp import ls_types


def _make_editor(project_root: Path) -> LanguageServerCodeEditor:
    project = MagicMock()
    project.project_root = str(project_root)
    retriever = MagicMock()
    retriever.project = project
    return LanguageServerCodeEditor(retriever)


def test_workspace_edit_prefers_document_changes_over_changes(tmp_path: Path) -> None:
    editor = _make_editor(tmp_path)
    target = tmp_path / "mod.py"
    target.write_text("x = 1\n", encoding="utf-8")
    uri = target.as_uri()
    edit: ls_types.TextEdit = {
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        "newText": "y",
    }
    workspace_edit: ls_types.WorkspaceEdit = {
        "changes": {uri: [edit]},
        "documentChanges": [{"textDocument": {"uri": uri, "version": None}, "edits": [edit]}],
    }

    operations = editor._workspace_edit_to_edit_operations(workspace_edit)

    assert len(operations) == 1
    assert isinstance(operations[0], LanguageServerCodeEditor.EditOperationFileTextEdits)


def test_rename_file_refuses_to_overwrite_existing_target_by_default(tmp_path: Path) -> None:
    editor = _make_editor(tmp_path)
    src = tmp_path / "lib.py"
    dst = tmp_path / "user.py"
    src.write_text("source\n", encoding="utf-8")
    dst.write_text("existing\n", encoding="utf-8")

    op = LanguageServerCodeEditor.EditOperationRenameFile(editor, src.as_uri(), dst.as_uri())

    with pytest.raises(FileExistsError):
        op.apply()

    assert src.read_text(encoding="utf-8") == "source\n"
    assert dst.read_text(encoding="utf-8") == "existing\n"


def test_rename_file_honors_ignore_if_exists_and_overwrite_options(tmp_path: Path) -> None:
    editor = _make_editor(tmp_path)
    src = tmp_path / "lib.py"
    dst = tmp_path / "user.py"
    src.write_text("source\n", encoding="utf-8")
    dst.write_text("existing\n", encoding="utf-8")

    ignore_op = LanguageServerCodeEditor.EditOperationRenameFile(editor, src.as_uri(), dst.as_uri(), {"ignoreIfExists": True})
    ignore_op.apply()
    assert src.read_text(encoding="utf-8") == "source\n"
    assert dst.read_text(encoding="utf-8") == "existing\n"

    overwrite_op = LanguageServerCodeEditor.EditOperationRenameFile(
        editor, src.as_uri(), dst.as_uri(), {"overwrite": True, "ignoreIfExists": True}
    )
    overwrite_op.apply()
    assert not src.exists()
    assert dst.read_text(encoding="utf-8") == "source\n"

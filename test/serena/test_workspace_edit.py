# SPDX-License-Identifier: GPL-3.0-or-later

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from serena.code_editor import LanguageServerCodeEditor
from solidlsp import SolidLanguageServer, ls_types


@dataclass
class _FakeBuffer:
    contents: str


class _FakeLanguageServer:
    """Minimal in-memory SolidLanguageServer stub that delegates to SolidLanguageServer.apply_text_edits_to_file."""

    def __init__(self, project_root: Path) -> None:
        self._project_root = project_root
        self._open_buffers: dict[str, tuple[_FakeBuffer, int]] = {}
        self.apply_calls: list[tuple[str, int]] = []

    @contextmanager
    def open_file(self, relative_path: str) -> Iterator[_FakeBuffer]:
        key = os.path.normcase(relative_path)
        if key in self._open_buffers:
            buf, depth = self._open_buffers[key]
            self._open_buffers[key] = (buf, depth + 1)
        else:
            file_path = self._project_root / relative_path
            buf = _FakeBuffer(contents=file_path.read_text(encoding="utf-8"))
            self._open_buffers[key] = (buf, 1)
        try:
            yield buf
        finally:
            buf, depth = self._open_buffers[key]
            if depth <= 1:
                del self._open_buffers[key]
            else:
                self._open_buffers[key] = (buf, depth - 1)

    @staticmethod
    def _offset(text: str, line: int, character: int) -> int:
        lines = text.splitlines(keepends=True)
        return sum(len(lines[i]) for i in range(line)) + character

    def delete_text_between_positions(self, relative_path: str, start: ls_types.Position, end: ls_types.Position) -> str:
        buf, _ = self._open_buffers[os.path.normcase(relative_path)]
        start_idx = self._offset(buf.contents, start["line"], start["character"])
        end_idx = self._offset(buf.contents, end["line"], end["character"])
        deleted = buf.contents[start_idx:end_idx]
        buf.contents = buf.contents[:start_idx] + buf.contents[end_idx:]
        return deleted

    def insert_text_at_position(self, relative_path: str, line: int, column: int, text: str) -> None:
        buf, _ = self._open_buffers[os.path.normcase(relative_path)]
        idx = self._offset(buf.contents, line, column)
        buf.contents = buf.contents[:idx] + text + buf.contents[idx:]

    def apply_text_edits_to_file(self, relative_path: str, edits: list[ls_types.TextEdit]) -> None:
        self.apply_calls.append((relative_path, len(edits)))
        SolidLanguageServer.apply_text_edits_to_file(cast(SolidLanguageServer, self), relative_path, edits)


def _make_editor(tmp_path: Path) -> tuple[LanguageServerCodeEditor, _FakeLanguageServer]:
    fake_ls = _FakeLanguageServer(tmp_path)
    project = SimpleNamespace(
        project_root=str(tmp_path),
        project_config=SimpleNamespace(encoding="utf-8"),
        line_ending=SimpleNamespace(newline_str="\n"),
        language_backend=SimpleNamespace(is_external_path=lambda _rel_path: False),
    )
    retriever = SimpleNamespace(
        project=project,
        get_language_server=lambda _rel_path: fake_ls,
    )
    return LanguageServerCodeEditor(cast(Any, retriever)), fake_ls


def _text_edit(start_line: int, start_char: int, end_line: int, end_char: int, new_text: str) -> ls_types.TextEdit:
    return {
        "range": {
            "start": {"line": start_line, "character": start_char},
            "end": {"line": end_line, "character": end_char},
        },
        "newText": new_text,
    }


def _doc_edit(uri: str, edits: list[ls_types.TextEdit]) -> dict[str, Any]:
    return {
        "textDocument": {"uri": uri, "version": 1},
        "edits": edits,
    }


def test_merges_multiple_document_changes_for_same_file_same_line(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("result = foo(1) + foo(2)\n", encoding="utf-8")
    uri = target.as_uri()

    # Two separate TextDocumentEdit entries targeting the same file on the same line,
    # both using original offsets before the length-changing rename.
    workspace_edit = cast(
        ls_types.WorkspaceEdit,
        {
            "documentChanges": [
                _doc_edit(uri, [_text_edit(0, 9, 0, 12, "much_longer_name")]),
                _doc_edit(uri, [_text_edit(0, 18, 0, 21, "much_longer_name")]),
            ]
        },
    )

    editor, fake_ls = _make_editor(tmp_path)
    num_ops = editor._apply_workspace_edit(workspace_edit)

    assert num_ops == 1
    assert fake_ls.apply_calls == [("sample.py", 2)]
    assert target.read_text(encoding="utf-8") == "result = much_longer_name(1) + much_longer_name(2)\n"


def test_merges_multiline_and_interleaved_document_changes(tmp_path: Path) -> None:
    file_a = tmp_path / "a.py"
    file_b = tmp_path / "b.py"
    file_a.write_text("alpha = foo\nbeta = foo\n", encoding="utf-8")
    file_b.write_text("gamma = foo\n", encoding="utf-8")

    # First edit on a.py inserts an extra line; second edit on a.py (after an edit on b.py)
    # still references original line 1.
    workspace_edit = cast(
        ls_types.WorkspaceEdit,
        {
            "documentChanges": [
                _doc_edit(file_a.as_uri(), [_text_edit(0, 8, 0, 11, "bar\n# inserted")]),
                _doc_edit(file_b.as_uri(), [_text_edit(0, 8, 0, 11, "bar")]),
                _doc_edit(file_a.as_uri(), [_text_edit(1, 7, 1, 10, "bar")]),
            ]
        },
    )

    editor, fake_ls = _make_editor(tmp_path)
    num_ops = editor._apply_workspace_edit(workspace_edit)

    assert num_ops == 2
    assert fake_ls.apply_calls == [("a.py", 2), ("b.py", 1)]
    assert file_a.read_text(encoding="utf-8") == "alpha = bar\n# inserted\nbeta = bar\n"
    assert file_b.read_text(encoding="utf-8") == "gamma = bar\n"


def test_rename_file_acts_as_ordering_barrier(tmp_path: Path) -> None:
    old_file = tmp_path / "old_name.py"
    new_file = tmp_path / "new_name.py"
    old_file.write_text("value = foo\n", encoding="utf-8")

    workspace_edit = cast(
        ls_types.WorkspaceEdit,
        {
            "documentChanges": [
                _doc_edit(old_file.as_uri(), [_text_edit(0, 8, 0, 11, "bar")]),
                {"kind": "rename", "oldUri": old_file.as_uri(), "newUri": new_file.as_uri()},
                _doc_edit(new_file.as_uri(), [_text_edit(0, 0, 0, 5, "renamed_value")]),
            ]
        },
    )

    editor, fake_ls = _make_editor(tmp_path)
    num_ops = editor._apply_workspace_edit(workspace_edit)

    assert num_ops == 3
    assert not old_file.exists()
    assert new_file.read_text(encoding="utf-8") == "renamed_value = bar\n"
    assert fake_ls.apply_calls == [("old_name.py", 1), ("new_name.py", 1)]


def test_merging_does_not_mutate_input_edit_lists(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("x = foo + foo\n", encoding="utf-8")
    uri = target.as_uri()

    first_edits = [_text_edit(0, 4, 0, 7, "bar")]
    second_edits = [_text_edit(0, 10, 0, 13, "bar")]
    workspace_edit = cast(
        ls_types.WorkspaceEdit,
        {
            "documentChanges": [
                _doc_edit(uri, first_edits),
                _doc_edit(uri, second_edits),
            ]
        },
    )

    editor, _ = _make_editor(tmp_path)
    editor._apply_workspace_edit(workspace_edit)

    assert len(first_edits) == 1
    assert len(second_edits) == 1
    assert target.read_text(encoding="utf-8") == "x = bar + bar\n"

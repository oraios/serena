"""
Tests for the editing facade API (backend-independent parts, without a language server).
"""

from contextlib import nullcontext
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock

import pytest

from serena.agent import SerenaAgent
from serena.analytics import ReplFacadeMethodUsageStats
from serena.code_editor import CodeEditor, JetBrainsCodeEditor, LanguageServerCodeEditor
from serena.jetbrains.jetbrains_plugin_client import JetBrainsPluginClient
from serena.repl.api.edit_api import SUCCESS_RESULT, EditApi, ReplacementPreview
from serena.repl.facade import ApiScope, Facade
from solidlsp.ls import LSPFileBuffer


@pytest.fixture
def api(file_editing_agent: SerenaAgent) -> EditApi:
    return EditApi(file_editing_agent)


@pytest.fixture
def preview_api(api: EditApi, tmp_path: Path) -> EditApi:
    (tmp_path / "a.py").write_text("x = foo(1)\ny = foo(2)\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("z = foo(3)\n", encoding="utf-8")
    return api


def test_facade_exposes_editing_operations(api: EditApi) -> None:
    default_methods = {
        "replace_content",
        "replace_in_files",
        "replace_symbol_body",
        "insert_after_symbol",
        "insert_before_symbol",
    }
    optional_methods = {"delete_lines", "replace_lines", "insert_at_line"}  # the line-level operations are optional (as are the tools)

    facade = Facade.from_api(api, ApiScope(), stats=ReplFacadeMethodUsageStats())
    assert facade.name == "edit"
    assert set(facade.enabled_method_names) == default_methods
    for name in optional_methods:
        assert facade.get_method(name).info.optional
    assert all(facade.get_method(name).info.can_edit for name in default_methods | optional_methods)


def test_replace_in_files_dry_run_returns_inspectable_preview(preview_api: EditApi, tmp_path: Path) -> None:
    preview = preview_api.replace_in_files("foo", "bar", mode="literal", dry_run=True)
    assert isinstance(preview, ReplacementPreview)

    # the occurrences are accessible from code
    assert [o.relative_path for o in preview.occurrences] == ["a.py", "a.py", "b.py"]
    assert preview.affected_files == ["a.py", "b.py"]
    assert all(o.replacement == "bar" for o in preview.occurrences)

    # the rendering lists the occurrence ids and diffs; nothing was modified
    rendered = preview.represent()
    assert "DRY RUN" in rendered
    assert all(o.occurrence_id in rendered for o in preview.occurrences)
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = foo(1)\ny = foo(2)\n"


def test_replace_in_files_guard_failure_includes_preview(preview_api: EditApi) -> None:
    with pytest.raises(ValueError, match="expected_count=1") as exc_info:
        preview_api.replace_in_files("foo", "bar", mode="literal", expected_count=1)
    assert "b.py" in str(exc_info.value)  # the listing of prospective changes is included


@pytest.mark.parametrize("backend", ["lsp", "jetbrains"])
@pytest.mark.parametrize("operation", ["replace_content", "replace_in_files"])
@pytest.mark.parametrize("project_encoding", ["utf-8", "latin-1"])
def test_edit_respects_project_encoding(
    file_editing_agent: SerenaAgent, monkeypatch: pytest.MonkeyPatch, backend: str, operation: str, project_encoding: str
) -> None:
    project = file_editing_agent.get_active_project_or_raise()
    path = Path(project.project_root) / "greeting.py"
    original = '# café au lait, crème brûlée\nGREETING = "café"\n'
    path.write_bytes(original.encode("latin-1"))
    project.project_config.encoding = project_encoding
    assert "GREETING" in project.read_file(path.name)

    if backend == "lsp":
        language_server = MagicMock()
        buffer = LSPFileBuffer(path, path.as_uri(), project_encoding, 0, "python", 1, language_server)
        language_server.open_file.return_value = nullcontext(buffer)
        retriever = MagicMock(project=project)
        retriever.get_language_server.return_value = language_server
        editor: CodeEditor = LanguageServerCodeEditor(retriever)
    else:
        monkeypatch.setattr(JetBrainsPluginClient, "from_project", MagicMock(return_value=nullcontext(MagicMock())))
        editor = JetBrainsCodeEditor(project)

    agent = MagicMock()
    agent.get_active_project_or_raise.return_value = project
    agent.get_language_backend.return_value.create_code_editor.return_value = editor
    api = EditApi(agent)
    replace = getattr(api, operation)

    if project_encoding == "utf-8":
        with pytest.raises(ValueError, match="Cannot edit .* project encoding"):
            replace(relative_path=path.name, needle="GREETING", repl="MESSAGE", mode="literal")
        assert path.read_bytes() == original.encode("latin-1")
    else:
        replace(relative_path=path.name, needle="GREETING", repl="MESSAGE", mode="literal")
        assert path.read_text(encoding="latin-1") == original.replace("GREETING", "MESSAGE")


def test_replace_lines_replaces_the_range(api: EditApi, tmp_path: Path) -> None:
    source = tmp_path / "a.py"
    source.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")

    assert api.replace_lines("a.py", start_line=1, end_line=2, content="TWO\nTHREE") == SUCCESS_RESULT
    assert source.read_text(encoding="utf-8") == "one\nTWO\nTHREE\nfour\n"


def test_replace_lines_preserves_original_on_encoding_error(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    file_editing_agent.get_active_project_or_raise().project_config.encoding = "ascii"
    source = tmp_path / "a.py"
    original = b"one\ntwo\nthree\nfour\n"
    source.write_bytes(original)

    with pytest.raises(UnicodeEncodeError):
        EditApi(file_editing_agent).replace_lines("a.py", start_line=1, end_line=2, content="café")

    assert source.read_bytes() == original


@pytest.mark.parametrize("mode", ["literal", "regex"])
@pytest.mark.parametrize(
    "updated_content",
    [
        "b = foo()\nc = foo()\n",
        "new = foo()\na = foo()\nb = foo()\nc = foo()\n",
        "a = foo()\nc = foo()\nb = foo()\n",
    ],
    ids=["earlier-match-deleted", "earlier-match-inserted", "matches-reordered"],
)
def test_replace_in_files_rejects_preview_selection_after_file_changes(
    api: EditApi, tmp_path: Path, mode: Literal["literal", "regex"], updated_content: str
) -> None:
    source = tmp_path / "a.py"
    source.write_text("a = foo()\nb = foo()\nc = foo()\n", encoding="utf-8")
    preview = api.replace_in_files("foo", "bar", mode=mode, dry_run=True)
    assert isinstance(preview, ReplacementPreview)
    selected_id = preview.occurrences[1].occurrence_id

    source.write_text(updated_content, encoding="utf-8")
    other_source = tmp_path / "b.py"
    other_source.write_text("other = foo()\n", encoding="utf-8")
    other_preview = api.replace_in_files("foo", "bar", mode=mode, relative_path="b.py", dry_run=True)
    assert isinstance(other_preview, ReplacementPreview)

    with pytest.raises(ValueError, match="NO changes were applied"):
        api.replace_in_files("foo", "bar", mode=mode, occurrence_ids=[other_preview.occurrences[0].occurrence_id, selected_id])

    assert source.read_text(encoding="utf-8") == updated_content
    assert other_source.read_text(encoding="utf-8") == "other = foo()\n"


def test_replace_in_files_applies_preview_selection_when_another_file_changes(api: EditApi, tmp_path: Path) -> None:
    source = tmp_path / "a.py"
    source.write_text("a = foo()\nb = foo()\nc = foo()\n", encoding="utf-8")
    preview = api.replace_in_files("foo", "bar", mode="literal", dry_run=True)
    assert isinstance(preview, ReplacementPreview)
    other_source = tmp_path / "b.py"
    other_source.write_text("other = foo()\n", encoding="utf-8")

    api.replace_in_files("foo", "bar", mode="literal", occurrence_ids=[preview.occurrences[1].occurrence_id])

    assert source.read_text(encoding="utf-8") == "a = foo()\nb = bar()\nc = foo()\n"
    assert other_source.read_text(encoding="utf-8") == "other = foo()\n"


def test_replace_in_files_rejects_preview_selection_for_a_different_match_range(api: EditApi, tmp_path: Path) -> None:
    source = tmp_path / "a.py"
    original_content = "a = foo()\nb = foo()\n"
    source.write_text(original_content, encoding="utf-8")
    preview = api.replace_in_files(r"(?<=a = )foo", "bar", mode="regex", dry_run=True)
    assert isinstance(preview, ReplacementPreview)

    with pytest.raises(ValueError, match="NO changes were applied"):
        api.replace_in_files(r"(?<=b = )foo", "bar", mode="regex", occurrence_ids=[preview.occurrences[0].occurrence_id])

    assert source.read_text(encoding="utf-8") == original_content

"""Tests for explicit file diagnostics through the LSP facade."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, create_autospec, patch

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig
from serena.ls_manager import LanguageServerFactory
from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import create_default_serena_config

_DIAGNOSTIC = {
    "message": "Unexpected token",
    "range": {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 5}},
    "code": "test-diagnostic",
}


def _mock_language_server(ls_id: LanguageServerId) -> MagicMock:
    server = create_autospec(SolidLanguageServer, instance=True)
    server.ls_id = ls_id
    matcher = ls_id.get_source_fn_matcher()
    server.is_running.return_value = True
    server.is_ignored_path.side_effect = lambda relative_path, ignore_unsupported_files: (
        ignore_unsupported_files and not matcher.is_relevant_filename(relative_path)
    )

    # distinguish the servers by the source of their diagnostics
    diagnostic = {**_DIAGNOSTIC, "source": ls_id.get_key(), "severity": 1}
    server.request_text_document_diagnostics.return_value = [] if ls_id == LanguageServerId.CSHARP else [diagnostic]
    server.request_symbol_at_location.return_value = None
    return server


@contextmanager
def _diagnostics_api(root: Path, *server_ids: LanguageServerId) -> Iterator[LspApi]:
    project = Project(
        project_root=str(root.resolve()),
        project_config=ProjectConfig(project_name="diagnostics", language_servers=list(server_ids)),
        serena_config=create_default_serena_config(),
    )
    with patch.object(LanguageServerFactory, "create_language_server", side_effect=_mock_language_server):
        project.create_language_server_manager()

    agent = SerenaAgent(serena_config=project.serena_config)
    try:
        with agent.active_project_context(project):
            yield LspApi(agent)
    finally:
        project.shutdown()
        agent.on_shutdown()


@pytest.mark.parametrize(
    "server_ids",
    [
        pytest.param((LanguageServerId.CSHARP,), id="single-server"),
        pytest.param((LanguageServerId.CSHARP, LanguageServerId.ANGULAR), id="multi-server"),
    ],
)
@pytest.mark.parametrize("relative_path", ["notes.md", "config/settings.json"])
def test_get_diagnostics_rejects_unsupported_file(tmp_path: Path, server_ids: tuple[LanguageServerId, ...], relative_path: str) -> None:
    with _diagnostics_api(tmp_path, *server_ids) as api:
        with pytest.raises(ValueError, match="No configured language server supports this file") as error:
            api.get_diagnostics_for_file(relative_path)

    assert relative_path in str(error.value)


@pytest.mark.parametrize(
    ("relative_path", "expected_server"),
    [("src/app.component.html", LanguageServerId.ANGULAR), ("config/settings.json", LanguageServerId.JSON)],
)
def test_get_diagnostics_routes_to_supporting_language_server(
    tmp_path: Path, relative_path: str, expected_server: LanguageServerId
) -> None:
    with _diagnostics_api(tmp_path, LanguageServerId.CSHARP, LanguageServerId.ANGULAR, LanguageServerId.JSON) as api:
        result = api.get_diagnostics_for_file(relative_path, end_line=2, min_severity=1)
        diagnostics = json.loads(result.represent())

    expected = {**_DIAGNOSTIC, "source": expected_server.get_key()}
    assert diagnostics == {relative_path: {"Error": {"<file>": [expected]}}}


def test_get_diagnostics_returns_empty_result_for_supported_clean_file(tmp_path: Path) -> None:
    with _diagnostics_api(tmp_path, LanguageServerId.CSHARP) as api:
        assert json.loads(api.get_diagnostics_for_file("Program.cs").represent()) == {}

"""Tests for explicit file diagnostics through the language-server facade."""

import json
from unittest.mock import MagicMock, create_autospec

import pytest

from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId


def _mock_language_server(ls_id: LanguageServerId) -> MagicMock:
    server = create_autospec(SolidLanguageServer, instance=True)
    server.ls_id = ls_id
    matcher = ls_id.get_source_fn_matcher()
    server.is_running.return_value = True
    server.is_ignored_path.side_effect = lambda relative_path, ignore_unsupported_files: (
        ignore_unsupported_files and not matcher.is_relevant_filename(relative_path)
    )
    server.request_text_document_diagnostics.return_value = []
    server.request_symbol_at_location.return_value = None
    return server


def _diagnostics_api(*server_ids: LanguageServerId) -> tuple[LspApi, dict[LanguageServerId, MagicMock]]:
    servers = {ls_id: _mock_language_server(ls_id) for ls_id in server_ids}
    project = MagicMock(spec=Project)
    project.gather_source_files.return_value = []
    project.get_language_server_manager_or_raise.return_value = LanguageServerManager(dict(servers), MagicMock(), project)
    agent = MagicMock()
    agent.get_active_project_or_raise.return_value = project
    agent.get_language_backend().is_lsp.return_value = True
    agent.serena_config.default_max_tool_answer_chars = 10000
    return LspApi(agent), servers


@pytest.mark.parametrize(
    "server_ids",
    [
        pytest.param((LanguageServerId.CSHARP,), id="single-server"),
        pytest.param((LanguageServerId.CSHARP, LanguageServerId.ANGULAR), id="multi-server"),
    ],
)
@pytest.mark.parametrize("relative_path", ["notes.md", "config/settings.json"])
def test_get_diagnostics_rejects_unsupported_file(server_ids: tuple[LanguageServerId, ...], relative_path: str) -> None:
    api, servers = _diagnostics_api(*server_ids)

    with pytest.raises(ValueError, match="No configured language server supports this file") as error:
        api.get_diagnostics_for_file(relative_path, end_line=2, min_severity=1)

    assert relative_path in str(error.value)
    for server in servers.values():
        server.request_text_document_diagnostics.assert_not_called()


@pytest.mark.parametrize(
    ("relative_path", "expected_server"),
    [("src/app.component.html", LanguageServerId.ANGULAR), ("config/settings.json", LanguageServerId.JSON)],
)
def test_get_diagnostics_routes_to_supporting_language_server(relative_path: str, expected_server: LanguageServerId) -> None:
    api, servers = _diagnostics_api(LanguageServerId.CSHARP, LanguageServerId.ANGULAR, LanguageServerId.JSON)
    location = {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 5}}
    diagnostic = {"message": "Unexpected token", "range": location, "code": "test-diagnostic", "source": expected_server.get_key()}
    servers[expected_server].request_text_document_diagnostics.return_value = [{**diagnostic, "severity": 1}]

    result = api.get_diagnostics_for_file(relative_path, end_line=2, min_severity=1)

    assert json.loads(result.represent()) == {relative_path: {"Error": {"<file>": [diagnostic]}}}
    assert {ls_id for ls_id, server in servers.items() if server.request_text_document_diagnostics.called} == {expected_server}
    servers[expected_server].request_text_document_diagnostics.assert_called_once_with(
        relative_file_path=relative_path, start_line=0, end_line=2, min_severity=1
    )


def test_get_diagnostics_returns_empty_result_for_supported_clean_file() -> None:
    api, servers = _diagnostics_api(LanguageServerId.CSHARP)

    result = api.get_diagnostics_for_file("Program.cs")

    assert json.loads(result.represent()) == {}
    servers[LanguageServerId.CSHARP].request_text_document_diagnostics.assert_called_once()

# SPDX-License-Identifier: GPL-3.0-or-later

import json
from unittest.mock import MagicMock, create_autospec

import pytest

from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_types import Diagnostic, FileDiagnostics
from solidlsp.lsp_protocol_handler.lsp_types import DiagnosticSeverity


@pytest.mark.parametrize("supplemental_messages", [[], ["ESLint failed"]], ids=["diagnostics", "partial-result"])
def test_get_diagnostics_preserves_compiler_findings(supplemental_messages: list[str]) -> None:
    relative_path = "src/app.component.html"
    diagnostic: Diagnostic = {
        "uri": f"file:///{relative_path}",
        "message": "Unexpected token",
        "range": {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 5}},
        "severity": DiagnosticSeverity.Error,
        "code": "test-diagnostic",
        "source": "angular",
    }
    server = create_autospec(SolidLanguageServer, instance=True)
    server.is_running.return_value = True
    server.request_file_diagnostics.return_value = FileDiagnostics([diagnostic], supplemental_messages)
    server.request_symbol_at_location.return_value = None
    project = MagicMock(spec=Project)
    project.gather_source_files.return_value = []
    project.get_language_server_manager_or_raise.return_value = LanguageServerManager(
        {LanguageServerId.ANGULAR: server}, MagicMock(), project
    )
    agent = MagicMock()
    agent.get_active_project_or_raise.return_value = project
    agent.get_language_backend().is_lsp.return_value = True
    agent.serena_config.default_max_tool_answer_chars = 10000
    api = LspApi(agent)
    expected_diagnostic = {key: value for key, value in diagnostic.items() if key not in {"uri", "severity"}}
    grouped = {relative_path: {"Error": {"<file>": [expected_diagnostic]}}}
    expected = {"diagnostics": grouped, "supplemental_messages": supplemental_messages} if supplemental_messages else grouped

    result = api.get_diagnostics_for_file(relative_path, end_line=2, min_severity=1)

    assert json.loads(result.represent()) == expected
    server.request_file_diagnostics.assert_called_once_with(relative_file_path=relative_path, start_line=0, end_line=2, min_severity=1)

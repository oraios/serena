# SPDX-License-Identifier: MIT

"""ESLint diagnostics returned alongside Angular or TypeScript diagnostics."""

import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import MagicMock

import pytest

from solidlsp import ls_types
from solidlsp.language_servers import angular_language_server as angular
from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.lsp_protocol_handler.lsp_types import DiagnosticSeverity
from solidlsp.settings import SolidLSPSettings


def _language_diagnostic(file_path: Path) -> ls_types.Diagnostic:
    return {
        "uri": file_path.resolve().as_uri(),
        "message": "Language diagnostic",
        "severity": DiagnosticSeverity.Error,
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
    }


@pytest.fixture
def angular_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> angular.AngularLanguageServer:
    app_root = tmp_path / "app"
    app_src = app_root / "src"
    app_src.mkdir(parents=True)
    (app_src / "component.ts").write_text("export {};\n", encoding="utf-8")
    (app_src / "component.html").write_text("<p-select></p-select>\n", encoding="utf-8")
    (app_root / "eslint.config.mjs").write_text('export default [{files: ["src/**/*.{ts,html}"]}];\n', encoding="utf-8")
    eslint_cli = tmp_path / "node_modules/eslint/bin/eslint.js"
    eslint_cli.parent.mkdir(parents=True)
    eslint_cli.touch()
    angular_settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "solidlsp"),
        project_data_path=str(tmp_path / "project-data"),
        ls_specific_settings={"angular": {"eslint_config_path": "app/eslint.config.mjs"}},
    )
    monkeypatch.setattr(angular.AngularLanguageServer, "_setup_runtime_dependencies", lambda *_args: ("unused",) * 5)
    server = angular.AngularLanguageServer(LanguageServerConfig(ls_id=LanguageServerId.ANGULAR), str(tmp_path), angular_settings)

    def language_diagnostics(relative_file_path: str, **_kwargs) -> list[ls_types.Diagnostic]:
        return [_language_diagnostic(tmp_path / relative_file_path)]

    monkeypatch.setattr(
        SolidLanguageServer,
        "request_text_document_diagnostics",
        lambda _, relative_file_path, **kwargs: language_diagnostics(relative_file_path, **kwargs),
    )
    companion = MagicMock()
    companion.request_text_document_diagnostics.side_effect = language_diagnostics
    monkeypatch.setattr(server, "_ts_server", companion)
    monkeypatch.setattr(angular.shutil, "which", lambda _name: "node")
    return server


@pytest.mark.parametrize(
    ("filename", "exit_code", "eslint_severity", "diagnostic_severity"),
    [("component.ts", 0, 1, DiagnosticSeverity.Warning), ("component.html", 1, 2, DiagnosticSeverity.Error)],
)
def test_explicit_file_diagnostics_include_lint_and_language_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    angular_server: angular.AngularLanguageServer,
    filename: str,
    exit_code: int,
    eslint_severity: int,
    diagnostic_severity: DiagnosticSeverity,
) -> None:
    relative_path = f"app/src/{filename}"
    file_path = (tmp_path / relative_path).resolve()
    lint_message = {
        "line": 2,
        "column": 4,
        "endLine": 2,
        "endColumn": 11,
        "severity": eslint_severity,
        "ruleId": "no-restricted-syntax",
        "message": "Lint diagnostic",
    }
    invocations: list[tuple[Path, Path, Path]] = []

    def run_eslint(command: list[str], *, cwd: str | Path, **_kwargs) -> CompletedProcess[str]:
        config_file = Path(command[command.index("--config") + 1])
        invocations.append((Path(cwd), config_file, Path(command[-1])))
        output_file = Path(command[command.index("--output-file") + 1])
        output_file.write_text(json.dumps([{"filePath": str(file_path), "messages": [lint_message]}]), encoding="utf-8")
        return CompletedProcess(command, exit_code, stdout="Lint plugin progress\n", stderr="")

    monkeypatch.setattr(angular, "subprocess_run", run_eslint)

    result = angular_server.request_file_diagnostics(relative_path, min_severity=2)

    app_root = (tmp_path / "app").resolve()
    assert invocations == [(app_root, app_root / "eslint.config.mjs", file_path)]
    assert any("Lint plugin progress" in message for message in result.supplemental_messages)
    assert result.diagnostics == [
        _language_diagnostic(file_path),
        {
            "uri": file_path.as_uri(),
            "source": "eslint",
            "code": "no-restricted-syntax",
            "message": "Lint diagnostic",
            "severity": diagnostic_severity,
            "range": {"start": {"line": 1, "character": 3}, "end": {"line": 1, "character": 10}},
        },
    ]


def test_native_diagnostics_only_return_language_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, angular_server: angular.AngularLanguageServer
) -> None:
    relative_path = "app/src/component.html"
    run_eslint = MagicMock(return_value=CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(angular, "subprocess_run", run_eslint)

    diagnostics = angular_server.request_text_document_diagnostics(relative_path)

    assert diagnostics == [_language_diagnostic(tmp_path / relative_path)]
    run_eslint.assert_not_called()


def test_eslint_failure_preserves_explicit_file_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, angular_server: angular.AngularLanguageServer
) -> None:
    relative_path = "app/src/component.html"
    monkeypatch.setattr(
        angular, "subprocess_run", lambda *_args, **_kwargs: CompletedProcess([], 2, stdout="", stderr="Broken ESLint config")
    )

    result = angular_server.request_file_diagnostics(relative_path)

    assert result.diagnostics == [_language_diagnostic(tmp_path / relative_path)]
    assert any("Broken ESLint config" in message for message in result.supplemental_messages)

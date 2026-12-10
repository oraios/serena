import os

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from test.conftest import language_server_tests_enabled
from test.solidlsp.util.diagnostics import assert_file_diagnostics

pytestmark = [pytest.mark.al, pytest.mark.skipif(not language_server_tests_enabled(LanguageServerId.AL), reason="AL tests are disabled")]

CUSTOMER_MGT_FILE = os.path.join("src", "Codeunits", "CustomerMgt.Codeunit.al")
CUSTOMER_TABLE_FILE = os.path.join("src", "Tables", "Customer.Table.al")


def _find_position(language_server: SolidLanguageServer, relative_path: str, line_fragment: str, identifier: str) -> tuple[int, int]:
    """
    :return: the 0-based (line, column) of the identifier in the first line containing line_fragment
    """
    lines = language_server.retrieve_full_file_content(relative_path).splitlines()
    for line_no, line in enumerate(lines):
        if line_fragment in line:
            return line_no, line.index(identifier, line.index(line_fragment))
    raise AssertionError(f"{line_fragment!r} not found in {relative_path}")


class TestALRequests:
    @pytest.mark.parametrize("language_server", [LanguageServerId.AL], indirect=True)
    def test_request_definition_same_file(self, language_server: SolidLanguageServer) -> None:
        call_line, call_col = _find_position(language_server, CUSTOMER_MGT_FILE, "SelectSeries(GetNoSeriesCode()", "GetNoSeriesCode")
        decl_line, _ = _find_position(language_server, CUSTOMER_MGT_FILE, "procedure GetNoSeriesCode", "GetNoSeriesCode")

        definitions = language_server.request_definition(CUSTOMER_MGT_FILE, call_line, call_col)

        assert len(definitions) == 1, definitions
        assert definitions[0]["relativePath"] == CUSTOMER_MGT_FILE
        assert definitions[0]["range"]["start"]["line"] == decl_line

    @pytest.mark.parametrize("language_server", [LanguageServerId.AL], indirect=True)
    def test_request_definition_cross_file(self, language_server: SolidLanguageServer) -> None:
        call_line, call_col = _find_position(language_server, CUSTOMER_MGT_FILE, "Customer.UpdateSearchName()", "UpdateSearchName")
        decl_line, _ = _find_position(language_server, CUSTOMER_TABLE_FILE, "procedure UpdateSearchName", "UpdateSearchName")

        definitions = language_server.request_definition(CUSTOMER_MGT_FILE, call_line, call_col)

        assert len(definitions) == 1, definitions
        assert definitions[0]["relativePath"] == CUSTOMER_TABLE_FILE
        assert definitions[0]["range"]["start"]["line"] == decl_line

    @pytest.mark.parametrize("language_server", [LanguageServerId.AL], indirect=True)
    def test_request_references_excludes_declaration(self, language_server: SolidLanguageServer) -> None:
        """The AL LS ignores includeDeclaration=false; the declaration must still not be reported as a reference."""
        decl_line, decl_col = _find_position(language_server, CUSTOMER_MGT_FILE, "procedure GetNoSeriesCode", "GetNoSeriesCode")

        references = language_server.request_references(CUSTOMER_MGT_FILE, decl_line, decl_col)

        reference_lines = sorted(ref["range"]["start"]["line"] for ref in references if ref["relativePath"] == CUSTOMER_MGT_FILE)
        assert decl_line not in reference_lines, references
        assert len(reference_lines) == 2, references  # used in AssistEdit and InitNo

    @pytest.mark.parametrize("language_server", [LanguageServerId.AL], indirect=True)
    def test_file_diagnostics(self, language_server: SolidLanguageServer) -> None:
        """The AL LS only pushes diagnostics; they must be returned without waiting for a pull request to time out."""
        assert_file_diagnostics(
            language_server,
            os.path.join("src", "Codeunits", "DiagnosticsSample.Codeunit.al"),
            ("UndeclaredDiagnosticsIdentifier",),
        )

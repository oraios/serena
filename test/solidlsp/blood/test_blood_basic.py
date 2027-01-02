"""Basic integration tests for the Blood language server (``blood lsp --stdio``)."""

from pathlib import Path

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_utils import SymbolUtils
from test.conftest import language_server_tests_enabled

pytestmark = [
    pytest.mark.blood,
    pytest.mark.skipif(
        not language_server_tests_enabled(LanguageServerId.BLOOD),
        reason="Blood tests are disabled (blood compiler not available)",
    ),
]


class TestBloodLanguageServer:
    """Verifies that ``blood lsp --stdio`` drives the symbol and definition APIs Serena depends on.

    The test repo (``test/resources/repos/blood/test_repo``) is a small Blood package with two
    files: ``src/schema.blood`` defines ``Person`` and ``default_person``; ``src/main.blood``
    defines ``main``, which calls ``testrepo.schema.default_person``.
    """

    @pytest.mark.parametrize("language_server", [LanguageServerId.BLOOD], indirect=True)
    @pytest.mark.parametrize("repo_path", [LanguageServerId.BLOOD], indirect=True)
    def test_ls_is_running(self, language_server: SolidLanguageServer, repo_path: Path) -> None:
        """The server starts and reports the expected repository root."""
        assert language_server.is_running()
        assert Path(language_server.language_server.repository_root_path).resolve() == repo_path.resolve()

    @pytest.mark.parametrize("language_server", [LanguageServerId.BLOOD], indirect=True)
    def test_document_symbols_schema(self, language_server: SolidLanguageServer) -> None:
        """``src/schema.blood`` exposes its struct and function as top-level symbols."""
        _all_symbols, root_symbols = language_server.request_document_symbols("src/schema.blood").get_all_symbols_and_roots()

        root_names = [s.get("name") for s in root_symbols]
        for expected in ("Person", "default_person"):
            assert expected in root_names, f"{expected} missing from schema.blood roots: {root_names}"

    @pytest.mark.parametrize("language_server", [LanguageServerId.BLOOD], indirect=True)
    def test_full_symbol_tree_contains_names_from_both_files(self, language_server: SolidLanguageServer) -> None:
        """The repository-wide symbol tree contains symbols from both Blood files."""
        symbols = language_server.request_full_symbol_tree()

        for expected in ("Person", "default_person", "main"):
            assert SymbolUtils.symbol_tree_contains_name(symbols, expected), f"{expected} missing from full symbol tree"

    @pytest.mark.parametrize("language_server", [LanguageServerId.BLOOD], indirect=True)
    @pytest.mark.parametrize("repo_path", [LanguageServerId.BLOOD], indirect=True)
    def test_find_definition_across_files(self, language_server: SolidLanguageServer, repo_path: Path) -> None:
        """``testrepo.schema.default_person`` used in main.blood resolves to its definition in schema.blood."""
        # src/main.blood line 4 (0-indexed): "    let p = testrepo.schema.default_person()"
        definitions = language_server.request_definition(str(repo_path / "src" / "main.blood"), 4, 30)

        assert definitions, f"Expected a definition for default_person, got {definitions=}"
        target = definitions[0]
        assert target["uri"].endswith("schema.blood")
        # src/schema.blood line 9 (0-indexed): "pub fn default_person() -> Person {"
        assert target["range"]["start"]["line"] == 9

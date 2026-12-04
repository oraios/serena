import os
from unittest.mock import Mock

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId

pytestmark = pytest.mark.svelte


class TestSvelteReferences:
    @pytest.mark.parametrize("language_server", [LanguageServerId.SVELTE], indirect=True)
    def test_references_across_svelte_and_typescript(self, language_server: SolidLanguageServer) -> None:
        refs = language_server.request_references(os.path.join("src", "lib", "components", "Words.svelte"), 1, 17)
        ref_paths = {ref["relativePath"].replace("\\", "/") for ref in refs}  # type: ignore

        assert "src/routes/(sverdle)/words.server.ts" in ref_paths, sorted(ref_paths)
        assert "src/lib/game.ts" in ref_paths, sorted(ref_paths)
        assert "src/routes/(sverdle)/+page.svelte" in ref_paths, sorted(ref_paths)

    @pytest.mark.parametrize("language_server", [LanguageServerId.SVELTE], indirect=True)
    def test_references_from_typescript_file(self, language_server: SolidLanguageServer, monkeypatch: pytest.MonkeyPatch) -> None:
        open_file = Mock(wraps=language_server.open_file)
        monkeypatch.setattr(language_server, "open_file", open_file)
        refs = language_server.request_references(os.path.join("src", "lib", "game.ts"), 3, 13)
        open_file.assert_not_called()
        ref_paths = {ref["relativePath"].replace("\\", "/") for ref in refs}  # type: ignore

        assert "src/routes/(sverdle)/+page.server.ts" in ref_paths, sorted(ref_paths)

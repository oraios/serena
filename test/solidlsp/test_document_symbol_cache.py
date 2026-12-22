# SPDX-License-Identifier: MIT

import shutil
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from solidlsp.ls_config import LanguageServerId
from test.conftest import get_repo_path, start_ls_context
from test.solidlsp.conftest import document_symbol_names


@pytest.mark.parametrize(
    "ls_id, filename, changed_settings",
    [
        pytest.param(LanguageServerId.CPP, "a.cpp", {"compile_commands_dir": ".serena-alt"}, marks=pytest.mark.cpp),
        pytest.param(LanguageServerId.GO, "main.go", {"gopls_settings": {"buildFlags": ["-tags=foo"]}}, marks=pytest.mark.go),
    ],
)
def test_document_symbol_cache_respects_build_context(
    tmp_path: Path, ls_id: LanguageServerId, filename: str, changed_settings: dict[str, Any]
) -> None:
    """Persisted symbols can be reused across restarts only in the same build context."""
    repo = shutil.copytree(get_repo_path(ls_id), tmp_path / "test_repo", ignore=shutil.ignore_patterns(".serena"))

    # populate the cache in the default build context
    with start_ls_context(ls_id, repo_path=str(repo)) as ls:
        assert "main" in document_symbol_names(ls, filename)
        ls.save_cache()

    # reuse the persisted symbols without another language server request
    with start_ls_context(ls_id, repo_path=str(repo)) as ls:
        with patch.object(ls.server.send, "document_symbol", wraps=ls.server.send.document_symbol) as request:
            assert "main" in document_symbol_names(ls, filename)
            request.assert_not_called()

    # fetch fresh symbols for the unchanged file under different build settings
    with start_ls_context(ls_id, repo_path=str(repo), ls_specific_settings={ls_id: changed_settings}) as ls:
        with patch.object(ls.server.send, "document_symbol", wraps=ls.server.send.document_symbol) as request:
            assert "main" in document_symbol_names(ls, filename)
            request.assert_called()


@pytest.mark.msl
def test_full_symbol_tree_prunes_only_deleted_files(tmp_path: Path) -> None:
    """A full traversal evicts deleted files but preserves cached symbols outside the scanned folders."""
    removed = tmp_path / "src" / "removed.mrc"
    removed.parent.mkdir()
    contents = "alias removed { echo -a removed }\n"
    removed.write_text(contents, encoding="utf-8")
    (tmp_path / "retained.mrc").write_text("alias retained { echo -a retained }\n", encoding="utf-8")

    with start_ls_context(LanguageServerId.MSL, repo_path=str(tmp_path), workspace_folders=["src"]) as ls:
        # persist both files before the deletion
        assert document_symbol_names(ls, "src/removed.mrc") == ["removed"]
        assert document_symbol_names(ls, "retained.mrc") == ["retained"]
        ls.save_cache()

        # save the result of a traversal with no new symbols
        removed.unlink()
        ls.request_full_symbol_tree()
        ls.save_cache()

    # restore identical contents so that only eviction can account for a cache miss
    removed.write_text(contents, encoding="utf-8")
    with start_ls_context(LanguageServerId.MSL, repo_path=str(tmp_path), workspace_folders=["src"]) as ls:
        with patch.object(ls.server.send, "document_symbol", wraps=ls.server.send.document_symbol) as request:
            assert document_symbol_names(ls, "retained.mrc") == ["retained"]
            request.assert_not_called()
            assert document_symbol_names(ls, "src/removed.mrc") == ["removed"]
            request.assert_called()


@pytest.mark.msl
@pytest.mark.skipif(sys.platform != "win32", reason="Windows accepts both path separators")
def test_windows_path_separators_share_document_symbols(tmp_path: Path) -> None:
    """Changing path separators reuses symbols without reopening the document in the language server."""
    source = tmp_path / "src" / "greet.mrc"
    source.parent.mkdir()
    source.write_text("alias greet { echo -a Hi }\n", encoding="utf-8")

    with start_ls_context(LanguageServerId.MSL, repo_path=str(tmp_path)) as ls:
        with (
            patch.object(ls.server.notify, "did_open_text_document", wraps=ls.server.notify.did_open_text_document) as did_open,
            patch.object(ls.server.send, "document_symbol", wraps=ls.server.send.document_symbol) as request,
            patch.object(ls.server.notify, "did_close_text_document", wraps=ls.server.notify.did_close_text_document) as did_close,
        ):
            assert document_symbol_names(ls, "src/greet.mrc") == ["greet"]
            assert document_symbol_names(ls, r"src\greet.mrc") == ["greet"]
            did_open.assert_called_once()
            request.assert_called_once()
            did_close.assert_called_once()

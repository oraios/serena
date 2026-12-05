# SPDX-License-Identifier: MIT

from pathlib import Path

import pytest
from sensai.util.pickle import load_pickle

from solidlsp.ls import DocumentSymbols
from solidlsp.ls_config import LanguageServerId
from test.conftest import start_ls_context

pytestmark = [pytest.mark.msl]


@pytest.mark.parametrize("delete_before_restart", [False, True])
@pytest.mark.parametrize("delete_all", [False, True])
def test_deleted_files_are_removed_from_persisted_symbol_caches(tmp_path: Path, delete_before_restart: bool, delete_all: bool) -> None:
    """Saving after file removal drops obsolete symbols, including across a restart."""
    repo = tmp_path / "repo"
    removed = repo / "worktree" / "removed.mrc"
    removed.parent.mkdir(parents=True)
    removed.write_text("alias removed { echo -a removed }\n", encoding="utf-8")
    retained = repo / "retained.mrc"
    retained.write_text("alias retained { echo -a retained }\n", encoding="utf-8")
    settings_dir = tmp_path / "solidlsp"

    # populate both caches through the language server
    with start_ls_context(LanguageServerId.MSL, repo_path=str(repo), solidlsp_dir=settings_dir) as ls:
        ls.request_document_symbols(str(removed.relative_to(repo)))
        ls.request_document_symbols(retained.name)
        ls.save_cache()
        cache_files = [ls.cache_dir / ls.RAW_DOCUMENT_SYMBOL_CACHE_FILENAME, ls.cache_dir / ls.DOCUMENT_SYMBOL_CACHE_FILENAME]
    original_caches = [load_pickle(str(path))["obj"] for path in cache_files]
    for cache in original_caches:
        assert set(cache) == {str(removed.relative_to(repo)), retained.name}

    def delete_files() -> None:
        removed.unlink()
        removed.parent.rmdir()
        if delete_all:
            retained.unlink()

    if delete_before_restart:
        delete_files()

    # save without requesting new symbols, including when the cache becomes empty
    with start_ls_context(LanguageServerId.MSL, repo_path=str(repo), solidlsp_dir=settings_dir) as ls:
        if not delete_before_restart:
            delete_files()
        ls.save_cache()

    for path, original_cache in zip(cache_files, original_caches, strict=True):
        saved_cache = load_pickle(str(path))["obj"]
        assert set(saved_cache) == (set() if delete_all else {retained.name})
        if not delete_all:
            content_hash, symbols = saved_cache[retained.name]
            assert content_hash == original_cache[retained.name][0]
            if isinstance(symbols, DocumentSymbols):
                symbols = list(symbols.iter_symbols())
            assert [symbol["name"] for symbol in symbols] == ["retained"]

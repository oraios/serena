import os
import threading
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.settings import SolidLSPSettings


def test_vscode_extension_discovery_selects_newest_valid_version(monkeypatch, tmp_path) -> None:
    home = tmp_path / "home"
    extensions_dir = home / ".vscode" / "extensions"
    extension_names = [
        "mathworks.language-matlab-1.3.9",
        "mathworks.language-matlab-1.3.16",
        "mathworks.language-matlab-1.3.10",
        "mathworks.language-matlab-1.10.0-alpha",
    ]
    for name in extension_names:
        (extensions_dir / name).mkdir(parents=True)
    (extensions_dir / "mathworks.language-matlab-2.0.0").write_text("not an extension directory")

    monkeypatch.delenv("MATLAB_EXTENSION_PATH", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(
        "solidlsp.language_servers.matlab_language_server.os.listdir",
        lambda path: [
            "mathworks.language-matlab-2.0.0",
            "mathworks.language-matlab-1.3.9",
            "mathworks.language-matlab-1.10.0-alpha",
            "mathworks.language-matlab-1.3.16",
            "mathworks.language-matlab-1.3.10",
        ],
    )
    provider = MatlabLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings({}), str(tmp_path / "ls-resources"))

    assert os.path.normpath(provider._find_matlab_extension()) == os.path.normpath(str(extensions_dir / "mathworks.language-matlab-1.3.16"))


def test_workspace_folders_request_returns_indexed_and_additional_roots(tmp_path) -> None:
    root = tmp_path / "repo"
    src = root / "matlab" / "src"
    config = root / "matlab" / "config"
    config.mkdir(parents=True)
    src.mkdir(parents=True)

    server = Mock()
    server.send.initialize.return_value = {"capabilities": {"textDocumentSync": 2}}
    request_handlers = {}
    server.on_request.side_effect = lambda method, handler: request_handlers.__setitem__(method, handler)

    language_server = object.__new__(MatlabLanguageServer)
    language_server.repository_root_path = str(root)
    language_server._abs_workspace_folders_all = [str(root), str(src), str(config)]
    language_server._matlab_path = "matlab"
    language_server.server = server
    language_server.server_ready = threading.Event()
    language_server.server_ready.set()
    language_server.initialize_searcher_command_available = threading.Event()
    language_server._create_initialize_params = Mock(return_value={})

    language_server._start_server()

    assert request_handlers["workspace/workspaceFolders"]({}) == [
        {"uri": root.as_uri(), "name": root.name},
        {"uri": src.as_uri(), "name": src.name},
        {"uri": config.as_uri(), "name": config.name},
    ]


def test_matlab_uses_published_diagnostics_without_pull_request() -> None:
    language_server = object.__new__(MatlabLanguageServer)

    assert not language_server._supports_pull_diagnostics()


@pytest.mark.skipif(os.name != "nt", reason="Windows path separator behavior")
def test_windows_symbol_caches_share_forward_and_backslash_paths() -> None:
    language_server = object.__new__(MatlabLanguageServer)
    language_server._raw_document_symbols_cache = {}
    language_server._raw_document_symbols_cache_is_modified = False
    language_server._document_symbols_cache = {}
    language_server._document_symbols_cache_is_modified = False
    file_data = Mock(content_hash="content-hash")

    @contextmanager
    def open_file_context(relative_file_path, file_buffer=None, open_in_ls=False):
        yield file_data

    language_server._open_file_context = open_file_context
    raw_symbols = [{"name": "f"}]
    document_symbols = Mock(root_symbols=[{"name": "f"}])
    language_server._request_raw_document_symbols = Mock(return_value=raw_symbols)
    language_server._build_document_symbols_from_raw_symbols = Mock(return_value=document_symbols)

    assert language_server._get_raw_document_symbols("matlab/src/f.m", None) == raw_symbols
    assert language_server._get_raw_document_symbols(r"matlab\src\f.m", None) == raw_symbols
    assert language_server.request_document_symbols("matlab/src/f.m") is document_symbols
    assert language_server.request_document_symbols(r"matlab\src\f.m") is document_symbols

    language_server._request_raw_document_symbols.assert_called_once_with("matlab/src/f.m", file_data=file_data)
    language_server._build_document_symbols_from_raw_symbols.assert_called_once_with("matlab/src/f.m", file_buffer=file_data)
    assert set(language_server._raw_document_symbols_cache) == {"matlab/src/f.m"}
    assert set(language_server._document_symbols_cache) == {"matlab/src/f.m"}

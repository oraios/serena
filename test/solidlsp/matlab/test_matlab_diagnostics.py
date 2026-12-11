from contextlib import nullcontext
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.lsp_protocol_handler import lsp_types as ls_types

pytestmark = pytest.mark.matlab


def _make_server() -> MatlabLanguageServer:
    # no MATLAB install is needed: only the diagnostics request path is exercised
    return object.__new__(MatlabLanguageServer)


def test_diagnostics_skip_pull_request_and_use_published(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _make_server()
    server_interface = MagicMock()
    server.server = cast(Any, server_interface)
    uri = "file:///workspace/src/example.m"
    published = [
        ls_types.Diagnostic(
            uri=uri,
            severity=2,
            message="Variable 'x' might be unused.",
            range={"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 5}},
            code="NASGU",
        )
    ]

    monkeypatch.setattr(server, "_validate_text_document_diagnostics_request", lambda *_args: uri)
    monkeypatch.setattr(server, "open_file", lambda _relative_file_path: nullcontext())
    monkeypatch.setattr(server, "_get_published_diagnostics_generation", lambda _uri: 0)
    monkeypatch.setattr(server, "_wait_for_relevant_published_diagnostics", lambda **_kwargs: published)

    assert server.request_text_document_diagnostics("src/example.m") == published
    server_interface.send.text_document_diagnostic.assert_not_called()

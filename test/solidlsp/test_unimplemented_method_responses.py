# SPDX-License-Identifier: MIT

"""A language server answering a method with an error asks for no result, not for a failure.

The implementation of the general language server layer must therefore treat the responses
"method not implemented" and "internal error" as empty results for the symbol and reference
requests, whereas every other error stays an error.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import SymbolKind
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError
from test.conftest import start_default_ls_context

UNIMPLEMENTED_RESPONSES = [
    LSPError(code=ErrorCodes.MethodNotFound, message="Unimplemented method"),
    LSPError(code=ErrorCodes.InternalError, message="Internal error"),
]


@pytest.fixture()
def language_server() -> Iterator[SolidLanguageServer]:
    with start_default_ls_context(LanguageServerId.PYTHON) as ls:
        yield ls


def _fail_request(language_server: SolidLanguageServer, error: LSPError) -> None:
    """Makes every request to the language server fail with the given error."""

    def raise_error(*args: Any, **kwargs: Any) -> Any:
        raise SolidLSPException("request failed", cause=error) from error

    language_server.server.send.document_symbol = raise_error  # ty: ignore[invalid-assignment]
    language_server.server.send.references = raise_error  # ty: ignore[invalid-assignment]


@pytest.mark.parametrize("error", UNIMPLEMENTED_RESPONSES)
def test_unimplemented_document_symbol_reports_no_symbols(language_server: SolidLanguageServer, error: LSPError) -> None:
    _fail_request(language_server, error)

    assert not language_server.request_document_symbols("test_repo/models.py").root_symbols


@pytest.mark.parametrize("error", UNIMPLEMENTED_RESPONSES)
def test_unimplemented_references_reports_no_references(language_server: SolidLanguageServer, error: LSPError) -> None:
    _fail_request(language_server, error)

    assert language_server.request_references("test_repo/models.py", line=0, column=0) == []


def _file_symbols(symbol_tree: list[dict]) -> list[dict]:
    """Collects the file symbols of a symbol tree, which carry the symbols a language server reported."""
    collected: list[dict] = []
    for symbol in symbol_tree:
        if symbol["kind"] == SymbolKind.File:
            collected.append(symbol)
        collected.extend(_file_symbols(symbol["children"]))
    return collected


def test_unimplemented_method_leaves_the_full_symbol_tree_without_symbols(language_server: SolidLanguageServer) -> None:
    _fail_request(language_server, UNIMPLEMENTED_RESPONSES[-1])

    file_symbols = _file_symbols(language_server.request_full_symbol_tree(within_relative_path="test_repo"))

    assert file_symbols, "the tree must still cover the files of the project"
    assert not any(file_symbol["children"] for file_symbol in file_symbols)


def test_other_errors_are_still_reported(language_server: SolidLanguageServer) -> None:
    _fail_request(language_server, LSPError(code=-32602, message="Invalid params"))

    with pytest.raises(SolidLSPException):
        language_server.request_document_symbols("test_repo/models.py")
    with pytest.raises(SolidLSPException):
        language_server.request_references("test_repo/models.py", line=0, column=0)

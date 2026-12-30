"""Lookups must degrade cleanly when a language server lacks implementation or hover support."""
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest.mock import MagicMock

import pytest

from serena.symbol import LanguageServerSymbolLocation, LanguageServerSymbolRetriever
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.ls_types import SymbolKind
from solidlsp.lsp_protocol_handler.lsp_types import ErrorCodes
from solidlsp.lsp_protocol_handler.server import LSPError


def _retriever() -> LanguageServerSymbolRetriever:
    project = MagicMock()
    project.get_language_server_manager_or_raise.return_value = MagicMock()
    return LanguageServerSymbolRetriever(project)


def _symbol(kind: SymbolKind) -> MagicMock:
    symbol = MagicMock()
    symbol.symbol_kind = kind
    symbol.location = LanguageServerSymbolLocation(relative_path="mod.py", line=1, column=0)
    return symbol


def test_hover_method_not_found_is_treated_as_missing_info() -> None:
    retriever = _retriever()
    lang_server = MagicMock()
    lang_server.request_hover.side_effect = SolidLSPException(
        "hover failed", cause=LSPError(ErrorCodes.MethodNotFound, "Unhandled method textDocument/hover")
    )
    retriever.get_language_server = MagicMock(return_value=lang_server)  # type: ignore[method-assign]

    assert retriever._request_info("mod.py", 1, 0) is None


def test_hover_other_lsp_errors_still_propagate() -> None:
    retriever = _retriever()
    lang_server = MagicMock()
    lang_server.request_hover.side_effect = SolidLSPException("hover failed", cause=LSPError(ErrorCodes.InternalError, "server exploded"))
    retriever.get_language_server = MagicMock(return_value=lang_server)  # type: ignore[method-assign]

    with pytest.raises(SolidLSPException, match="hover failed"):
        retriever._request_info("mod.py", 1, 0)


def test_find_implementations_of_a_method_reports_unsupported_capability() -> None:
    retriever = _retriever()
    lang_server = MagicMock()
    lang_server.supports_implementation_request.return_value = False
    retriever.get_language_server = MagicMock(return_value=lang_server)  # type: ignore[method-assign]
    retriever.find_unique = MagicMock(return_value=_symbol(SymbolKind.Method))  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="does not support finding implementations"):
        retriever.find_implementing_symbols("Greeter/greet", "mod.py")

    lang_server.request_implementing_symbols.assert_not_called()


def test_find_implementations_of_a_class_falls_back_when_implementation_is_unsupported() -> None:
    retriever = _retriever()
    lang_server = MagicMock()
    lang_server.supports_implementation_request.return_value = False
    retriever.get_language_server = MagicMock(return_value=lang_server)  # type: ignore[method-assign]
    retriever.find_unique = MagicMock(return_value=_symbol(SymbolKind.Class))  # type: ignore[method-assign]
    retriever.find_subtype_symbols_by_location = MagicMock(return_value=["subtype"])  # type: ignore[method-assign]

    assert retriever.find_implementing_symbols("Greeter", "mod.py") == ["subtype"]
    lang_server.request_implementing_symbols.assert_not_called()

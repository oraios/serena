"""
Provides Python specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Python.
"""
# SPDX-License-Identifier: MIT

import ast
import bisect
import io
import logging
import threading
import tokenize
from collections.abc import Hashable
from typing import cast

from overrides import override

from solidlsp import ls_types
from solidlsp.ls import DocumentSymbols, LSPFileBuffer, SolidLanguageServer, SymbolBodyFactory
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class JediServer(SolidLanguageServer):
    """
    Provides Python specific instantiation of the LanguageServer class. Contains various configurations and settings specific to Python.
    """

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        """
        Creates a JediServer instance. This class is not meant to be instantiated directly. Use LanguageServer.create() instead.
        """
        super().__init__(
            config,
            repository_root_path,
            ProcessLaunchInfo(cmd="jedi-language-server", cwd=repository_root_path),
            "python",
            solidlsp_settings,
        )

    @override
    def _document_symbols_cache_fingerprint(self) -> Hashable | None:
        build_document_symbols_version = 1
        return build_document_symbols_version

    @override
    def _build_document_symbols_from_raw_symbols(self, relative_file_path: str, file_buffer: LSPFileBuffer) -> DocumentSymbols:
        """
        Override to make the range of a decorated function or class start at its first decorator.

        jedi-language-server starts these ranges at the `def`/`class` line, so the decorators were neither part
        of the symbol body nor respected by edits relative to the symbol (e.g. `insert_before_symbol` inserted
        content between the decorators and the definition). Pyright includes the decorators in the range.

        IMPORTANT: Update `_document_symbols_cache_fingerprint` when changing this method.
        """
        document_symbols = super()._build_document_symbols_from_raw_symbols(relative_file_path, file_buffer)
        decorator_starts = self._find_decorator_starts(file_buffer.contents)
        if not decorator_starts:
            return document_symbols

        body_factory = SymbolBodyFactory(file_buffer)
        for symbol in document_symbols.iter_symbols():
            name_start = symbol["selectionRange"]["start"]
            decorator_start = decorator_starts.get((name_start["line"], name_start["character"]))
            if decorator_start is None:
                continue
            line, character = decorator_start
            # the nested range and location dictionaries are shared with the cached raw symbols, so replace them
            # instead of modifying them
            location = symbol["location"]
            extended_range = ls_types.Range(start=ls_types.Position(line=line, character=character), end=location["range"]["end"])
            symbol["location"] = cast(ls_types.Location, {**location, "range": extended_range})
            if "range" in symbol:
                symbol["range"] = extended_range
            # the body holds the coordinates it was created with
            symbol.pop("body", None)
            symbol["body"] = body_factory.create_symbol_body(symbol)
        return document_symbols

    @staticmethod
    def _find_decorator_starts(source: str) -> dict[tuple[int, int], tuple[int, int]]:
        """
        :param source: the source code of a Python file
        :return: a mapping from the position of the name of each decorated function or class to the position of
            the `@` of its first decorator, both as 0-based (line, character) tuples; empty if the source is invalid
        """
        try:
            tree = ast.parse(source)
            tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        except (SyntaxError, ValueError, tokenize.TokenError):
            return {}
        token_starts = [token.start for token in tokens]

        result: dict[tuple[int, int], tuple[int, int]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) or not node.decorator_list:
                continue
            # The AST provides only the position of the decorator expression, which can be on a later line than the `@`.
            # Between the two, there can be only opening parentheses, comments and line breaks.
            decorator = node.decorator_list[0]
            at_index = bisect.bisect_left(token_starts, (decorator.lineno, decorator.col_offset)) - 1
            while tokens[at_index].string != "@":
                at_index -= 1
            # the name is the token following `def` or `class`
            name_index = bisect.bisect_left(token_starts, (node.lineno, node.col_offset))
            while tokens[name_index].string not in ("def", "class"):
                name_index += 1
            name_line, name_character = token_starts[name_index + 1]
            at_line, at_character = token_starts[at_index]
            result[name_line - 1, name_character] = (at_line - 1, at_character)
        return result

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or dirname in ["venv", "__pycache__"]

    def _create_base_initialize_params(self) -> dict:
        """
        Returns the initialize params for the Jedi Language Server.
        """
        initialize_params = {
            "locale": "en",
            # Note: this is not necessarily the minimal set of capabilities...
            "capabilities": {
                "workspace": {
                    "applyEdit": True,
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["create", "rename", "delete"],
                        "failureHandling": "textOnlyTransactional",
                        "normalizesLineEndings": True,
                        "changeAnnotationSupport": {"groupsOnLabel": True},
                    },
                    "configuration": True,
                    "didChangeWatchedFiles": {"dynamicRegistration": True, "relativePatternSupport": True},
                    "symbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                        "tagSupport": {"valueSet": [1]},
                        "resolveSupport": {"properties": ["location.range"]},
                    },
                    "workspaceFolders": True,
                    "fileOperations": {
                        "dynamicRegistration": True,
                        "didCreate": True,
                        "didRename": True,
                        "didDelete": True,
                        "willCreate": True,
                        "willRename": True,
                        "willDelete": True,
                    },
                    "inlineValue": {"refreshSupport": True},
                    "inlayHint": {"refreshSupport": True},
                    "diagnostics": {"refreshSupport": True},
                },
                "textDocument": {
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "versionSupport": False,
                        "tagSupport": {"valueSet": [1, 2]},
                        "codeDescriptionSupport": True,
                        "dataSupport": True,
                    },
                    "synchronization": {"dynamicRegistration": True, "willSave": True, "willSaveWaitUntil": True, "didSave": True},
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "signatureHelp": {
                        "dynamicRegistration": True,
                        "signatureInformation": {
                            "documentationFormat": ["markdown", "plaintext"],
                            "parameterInformation": {"labelOffsetSupport": True},
                            "activeParameterSupport": True,
                        },
                        "contextSupport": True,
                    },
                    "definition": {"dynamicRegistration": True, "linkSupport": True},
                    "references": {"dynamicRegistration": True},
                    "documentHighlight": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                        "hierarchicalDocumentSymbolSupport": True,
                        "tagSupport": {"valueSet": [1]},
                        "labelSupport": True,
                    },
                    "documentLink": {"dynamicRegistration": True, "tooltipSupport": True},
                    "typeDefinition": {"dynamicRegistration": True, "linkSupport": True},
                    "implementation": {"dynamicRegistration": True, "linkSupport": True},
                    "declaration": {"dynamicRegistration": True, "linkSupport": True},
                    "selectionRange": {"dynamicRegistration": True},
                    "callHierarchy": {"dynamicRegistration": True},
                    "linkedEditingRange": {"dynamicRegistration": True},
                    "typeHierarchy": {"dynamicRegistration": True},
                    "inlineValue": {"dynamicRegistration": True},
                    "inlayHint": {
                        "dynamicRegistration": True,
                        "resolveSupport": {"properties": ["tooltip", "textEdits", "label.tooltip", "label.location", "label.command"]},
                    },
                    "diagnostic": {"dynamicRegistration": True, "relatedDocumentSupport": False},
                },
                "notebookDocument": {"synchronization": {"dynamicRegistration": True, "executionSummarySupport": True}},
                "experimental": {
                    "serverStatusNotification": True,
                    "openServerLogs": True,
                },
            },
            # See https://github.com/pappasam/jedi-language-server?tab=readme-ov-file
            # We use the default options except for maxSymbols, where 0 means no limit
            "initializationOptions": {
                "workspace": {
                    "symbols": {"ignoreFolders": [".nox", ".tox", ".venv", "__pycache__", "venv"], "maxSymbols": 0},
                },
            },
            "trace": "verbose",
        }
        return initialize_params

    def _start_server(self) -> None:
        """
        Starts the JEDI Language Server
        """
        completions_available = threading.Event()

        def execute_client_command_handler(params: dict) -> list:
            return []

        def do_nothing(params: dict) -> None:
            return

        def check_experimental_status(params: dict) -> None:
            if params["quiescent"] == True:
                completions_available.set()

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")

        self.server.on_request("client/registerCapability", do_nothing)
        self.server.on_notification("language/status", do_nothing)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_request("workspace/executeClientCommand", execute_client_command_handler)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_notification("language/actionableNotification", do_nothing)
        self.server.on_notification("experimental/serverStatus", check_experimental_status)

        log.info("Starting jedi-language-server server process")
        self.server.start()
        initialize_params = self._create_initialize_params()

        log.info("Sending initialize request from LSP client to LSP server and awaiting response")
        init_response = self.server.send.initialize(initialize_params)
        assert init_response["capabilities"]["textDocumentSync"]["change"] == 2  # type: ignore
        assert "completionProvider" in init_response["capabilities"]
        assert init_response["capabilities"]["completionProvider"] == {
            "triggerCharacters": [".", "'", '"'],
            "resolveProvider": True,
        }

        self.server.notify.initialized({})

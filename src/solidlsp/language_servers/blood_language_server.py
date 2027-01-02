"""
Provides Blood specific instantiation of the LanguageServer class.

The Blood language server is bundled with the Blood compiler and is started via
``blood lsp --stdio``. No separate language-server package is required beyond the
Blood toolchain itself (https://blood-lang.org).
"""
# SPDX-License-Identifier: MIT

import logging
import shutil

from overrides import override

from solidlsp.ls import (
    LanguageServerDependencyProvider,
    LanguageServerDependencyProviderSinglePath,
    SolidLanguageServer,
)
from solidlsp.ls_config import LanguageServerConfig
from solidlsp.settings import SolidLSPSettings

log = logging.getLogger(__name__)


class BloodLanguageServer(SolidLanguageServer):
    """
    Provides Blood specific instantiation of the LanguageServer class.

    Uses the language server bundled with the Blood compiler (``blood lsp --stdio``).
    Requires the ``blood`` binary to be installed and available on PATH; see
    https://blood-lang.org (https://github.com/anomalyco/blood) for installation
    instructions.

    The server advertises document and workspace symbols, definitions, hover and
    folding ranges. References and rename are not implemented by the server yet.
    """

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, None, "blood", solidlsp_settings)

    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    class DependencyProvider(LanguageServerDependencyProviderSinglePath):
        def _get_or_install_core_dependency(self) -> str:
            """
            Discover the Blood compiler executable on PATH.

            :return: path to the ``blood`` binary
            :raises FileNotFoundError: if ``blood`` is neither on PATH nor provided via ``ls_path``
            """
            blood_binary = shutil.which("blood")
            if blood_binary is None:
                raise FileNotFoundError(
                    "Blood is not installed or not in PATH.\n"
                    "Install the Blood toolchain from https://blood-lang.org (https://github.com/anomalyco/blood)\n"
                    "and ensure the 'blood' binary is available on your PATH.\n"
                    "The language server is bundled with the compiler and is started via `blood lsp --stdio`."
                )
            return blood_binary

        def _create_launch_command(self, core_path: str) -> list[str]:
            # `blood lsp --stdio` speaks LSP over stdio.
            return [core_path, "lsp", "--stdio"]

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        # Blood writes build output under target/.
        return super().is_ignored_dirname(dirname) or dirname == "target"

    @override
    def _supports_pull_diagnostics(self) -> bool:
        # `blood lsp` advertises no diagnosticProvider capability; it reports diagnostics by
        # pushing textDocument/publishDiagnostics, so opts out of LSP 3.17 pull diagnostics.
        return False

    def _create_base_initialize_params(self) -> dict:
        """Return the language-specific initialize params for the Blood language server."""
        return {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "definition": {"dynamicRegistration": True, "linkSupport": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {
                        "dynamicRegistration": True,
                        "contentFormat": ["markdown", "plaintext"],
                    },
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "configuration": True,
                },
            },
        }

    def _start_server(self) -> None:
        """Start the Blood language server process."""

        def register_capability_handler(params: dict) -> None:
            return

        def workspace_configuration_handler(params: dict) -> list[dict]:
            # answer in case the server asks for configuration; its defaults are fine
            items = params.get("items", []) if isinstance(params, dict) else []
            return [{} for _ in items]

        def window_log_message(msg: dict) -> None:
            log.info("LSP: window/logMessage: %s", msg)

        def do_nothing(params: dict) -> None:
            return

        self.server.on_request("client/registerCapability", register_capability_handler)
        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)

        log.info("Starting Blood language server (blood lsp --stdio) process")
        self.server.start()

        initialize_params = self._create_initialize_params()

        log.info("Sending initialize request to Blood LSP and awaiting response")
        init_response = self.server.send.initialize(initialize_params)

        capabilities = init_response.get("capabilities", {}) if isinstance(init_response, dict) else {}
        log.info("Blood LSP capabilities: %s", list(capabilities.keys()))

        assert "textDocumentSync" in capabilities
        assert "definitionProvider" in capabilities
        assert "documentSymbolProvider" in capabilities

        self.server.notify.initialized({})

        log.info("Blood language server ready")

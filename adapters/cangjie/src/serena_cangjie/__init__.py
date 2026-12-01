# SPDX-License-Identifier: MIT
import shutil
import threading

from solidlsp import SolidLanguageServer
from solidlsp.dependency_provider import LanguageServerDependencyProviderBaseCommand
from solidlsp.ls_config import ExternalLanguageServerId, FilenameMatcher, LanguageServerConfig, LanguageServerRegistry
from solidlsp.settings import SolidLSPSettings


class CangjieLanguageServer(SolidLanguageServer):
    """Provide Cangjie navigation through cjls over stdio."""

    class DependencyProvider(LanguageServerDependencyProviderBaseCommand):
        def _create_default_base_command(self) -> list[str]:
            executable = shutil.which("cjls")
            if executable is None:
                raise FileNotFoundError("Install ide4cj/cjls on PATH or configure ls_specific_settings.cangjie.ls_path.")
            return [executable]

        def _create_launch_command_from_base_command(self, base_command: list[str]) -> list[str]:
            return base_command

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        super().__init__(config, repository_root_path, None, "cangjie", solidlsp_settings)

    def _create_dependency_provider(self) -> DependencyProvider:
        return self.DependencyProvider(self._custom_settings, self._ls_resources_dir)

    def _create_base_initialize_params(self) -> dict:
        return {
            "capabilities": {
                "window": {"workDoneProgress": True},
                "textDocument": {"documentSymbol": {"hierarchicalDocumentSymbolSupport": True}},
            },
        }

    def _start_server(self) -> None:
        loaded = threading.Event()

        def progress(params: dict) -> None:
            if str(params["token"]).startswith("cjls/load/") and params["value"]["kind"] == "end":
                loaded.set()

        self.server.on_request("window/workDoneProgress/create", lambda _: None)
        self.server.on_notification("$/progress", progress)
        # SolidLSP records published diagnostics in its notification observer.
        self.server.on_notification("textDocument/publishDiagnostics", lambda _: None)
        self.server.on_notification("cjls/binarySourceRoots", lambda _: None)
        params = self._create_initialize_params()
        if not self.config.is_project_trusted:
            # Workspace macros can execute project code during indexing.
            options = params.get("initializationOptions")
            params["initializationOptions"] = {**(options if isinstance(options, dict) else {}), "macroExpansion": False}
        self.server.start()
        self.server.send.initialize(params)
        self.server.notify.initialized({})
        # cjls answers from a partial index until its background workspace load ends.
        if not loaded.wait(180):
            raise TimeoutError("cjls did not finish loading the workspace within 180 seconds.")


def register() -> None:
    """Register cjls for Cangjie sources, including project language detection."""
    LanguageServerRegistry.get_instance().register(
        ExternalLanguageServerId("cangjie", FilenameMatcher(".cj"), CangjieLanguageServer, priority=2)
    )

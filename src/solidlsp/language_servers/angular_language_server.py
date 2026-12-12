"""
Angular Language Server integration for Serena.

Architecture (tri-server, modeled on the Vue LS dual-server pattern but with
an additional HTML companion because ngserver does not implement
``textDocument/documentSymbol`` for any file type):

    ngserver (parent process, this class)
        - handles .html templates: definition, references, hover, completion,
          rename on template expressions (@if/@for/{{ }}/[prop]/(event))
        - handles .ts references (ngserver aggregates template + TS usages in
          one pass; typescript-language-server alone misses template usages
          and often returns partial cross-file .ts references on Angular
          projects where files aren't pre-opened). It answers from the project
          owning the queried file only, so the companion's answer is merged in
          to cover callers in other projects (additional workspace folders,
          monorepos with several tsconfigs)
        - exposes Angular-specific custom requests
          (IsInAngularProject, GetComponentsWithTemplateFile, ...)
        - DOES NOT implement ``textDocument/documentSymbol`` at all — returns
          -32601 for every .html and we do not route documentSymbol to it.

    AngularTypeScriptServer (companion process, subclass of TypeScriptLanguageServer)
        - handles .ts/.tsx/.cts/.mts documentSymbol, definition, hover, rename
        - the @angular/language-service plugin is loaded into the companion
          typescript-language-server via initializationOptions.plugins, which
          makes tsserver Angular-aware for completions/hover on inline
          templates. (Note: template *references* on .ts symbols are
          empirically incomplete here; see ngserver routing above.)

    VsCodeHtmlLanguageServer (companion process)
        - handles .html ``textDocument/documentSymbol`` only: returns the
          structural element tree (``<section>``, ``<app-*>``, ``<mat-*>``…)
          which ngserver refuses to provide. Angular template directives like
          ``@if``/``@for`` are passed through as text content, which is fine —
          this companion is only for structural outline.

Routing:
    request_document_symbols(.ts)   -> companion TS server
    request_document_symbols(.html) -> companion HTML server
    request_definition(.ts)         -> companion TS server
    request_definition(.html)       -> ngserver
    request_references(.ts)         -> ngserver + companion TS server (union)
    request_references(.html)       -> ngserver
    request_hover(.ts)              -> companion TS server
    request_hover(.html)            -> ngserver
    request_rename_symbol_edit      -> companion TS server (.ts), ngserver (.html)
    published diagnostics (.ts)     -> companion TS server
    published diagnostics (.html)   -> ngserver
      ("published diagnostics" = request_published_text_document_diagnostics plus the
       cached/generation accessors, which must route identically or the generation
       counter would be read off a different server than the diagnostics.)

Hard project requirements (failure modes if violated):
    * tsconfig.json at the repository root (or above any opened .ts file).
    * @angular/core resolvable from that tsconfig, i.e. ``npm install`` has been
      run in the project. Without it, ngserver's `isInAngularProject` returns
      false for every file and template features silently return empty.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import dataclasses
import json
import logging
import os
import pathlib
import shutil
import threading
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

from overrides import override

from solidlsp import ls_types
from solidlsp.language_servers.common import RuntimeDependency, RuntimeDependencyCollection, build_npm_install_command
from solidlsp.language_servers.typescript_language_server import (
    TypeScriptLanguageServer,
    prefer_non_node_modules_definition,
)
from solidlsp.language_servers.vscode_html_language_server import VsCodeHtmlLanguageServer
from solidlsp.ls import LanguageServerDependencyProvider, LSPFileBuffer, SolidLanguageServer
from solidlsp.ls_config import FilenameMatcher, LanguageServerConfig, LanguageServerId
from solidlsp.ls_exceptions import SolidLSPException
from solidlsp.lsp_protocol_handler.lsp_types import DiagnosticSeverity, DocumentSymbol, SymbolInformation
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo
from solidlsp.settings import SolidLSPSettings
from solidlsp.util.subprocess_util import subprocess_run

log = logging.getLogger(__name__)

# Angular installs four interdependent npm packages into a single ``node_modules`` (npm
# hoists them so ngserver's plugin resolution works); the install-dir name encodes all
# four versions so a bump of any single one routes to a fresh subdir.
DEFAULT_ANGULAR_LANGUAGE_SERVER_VERSION = "21.2.10"
DEFAULT_ANGULAR_LANGUAGE_SERVICE_VERSION = "21.2.10"
DEFAULT_TYPESCRIPT_VERSION = "5.9.3"
DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION = "5.1.3"
NGSERVER_BIN = "ngserver"
TSLS_BIN = "typescript-language-server"


class AngularTypeScriptServer(TypeScriptLanguageServer):
    """
    Companion TypeScript Language Server configured with @angular/language-service
    loaded as a tsserver plugin. The plugin makes tsserver understand Angular
    decorators, inline templates, templateUrl/styleUrls navigation, and
    cross-file references that span Angular templates.
    """

    def get_source_fn_matcher(self) -> FilenameMatcher:
        # Use the Angular matcher so .html template files aren't filtered out of
        # reference / search results when the companion is asked about them.
        return LanguageServerId.ANGULAR.get_source_fn_matcher()

    class DependencyProvider(TypeScriptLanguageServer.DependencyProvider):
        """Dependency provider that returns a pre-resolved executable path.

        The Angular LS install (run by ``AngularLanguageServer._setup_runtime_dependencies``)
        already locates the ``typescript-language-server`` binary alongside ngserver,
        so the companion does not need to perform another install lookup — it just
        returns the path it was constructed with.
        """

        def __init__(
            self,
            custom_settings: SolidLSPSettings.CustomLSSettings,
            ls_resources_dir: str,
            explicit_executable_path: str,
        ) -> None:
            super().__init__(custom_settings, ls_resources_dir)
            self._explicit_executable_path = explicit_executable_path

        @override
        def _get_or_install_core_dependency(self) -> str:
            return self._explicit_executable_path

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        ext = os.path.splitext(relative_file_path)[1].lower()
        # JSX must use *react language IDs; plain typescript/javascript parse JSX as TS
        # and silently truncate symbol ranges at multi-line JSX expressions (#1436).
        if ext == ".tsx":
            return "typescriptreact"
        if ext == ".jsx":
            return "javascriptreact"
        if ext in (".ts", ".mts", ".cts"):
            return "typescript"
        if ext in (".js", ".mjs", ".cjs"):
            return "javascript"
        if ext in (".html", ".htm"):
            return "html"
        return "typescript"

    def __init__(
        self,
        config: LanguageServerConfig,
        repository_root_path: str,
        solidlsp_settings: SolidLSPSettings,
        angular_plugin_path: str,
        tsdk_path: str,
        ts_ls_executable_path: str,
    ):
        self._angular_plugin_path = angular_plugin_path
        self._custom_tsdk_path = tsdk_path
        # Stored as instance state so the override survives across concurrent
        # constructions of multiple AngularLanguageServer instances. The class
        # attribute pattern this replaces was racy: two parallel constructors
        # could see each other's value in the brief window between assignment
        # and reset.
        self._explicit_ts_ls_executable = ts_ls_executable_path
        super().__init__(config, repository_root_path, solidlsp_settings)

    @override
    def _create_dependency_provider(self) -> LanguageServerDependencyProvider:
        return self.DependencyProvider(
            self._custom_settings,
            self._ls_resources_dir,
            self._explicit_ts_ls_executable,
        )

    @override
    def _get_pinned_tsdk_path(self) -> str:
        return self._custom_tsdk_path

    @override
    def _create_base_initialize_params(self) -> dict:
        params = super()._create_base_initialize_params()
        # Load @angular/language-service as a tsserver plugin via typescript-language-server's
        # initializationOptions.plugins API (the same API Vue uses for @vue/typescript-plugin).
        params["initializationOptions"] = {
            "plugins": [
                {
                    "name": "@angular/language-service",
                    "location": self._angular_plugin_path,
                    "languages": ["html"],
                }
            ],
            "tsserver": {
                "path": self._custom_tsdk_path,
            },
        }
        if "workspace" in params["capabilities"]:
            params["capabilities"]["workspace"]["executeCommand"] = {"dynamicRegistration": True}
        return params

    @override
    def _start_server(self) -> None:
        def workspace_configuration_handler(params: dict) -> list:
            items = params.get("items", [])
            return [{} for _ in items]

        self.server.on_request("workspace/configuration", workspace_configuration_handler)
        super()._start_server()


class AngularLanguageServer(SolidLanguageServer):
    """
    Angular Language Server — dual-process orchestration of ngserver + a companion
    typescript-language-server with the @angular/language-service plugin loaded.

    ``ls_specific_settings["angular"]`` keys:
        * ``angular_language_server_version``: version of ``@angular/language-server``
          (default: ``21.2.10``).
        * ``angular_language_service_version``: version of ``@angular/language-service``
          (default: matches the language-server version).
        * ``typescript_version``: TypeScript version installed for the companion
          (default: ``5.9.3``).
        * ``typescript_language_server_version``: typescript-language-server version
          (default: ``5.1.3``).
        * ``npm_registry``: optional alternative npm registry URL.
        * ``eslint_config_path``: project-relative ESLint configuration for diagnostics in trusted projects.
    """

    NG_SERVER_READY_TIMEOUT = 30.0
    # Upper bound on the warm-up seed search once a usable (non-component) seed is already in hand.
    MAX_SEED_SEARCH_DIRS = 2000
    TS_SERVER_READY_TIMEOUT = 10.0
    HTML_SERVER_READY_TIMEOUT = 10.0

    def __init__(self, config: LanguageServerConfig, repository_root_path: str, solidlsp_settings: SolidLSPSettings):
        ng_executable, self._tsdk_path, self._ts_ls_executable, self._angular_plugin_path, self._install_dir = (
            self._setup_runtime_dependencies(config, solidlsp_settings)
        )
        ng_cmd = [
            ng_executable,
            "--stdio",
            "--tsProbeLocations",
            os.path.join(self._install_dir, "node_modules"),
            "--ngProbeLocations",
            os.path.join(self._install_dir, "node_modules"),
        ]
        super().__init__(
            config,
            repository_root_path,
            ProcessLaunchInfo(cmd=ng_cmd, cwd=repository_root_path),
            "angular",
            solidlsp_settings,
        )
        self.server_ready = threading.Event()
        self._ts_server: AngularTypeScriptServer | None = None
        self._ts_server_started = False
        self._html_server: VsCodeHtmlLanguageServer | None = None
        self._html_server_started = False

        self._eslint_config_path: pathlib.Path | None = None
        if config.is_project_trusted:
            eslint_config = self._custom_settings.get("eslint_config_path")
            if eslint_config is not None:
                project_root = pathlib.Path(repository_root_path).resolve()
                config_path = (project_root / eslint_config).resolve()
                if not config_path.is_relative_to(project_root):
                    raise ValueError("Angular eslint_config_path must be inside the project root.")
                self._eslint_config_path = config_path

    @classmethod
    @override
    def supports_implementation_request(cls) -> bool:
        # Angular templates and components are TypeScript code under the hood — ngserver
        # delegates to tsserver, which supports textDocument/implementation for class
        # members and interfaces (e.g. resolving an Angular lifecycle hook on a component
        # back to its OnInit/OnDestroy interface declaration).
        return True

    @override
    def is_ignored_dirname(self, dirname: str) -> bool:
        return super().is_ignored_dirname(dirname) or dirname in [
            "node_modules",
            "dist",
            "build",
            "coverage",
            ".angular",
            ".nx",
        ]

    @override
    def _get_language_id_for_file(self, relative_file_path: str) -> str:
        ext = os.path.splitext(relative_file_path)[1].lower()
        # JSX must use *react language IDs; plain typescript/javascript parse JSX as TS
        # and silently truncate symbol ranges at multi-line JSX expressions (#1436).
        if ext == ".tsx":
            return "typescriptreact"
        if ext == ".jsx":
            return "javascriptreact"
        if ext in (".ts", ".mts", ".cts"):
            return "typescript"
        if ext in (".js", ".mjs", ".cjs"):
            return "javascript"
        if ext in (".html", ".htm"):
            return "html"
        return "typescript"

    @staticmethod
    def _is_typescript_file(file_path: str) -> bool:
        return os.path.splitext(file_path)[1].lower() in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

    @staticmethod
    def _is_html_template_file(file_path: str) -> bool:
        return os.path.splitext(file_path)[1].lower() in (".html", ".htm")

    @classmethod
    def _setup_runtime_dependencies(
        cls, config: LanguageServerConfig, solidlsp_settings: SolidLSPSettings
    ) -> tuple[str, str, str, str, str]:
        """
        Install the Angular LS stack into the managed ls_resources_dir.

        :return: tuple of (ngserver_path, tsdk_path, ts_ls_executable_path, angular_plugin_path, install_dir)
        """
        assert shutil.which("node") is not None, "node is not installed or isn't in PATH. Please install NodeJS and try again."
        assert shutil.which("npm") is not None, "npm is not installed or isn't in PATH. Please install npm and try again."

        ng_settings = solidlsp_settings.get_ls_specific_settings(LanguageServerId.ANGULAR)
        ts_settings = solidlsp_settings.get_ls_specific_settings(LanguageServerId.TYPESCRIPT)
        ls_version = ng_settings.get("angular_language_server_version", DEFAULT_ANGULAR_LANGUAGE_SERVER_VERSION)
        svc_version = ng_settings.get("angular_language_service_version", DEFAULT_ANGULAR_LANGUAGE_SERVICE_VERSION)
        ts_version = ng_settings.get("typescript_version", ts_settings.get("typescript_version", DEFAULT_TYPESCRIPT_VERSION))
        tsls_version = ng_settings.get(
            "typescript_language_server_version",
            ts_settings.get("typescript_language_server_version", DEFAULT_TYPESCRIPT_LANGUAGE_SERVER_VERSION),
        )
        npm_registry = ng_settings.get("npm_registry", ts_settings.get("npm_registry"))

        # Fully-versioned subdir so a bump of any single package cannot silently reuse
        # stale companions in a shared node_modules.
        ls_dirname = f"angular-lsp-{ls_version}-{svc_version}-{ts_version}-{tsls_version}"
        install_dir = os.path.join(cls.ls_resources_dir(solidlsp_settings), ls_dirname)
        ng_executable = os.path.join(install_dir, "node_modules", ".bin", NGSERVER_BIN)
        ts_ls_executable = os.path.join(install_dir, "node_modules", ".bin", TSLS_BIN)
        if os.name == "nt":
            ng_executable += ".cmd"
            ts_ls_executable += ".cmd"

        tsdk_path = os.path.join(install_dir, "node_modules", "typescript", "lib")
        angular_plugin_path = os.path.join(install_dir, "node_modules", "@angular", "language-service")

        if not (os.path.exists(ng_executable) and os.path.exists(ts_ls_executable)):
            log.info(
                "Installing Angular LS stack: ngserver=%s, language-service=%s, typescript=%s, typescript-language-server=%s",
                ls_version,
                svc_version,
                ts_version,
                tsls_version,
            )
            deps = RuntimeDependencyCollection(
                [
                    RuntimeDependency(
                        id="typescript",
                        description="typescript (tsserver runtime, used by ngserver and the companion TS LS)",
                        command=build_npm_install_command("typescript", ts_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="@angular/language-service",
                        description="Angular language service tsserver plugin",
                        command=build_npm_install_command("@angular/language-service", svc_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="@angular/language-server",
                        description="Angular language server (ngserver binary)",
                        command=build_npm_install_command("@angular/language-server", ls_version, npm_registry),
                        platform_id="any",
                    ),
                    RuntimeDependency(
                        id="typescript-language-server",
                        description="typescript-language-server (companion LS for .ts operations)",
                        command=build_npm_install_command("typescript-language-server", tsls_version, npm_registry),
                        platform_id="any",
                    ),
                ]
            )
            deps.install(install_dir)

        for path, label in (
            (ng_executable, NGSERVER_BIN),
            (ts_ls_executable, TSLS_BIN),
            (angular_plugin_path, "@angular/language-service"),
            (os.path.join(tsdk_path, "tsserverlibrary.js"), "typescript/lib/tsserverlibrary.js"),
        ):
            if not os.path.exists(path):
                raise FileNotFoundError(f"Expected {label} at {path} after install, but it was not found.")

        return ng_executable, tsdk_path, ts_ls_executable, angular_plugin_path, install_dir

    def _companion_config(self, ls_id: LanguageServerId) -> LanguageServerConfig:
        """This server's config, retargeted at a companion.

        The companions serve the same files in the same workspace folders (.ts goes to the TS
        companion, .html documentSymbol to the HTML one), so they must see the same folder list,
        ignore patterns and file encoding; only tracing stays off to keep their logs out of ours.
        """
        return dataclasses.replace(self.config, ls_id=ls_id, trace_lsp_communication=False)

    def _start_typescript_server(self) -> None:
        """Spawn the companion typescript-language-server. Unlike the HTML companion, failure is fatal.

        The asymmetry is deliberate. A missing HTML companion costs one method on one extension
        (.html documentSymbol, which returns None). A missing TS companion silently changes the
        answer for every .ts operation, and .ts is most of an Angular project: `request_implementation`
        hard-returns [] (ngserver answers -32601), and .ts diagnostics fall back to the ngserver
        routing that this class exists to correct. Serena surfaces those as "nothing found", not as
        "degraded" — a confidently empty answer is worse than a startup that refuses loudly.

        The request-time routing below guards every companion call with ``self._ts_server is not
        None``, but those branches are unreachable while the server runs: the field is only cleared
        here and in ``_stop_typescript_server``, and a restart builds a fresh instance
        (``ls_manager.restart_language_server``). Making this non-fatal would put ten never-exercised
        fallbacks on the live path. Revisit if capability loss ever becomes visible to the caller.
        """
        try:
            ts_config = self._companion_config(LanguageServerId.TYPESCRIPT)
            log.info("Creating companion AngularTypeScriptServer")
            self._ts_server = AngularTypeScriptServer(
                config=ts_config,
                repository_root_path=self.repository_root_path,
                solidlsp_settings=self._solidlsp_settings,
                angular_plugin_path=self._angular_plugin_path,
                tsdk_path=self._tsdk_path,
                ts_ls_executable_path=self._ts_ls_executable,
            )
            log.info("Starting companion TypeScript server")
            self._ts_server.start()
            log.info("Waiting for companion TypeScript server to be ready...")
            if not self._ts_server.server_ready.wait(timeout=self.TS_SERVER_READY_TIMEOUT):
                log.warning("Companion TS server ready timeout (%s s); proceeding anyway", self.TS_SERVER_READY_TIMEOUT)
                self._ts_server.server_ready.set()
            self._ts_server_started = True
            log.info("Companion TypeScript server ready")
        except Exception:
            # Stop before dropping the reference. The companion spawns its node process in
            # `server.start()` and only *then* initializes, so every failure after that point --
            # an initialize timeout, or one of the capability asserts on the response -- would
            # otherwise orphan a live tsserver. Nothing else holds a handle to it once we return.
            log.exception("Error starting companion TypeScript server")
            self._stop_typescript_server()
            raise

    def _stop_typescript_server(self) -> None:
        if self._ts_server is not None:
            try:
                log.info("Stopping companion TypeScript server")
                self._ts_server.stop()
            except Exception as e:
                log.warning(f"Error stopping companion TypeScript server: {e}")
            finally:
                self._ts_server = None
                self._ts_server_started = False

    def _start_html_server(self) -> None:
        """Spawn vscode-html-language-server as a tertiary companion.

        ngserver does not implement ``textDocument/documentSymbol`` (returns
        -32601 for every .html file — both plain HTML and Angular templates).
        The HTML companion provides the structural element outline the user
        expects from documentSymbol on .html files. Failure to start it is
        non-fatal: we log and fall back to returning an empty list.
        """
        try:
            html_config = self._companion_config(LanguageServerId.HTML)
            log.info("Creating companion VsCodeHtmlLanguageServer")
            self._html_server = VsCodeHtmlLanguageServer(
                config=html_config,
                repository_root_path=self.repository_root_path,
                solidlsp_settings=self._solidlsp_settings,
            )
            log.info("Starting companion HTML server")
            self._html_server.start()
            if not self._html_server.server_ready.wait(timeout=self.HTML_SERVER_READY_TIMEOUT):
                log.warning("Companion HTML server ready timeout (%s s); proceeding anyway", self.HTML_SERVER_READY_TIMEOUT)
                self._html_server.server_ready.set()
            self._html_server_started = True
            log.info("Companion HTML server ready")
        except Exception:
            # Same spawn-then-initialize leak as the TS companion, and worse here: this failure is
            # swallowed, so an orphaned process would never be surfaced by a propagating exception.
            log.exception("Error starting companion HTML server; .html documentSymbol will return []")
            self._stop_html_server()

    def _stop_html_server(self) -> None:
        if self._html_server is not None:
            try:
                log.info("Stopping companion HTML server")
                self._html_server.stop()
            except Exception as e:
                log.warning(f"Error stopping companion HTML server: {e}")
            finally:
                self._html_server = None
                self._html_server_started = False

    def _find_angular_core_install(self) -> str | None:
        """Walk up from ``repository_root_path`` looking for ``node_modules/@angular/core``.

        Handles monorepo layouts (Nx, yarn/pnpm workspaces) where ``node_modules`` is
        hoisted to a workspace root above the activated sub-package. Stops walking at:
        the filesystem root, a mount-point change, or a ``package.json`` that declares
        ``"workspaces"`` (the workspace root — no need to look further).

        :return: absolute path to the discovered ``@angular/core/package.json``, or None.
        """
        cur = pathlib.Path(self.repository_root_path).resolve()
        try:
            start_dev = cur.stat().st_dev
        except OSError:
            start_dev = None
        steps = 0
        for parent in [cur, *cur.parents]:
            # Stop *before* probing across a mount-point change: a different
            # st_dev typically means we've crossed a container/volume boundary
            # and node_modules over there is unrelated.
            if start_dev is not None:
                try:
                    if parent.stat().st_dev != start_dev:
                        log.debug("Stopping @angular/core probe at %s after %d step(s) (mount-point change)", parent, steps)
                        break
                except OSError:
                    break
            steps += 1
            candidate = parent / "node_modules" / "@angular" / "core" / "package.json"
            if candidate.exists():
                log.debug("Found @angular/core after %d step(s) at %s", steps, candidate)
                return str(candidate)
            workspace_pkg = parent / "package.json"
            if workspace_pkg.exists():
                try:
                    with open(workspace_pkg, encoding="utf-8") as f:
                        if "workspaces" in json.load(f):
                            log.debug("Stopping @angular/core probe at workspace root %s after %d step(s)", parent, steps)
                            break
                except (OSError, ValueError) as e:
                    log.debug("Could not parse %s as JSON dict (%s); ignoring as workspace marker", workspace_pkg, e)
        else:
            log.debug("@angular/core probe walked %d ancestor(s) without finding an install or a workspace root", steps)
        return None

    def _check_angular_core_in_project(self) -> None:
        """Warn loudly if the project does not appear to have @angular/core installed."""
        found = self._find_angular_core_install()
        if found is None:
            log.warning(
                "Angular language server activated but @angular/core was not found in any "
                "node_modules from %s upward. ngserver will report files as 'not in an "
                "Angular project' and template-aware features will be disabled. Run "
                "`npm install` in the workspace root to enable Angular features.",
                self.repository_root_path,
            )
        else:
            log.debug("Found @angular/core at %s", found)

    def _create_base_initialize_params(self) -> dict:
        params: dict = {
            "locale": "en",
            "capabilities": {
                "textDocument": {
                    "synchronization": {"didSave": True, "dynamicRegistration": True},
                    "completion": {"dynamicRegistration": True, "completionItem": {"snippetSupport": True}},
                    "definition": {"dynamicRegistration": True},
                    "references": {"dynamicRegistration": True},
                    "documentSymbol": {
                        "dynamicRegistration": True,
                        "hierarchicalDocumentSymbolSupport": True,
                        "symbolKind": {"valueSet": list(range(1, 27))},
                    },
                    "hover": {"dynamicRegistration": True, "contentFormat": ["markdown", "plaintext"]},
                    "rename": {"dynamicRegistration": True, "prepareSupport": True},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "didChangeConfiguration": {"dynamicRegistration": True},
                    "symbol": {"dynamicRegistration": True},
                },
            },
            "initializationOptions": {
                "ngProbeLocations": [os.path.join(self._install_dir, "node_modules")],
                "tsProbeLocations": [os.path.join(self._install_dir, "node_modules")],
                "forceStrictTemplates": False,
            },
        }
        return params

    @override
    def _start_server(self) -> None:
        self._check_angular_core_in_project()
        # Start the companion TS server first so .ts operations are immediately available.
        self._start_typescript_server()
        # Start the HTML companion so .html documentSymbol works on first call.
        self._start_html_server()

        def do_nothing(_params: dict) -> None:
            return

        def window_log_message(msg: dict) -> None:
            log.info(f"LSP: window/logMessage: {msg}")

        def angular_project_loading_finish(_params: dict) -> None:
            log.info("Angular project loading finished")
            self.server_ready.set()

        # Standard LSP boilerplate
        self.server.on_notification("window/logMessage", window_log_message)
        self.server.on_notification("textDocument/publishDiagnostics", do_nothing)
        self.server.on_notification("$/progress", do_nothing)
        self.server.on_request("client/registerCapability", lambda _params: None)
        self.server.on_request("workspace/configuration", lambda _params: [{}])

        # Angular-specific notifications (custom protocol from ngserver)
        self.server.on_notification("angular/projectLoadingStart", do_nothing)
        self.server.on_notification("angular/projectLoadingFinish", angular_project_loading_finish)
        self.server.on_notification("angular/projectLanguageService", do_nothing)

        # Companions are already running. If anything below fails, our caller never
        # received an initialised handle and therefore can't invoke stop() — so we
        # tear down both companions and any partially-started ngserver process here
        # to avoid leaking Node processes.
        try:
            log.info("Starting Angular language server (ngserver)")
            self.server.start()
            init_params = self._create_initialize_params()
            init_response = self.server.send.initialize(init_params)
            log.debug("Angular LS initialize response: %s", init_response)
            self.server.notify.initialized({})
            self._warm_up_project()
            self._activate_additional_workspaces()
        except Exception:
            self._stop_typescript_server()
            self._stop_html_server()
            try:
                self.server.stop()
            except Exception as e:
                log.warning("Error stopping ngserver during startup-failure cleanup: %s", e)
            raise

    def _warm_up_project(self) -> None:
        """
        Resolve the Angular project before the first query.

        ngserver does not load the project on `initialized` — it loads it lazily, on the first document
        open. Without this, `projectLoadingFinish` arrives only when a real query happens (on one real
        app: never sooner than 71s after startup, median ~8 minutes), so the *first* symbol query runs
        against an unresolved project and cross-file references come back silently incomplete. Opening
        one .ts file up front triggers the load, which is what makes the wait below meaningful.
        """
        seed = self._find_representative_source_file(self.repository_root_path)
        if seed is None:
            log.info("No TypeScript project to warm ngserver up with; skipping the project load wait")
            self.server_ready.set()
            return

        log.info("Opening %s to trigger the ngserver project load", seed)
        try:
            with self.open_file(os.path.relpath(seed, self.repository_root_path)):
                if not self.server_ready.wait(timeout=self.NG_SERVER_READY_TIMEOUT):
                    log.info("Timeout waiting for ngserver project load; proceeding anyway")
                    self.server_ready.set()
        except SolidLSPException as e:
            # A terminated ngserver is not a warm-up problem: swallowing it would report a
            # successful startup and surface the failure from whatever ran next instead.
            if e.is_language_server_terminated():
                raise
            log.warning("ngserver warm-up via %s failed (%s); proceeding anyway", seed, e)
            self.server_ready.set()
        except Exception as e:
            # The warm-up is an optimisation; a seed file we cannot read is no reason to fail startup.
            log.warning("ngserver warm-up via %s failed (%s); proceeding anyway", seed, e)
            self.server_ready.set()

    @override
    def _find_representative_source_file(self, directory: str) -> str | None:
        """The cheapest .ts file that makes ngserver resolve the project: prefer a component, else any.

        Returns None if the directory contains no ``tsconfig.json``: without one ngserver never loads a
        project and so never sends ``projectLoadingFinish``, and opening a file would only burn the
        full ``NG_SERVER_READY_TIMEOUT`` on every startup (measured: 31s vs 1s when skipped).

        The ``tsconfig.json`` may sit anywhere in the tree, not necessarily next to the chosen seed —
        deliberately looser than the TypeScript sibling, which picks a file adjacent to the tsconfig:
        ngserver resolves the owning project from the file itself, and in a monorepo the seed and the
        tsconfig that covers it routinely live in different directories.
        """
        component: str | None = None
        fallback: str | None = None
        has_tsconfig = False
        scanned_dirs = 0
        for dirpath, dirnames, filenames in os.walk(directory):
            # prune in place so a big node_modules is never descended into; sort so the seed is the
            # same file on every machine rather than whatever the filesystem happened to list first
            dirnames[:] = sorted(d for d in dirnames if not self.is_ignored_dirname(d))
            has_tsconfig = has_tsconfig or "tsconfig.json" in filenames
            for name in sorted(filenames):
                if not name.endswith(".ts") or name.endswith((".d.ts", ".spec.ts")):
                    continue
                path = os.path.join(dirpath, name)
                if name.endswith(".component.ts"):
                    if component is None:
                        component = path
                elif fallback is None:
                    fallback = path
            if has_tsconfig and component is not None:
                return component
            scanned_dirs += 1
            # ponytail: fixed budget rather than a cleverer search. A repo with no .component.ts
            # anywhere (a plain-TS workspace folder) would otherwise walk its whole source tree just
            # to confirm the preference cannot be satisfied; once a fallback exists, that walk buys
            # nothing after a point. Raise it if a real project's components turn out to sit deeper.
            if has_tsconfig and fallback is not None and scanned_dirs >= self.MAX_SEED_SEARCH_DIRS:
                log.info("Seed search stopped after %d directories under %s; using %s", scanned_dirs, directory, fallback)
                return fallback
        return (component or fallback) if has_tsconfig else None

    @override
    def _signal_expect_indexing(self) -> None:
        # `_activate_additional_workspaces` is about to didOpen a file from an extra folder, which is
        # what makes ngserver load that folder's project. Clear the flag the load will re-raise.
        self.server_ready.clear()

    @override
    def _wait_for_additional_workspace_indexing(self) -> None:
        # Without this the base class returns from `start()` as soon as the didOpens are sent, and the
        # first query races ngserver's project load — the very bug the startup warm-up fixed.
        if self.server_ready.wait(timeout=self.NG_SERVER_READY_TIMEOUT):
            log.info("Additional workspace project load finished")
        else:
            log.info("Timeout waiting for additional workspace project load; proceeding anyway")
            self.server_ready.set()

    @override
    def stop(self, shutdown_timeout: float = 5.0) -> None:
        self._stop_typescript_server()
        self._stop_html_server()
        super().stop(shutdown_timeout)

    @override
    def _get_wait_time_for_cross_file_referencing(self) -> float:
        return 5.0

    @override
    def _get_preferred_definition(self, definitions: list[ls_types.Location]) -> ls_types.Location:
        return prefer_non_node_modules_definition(definitions)

    # ---------------------------------------------------------------------
    # Request routing — see module docstring for rationale per (op, ext) pair.
    # ---------------------------------------------------------------------

    @override
    def _request_raw_document_symbols(
        self, relative_file_path: str, file_data: LSPFileBuffer | None
    ) -> list[SymbolInformation] | list[DocumentSymbol] | None:
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server._request_raw_document_symbols(relative_file_path, file_data=None)
        # ngserver returns -32601 for textDocument/documentSymbol on every .html file.
        # Route to the HTML companion which gives the structural element tree
        # (works on both plain HTML like index.html and Angular templates).
        if self._is_html_template_file(relative_file_path):
            if self._html_server is not None and self._html_server_started:
                with self._html_server.open_file(relative_file_path):
                    return self._html_server._request_raw_document_symbols(relative_file_path, file_data=None)
            log.debug("HTML companion unavailable for %s; returning None", relative_file_path)
            return None
        return super()._request_raw_document_symbols(relative_file_path, file_data)

    @override
    def request_definition(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server.request_definition(relative_file_path, line, column)
        # HTML templates: ngserver knows how to resolve template -> component
        return super().request_definition(relative_file_path, line, column)

    @override
    def request_references(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        """For .ts symbols, the union of ngserver's and the TS companion's references.

        Neither is complete on its own. ngserver aggregates the template usages the companion
        cannot see (which is why it stays the primary), but it answers from the project owning
        the queried file alone: usages living in another project — a folder from
        ``additional_workspace_folders``, or a second ``tsconfig.json`` in a monorepo — are
        absent from its answer and present in the companion's. Both were verified on the
        ``cross_package_lib`` fixture.
        """
        references = super().request_references(relative_file_path, line, column)
        if self._ts_server is None or not self._is_typescript_file(relative_file_path):
            return references

        try:
            with self._ts_server.open_file(relative_file_path):
                companion_references = self._ts_server.request_references(relative_file_path, line, column)
        except SolidLSPException as e:
            # Termination must propagate so tools_base can restart the LS and retry (as in ls.py).
            if e.is_language_server_terminated():
                raise
            log.warning("Companion TS server failed on references for %s (%s); using ngserver's answer alone", relative_file_path, e)
            return references
        except Exception as e:
            # ngserver's answer is already in hand and is the primary one; a companion failure
            # degrades cross-project coverage but must not turn a usable result into an error.
            log.warning("Companion TS server failed on references for %s (%s); using ngserver's answer alone", relative_file_path, e)
            return references
        seen = {self._location_key(location) for location in references}
        for location in companion_references:
            key = self._location_key(location)
            if key not in seen:
                seen.add(key)
                references.append(location)
        return references

    @staticmethod
    def _location_key(location: ls_types.Location) -> tuple[str, int, int]:
        """Identity of a reference, on the one field both servers normalise.

        Not the raw ``uri``: that is whatever each process spelled it, and the two disagree —
        ``TypeScriptLanguageServer._get_published_diagnostics_uri`` exists precisely because
        tsserver lower-cases the Windows drive letter. ``absolutePath`` is normalised by
        ``convert_location_item`` for both, so a same-location pair collapses instead of
        showing the user the reference twice.
        """
        start = location["range"]["start"]
        return os.path.normcase(location["absolutePath"]), start["line"], start["character"]

    @override
    def request_rename_symbol_edit(self, relative_file_path: str, line: int, column: int, new_name: str) -> ls_types.WorkspaceEdit | None:
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server.request_rename_symbol_edit(relative_file_path, line, column, new_name)
        return super().request_rename_symbol_edit(relative_file_path, line, column, new_name)

    @override
    def request_hover(
        self, relative_file_path: str, line: int, column: int, file_buffer: LSPFileBuffer | None = None
    ) -> ls_types.Hover | None:
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server.request_hover(relative_file_path, line, column, file_buffer=file_buffer)
        return super().request_hover(relative_file_path, line, column, file_buffer=file_buffer)

    @override
    def request_implementation(self, relative_file_path: str, line: int, column: int) -> list[ls_types.Location]:
        # ngserver does not advertise textDocument/implementation (returns -32601);
        # the companion typescript-language-server (with the @angular/language-service
        # plugin loaded) does, since the underlying tsserver implements it for
        # interface→implementation, abstract→concrete, etc. Keep this routed even
        # for .html paths because the LSP method is meaningless on plain HTML.
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server.request_implementation(relative_file_path, line, column)
        log.debug(
            "request_implementation called on non-TS path %s; ngserver does not advertise the LSP method "
            "and the request is meaningless on plain HTML — returning []",
            relative_file_path,
        )
        return []

    @override
    def get_published_diagnostics_generation(self, relative_file_path: str) -> int:
        # Same split as the published diagnostics below, and it must stay identical: a generation
        # counter read off ngserver would never advance for the diagnostics the companion published.
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            return self._ts_server.get_published_diagnostics_generation(relative_file_path)
        return super().get_published_diagnostics_generation(relative_file_path)

    @override
    def get_cached_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic] | None:
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            return self._ts_server.get_cached_published_text_document_diagnostics(
                relative_file_path, start_line=start_line, end_line=end_line, min_severity=min_severity
            )
        return super().get_cached_published_text_document_diagnostics(
            relative_file_path, start_line=start_line, end_line=end_line, min_severity=min_severity
        )

    @override
    def request_published_text_document_diagnostics(
        self,
        relative_file_path: str,
        after_generation: int = -1,
        timeout: float = 2.5,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
        allow_cached: bool = True,
    ) -> list[ls_types.Diagnostic] | None:
        # ngserver publishes for .html templates, and for a .ts file whose *inline* template has an
        # error (measured 0.39s) — but never for an ordinary TypeScript error, where it stayed silent
        # for the full 15s we waited. Asking it therefore burned the whole timeout (2.5s) on every
        # edited component before Serena fell back to pull diagnostics. The companion covers both
        # (the @angular/language-service plugin gives it the inline templates) in a measured 1.8s.
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server.request_published_text_document_diagnostics(
                    relative_file_path,
                    after_generation=after_generation,
                    timeout=timeout,
                    start_line=start_line,
                    end_line=end_line,
                    min_severity=min_severity,
                    allow_cached=allow_cached,
                )
        return super().request_published_text_document_diagnostics(
            relative_file_path,
            after_generation=after_generation,
            timeout=timeout,
            start_line=start_line,
            end_line=end_line,
            min_severity=min_severity,
            allow_cached=allow_cached,
        )

    @override
    def request_text_document_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> list[ls_types.Diagnostic]:
        # ngserver does not handle pull diagnostics for .ts files in the way tsserver
        # does — it produces template diagnostics on .html attached via templateUrl,
        # but for component classes we want the TS error stream, which lives in the
        # companion typescript-language-server.
        if self._ts_server is not None and self._is_typescript_file(relative_file_path):
            with self._ts_server.open_file(relative_file_path):
                return self._ts_server.request_text_document_diagnostics(
                    relative_file_path, start_line=start_line, end_line=end_line, min_severity=min_severity
                )
        return super().request_text_document_diagnostics(
            relative_file_path, start_line=start_line, end_line=end_line, min_severity=min_severity
        )

    @override
    def request_file_diagnostics(
        self,
        relative_file_path: str,
        start_line: int = 0,
        end_line: int = -1,
        min_severity: int = 4,
    ) -> ls_types.FileDiagnostics:
        result = super().request_file_diagnostics(relative_file_path, start_line=start_line, end_line=end_line, min_severity=min_severity)
        try:
            eslint_result = self._request_eslint_diagnostics(relative_file_path)
        except SolidLSPException as exc:
            result.supplemental_messages.append(str(exc))
        else:
            result.diagnostics = result.diagnostics + self._filter_diagnostics(
                eslint_result.diagnostics, start_line, end_line, min_severity
            )
            result.supplemental_messages.extend(eslint_result.supplemental_messages)
        return result

    def _request_eslint_diagnostics(self, relative_file_path: str) -> ls_types.FileDiagnostics:
        """Run the project's configured ESLint for a TypeScript file or external template."""
        config_path = self._eslint_config_path
        if config_path is None:
            return ls_types.FileDiagnostics([])
        config_dir = config_path.parent
        file_path = pathlib.Path(self.repository_root_path, relative_file_path).resolve()
        if file_path.suffix.lower() not in {".ts", ".tsx", ".mts", ".cts", ".html"} or not file_path.is_relative_to(config_dir):
            return ls_types.FileDiagnostics([])

        eslint_cli = pathlib.Path(self.repository_root_path, "node_modules", "eslint", "bin", "eslint.js")
        node = shutil.which("node")
        if node is None or not eslint_cli.is_file():
            raise SolidLSPException("Angular ESLint diagnostics require Node.js and ESLint installed in the project root.")

        # separate structured results from console output produced by the config or plugins
        try:
            with TemporaryDirectory(prefix="serena-eslint-") as result_directory:
                output_file = pathlib.Path(result_directory, "diagnostics.json")
                command = [
                    node,
                    str(eslint_cli),
                    "--config",
                    str(config_path),
                    "--format",
                    "json",
                    "--output-file",
                    str(output_file),
                    "--",
                    str(file_path),
                ]
                result = subprocess_run(command, cwd=config_dir, encoding="utf-8", timeout=30)
                console_output = "\n".join(output.strip() for output in (result.stdout, result.stderr) if output.strip())
                if result.returncode not in (0, 1):
                    raise SolidLSPException(f"ESLint failed for {relative_file_path} (exit {result.returncode})\n{console_output}")
                lint_results = json.loads(output_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, TimeoutExpired) as exc:
            raise SolidLSPException(f"Could not collect ESLint diagnostics for {relative_file_path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise SolidLSPException(f"ESLint returned invalid JSON for {relative_file_path}: {exc}") from exc

        # eslint locations are one-based; file-level messages may omit the location
        diagnostics: list[ls_types.Diagnostic] = []
        uri = file_path.as_uri()
        for lint_result in lint_results:
            for finding in lint_result["messages"]:
                line = finding.get("line", 1)
                column = finding.get("column", 1)
                diagnostic: ls_types.Diagnostic = {
                    "uri": uri,
                    "source": "eslint",
                    "severity": DiagnosticSeverity.Error if finding["severity"] == 2 else DiagnosticSeverity.Warning,
                    "message": finding["message"],
                    "range": {
                        "start": {"line": line - 1, "character": column - 1},
                        "end": {"line": finding.get("endLine", line) - 1, "character": finding.get("endColumn", column) - 1},
                    },
                }
                if finding.get("ruleId") is not None:
                    diagnostic["code"] = finding["ruleId"]
                diagnostics.append(diagnostic)
        supplemental_messages = [f"ESLint console output\n{console_output}"] if console_output else []
        return ls_types.FileDiagnostics(diagnostics, supplemental_messages)

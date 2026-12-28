"""
The Serena Model Context Protocol (MCP) Server
"""
# SPDX-License-Identifier: GPL-3.0-or-later

import functools
import json
import multiprocessing
import os
import platform
import signal
import subprocess
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from logging import Logger
from typing import TYPE_CHECKING, Optional, TypeVar, cast

import requests
import webview
from sensai.util import logging
from sensai.util.helper import mark_used
from sensai.util.logging import LogTime
from sensai.util.string import ToStringMixin, dict_string, list_string

from interprompt.jinja_template import JinjaTemplate
from serena import serena_version
from serena.analytics import RegisteredTokenCountEstimator, ReplFacadeMethodUsageStats, ToolUsageStats
from serena.config.context_mode import SerenaAgentContext, SerenaAgentMode
from serena.config.serena_config import (
    AgentInterface,
    ModeSelectionDefinition,
    ModeSelectionDefinitionWithAddedModes,
    ModeSelectionDefinitionWithBaseModes,
    NamedApiInclusionDefinition,
    NamedToolInclusionDefinition,
    RegisteredProject,
    SerenaConfig,
    SerenaPaths,
    ToolInclusionDefinition,
)
from serena.dashboard.dashboard_api import SerenaDashboardAPI
from serena.dashboard.dashboard_tray_manager import SerenaDashboardTrayManager
from serena.dashboard.dashboard_viewer import SerenaDashboardViewer, open_url_in_browser
from serena.language_backend import BuiltinLanguageBackend, LanguageBackend
from serena.ls_manager import LanguageServerManager
from serena.memories.memory_manager import MemoryManager
from serena.project import Project
from serena.prompt_factory import SerenaPromptFactory
from serena.repl.api.cfg_api import ConfigApi
from serena.repl.api.edit_api import EditApi
from serena.repl.api.ext_api import ExternalProjectsApi
from serena.repl.api.fs_api import FsApi
from serena.repl.api.mem_api import MemoryApi
from serena.repl.api.shell_api import ShellApi
from serena.repl.facade import ApiScope, Facade
from serena.repl.repl import SerenaRepl
from serena.session import SerenaSession, SessionRegistry
from serena.task_executor import TaskExecutor
from serena.tools import (
    ActivateProjectTool,
    GetCurrentConfigTool,
    InitialInstructionsTool,
    OnboardingTool,
    OpenDashboardTool,
    ReadMemoryTool,
    ReplaceContentTool,
    SerenaReplTool,
    Tool,
    ToolMarker,
    ToolRegistry,
    tools_base,
)
from serena.util.gui import system_has_usable_display
from serena.util.inspection import iter_subclasses
from serena.util.logging import MemoryLogHandler
from solidlsp.ls_config import LanguageServerIdLike
from solidlsp.util import subprocess_util
from solidlsp.util.subprocess_util import subprocess_run

if TYPE_CHECKING:
    from serena.gui_log_viewer import GuiLogViewer

log = logging.getLogger(__name__)
TTool = TypeVar("TTool", bound="Tool")
T = TypeVar("T")
SUCCESS_RESULT = "OK"


class ProjectNotFoundError(Exception):
    pass


class AvailableTools(ToStringMixin):
    """
    Represents the set of available/exposed tools of a SerenaAgent.
    """

    def __init__(self, tools: list[Tool]):
        """
        :param tools: the list of available tools
        """
        self.tools = tools
        self.tool_names = sorted([tool.get_name_from_cls() for tool in tools])
        """
        the list of available tool names, sorted alphabetically
        """
        self._tool_name_set = set(self.tool_names)
        self.tool_marker_names = set()
        for marker_class in iter_subclasses(ToolMarker):
            for tool in tools:
                if isinstance(tool, marker_class):
                    self.tool_marker_names.add(marker_class.__name__)

    def __len__(self) -> int:
        return len(self.tools)

    def _tostring_object_info(self) -> str:
        return list_string(self.tool_names, brackets=None)

    def contains_tool_name(self, tool_name: str) -> bool:
        return tool_name in self._tool_name_set

    def contains_tool_class(self, tool_class: type[Tool]) -> bool:
        return self.contains_tool_name(tool_class.get_name_from_cls())


class ToolSet:
    """
    Represents a set of tools by their names.
    """

    LEGACY_TOOL_NAME_MAPPING = {"replace_regex": ReplaceContentTool.get_name_from_cls()}
    """
    maps legacy tool names to their new names for backward compatibility
    """

    def __init__(self, tool_names: set[str]) -> None:
        self._tool_names = tool_names

    def __len__(self) -> int:
        return len(self._tool_names)

    @classmethod
    def default(cls) -> "ToolSet":
        """
        :return: the default tool set, which contains all tools that are enabled by default
        """
        from serena.tools import ToolRegistry

        return cls(set(ToolRegistry().get_tool_names_default_enabled()))

    def apply(self, *tool_inclusion_definitions: "ToolInclusionDefinition") -> "ToolSet":
        """
        Applies one or more tool inclusion definitions to this tool set,
        resulting in a new tool set.

        :param tool_inclusion_definitions: the definitions to apply
        :return: a new tool set with the definitions applied
        """
        from serena.tools import ToolRegistry

        def get_updated_tool_name(tool_name: str) -> str:
            """Retrieves the updated tool name if the provided tool name is deprecated, logging a warning."""
            if tool_name in self.LEGACY_TOOL_NAME_MAPPING:
                new_tool_name = self.LEGACY_TOOL_NAME_MAPPING[tool_name]
                log.warning("Tool name '%s' is deprecated, please use '%s' instead", tool_name, new_tool_name)
                return new_tool_name
            return tool_name

        def is_marker(name: str) -> bool:
            return name.startswith("ToolMarker")

        def get_marker(name: str) -> type[ToolMarker] | None:
            marker_cls = getattr(tools_base, name, None)
            if marker_cls is not None and issubclass(marker_cls, ToolMarker):
                return marker_cls
            return None

        registry = ToolRegistry()
        tool_names = set(self._tool_names)
        for definition in tool_inclusion_definitions:
            if definition.is_fixed_tool_set():
                tool_names = set()
                for fixed_tool in definition.fixed_tools:
                    if is_marker(fixed_tool):
                        marker_class = get_marker(fixed_tool)
                        if marker_class is None:
                            log.warning(f"Tool marker '{fixed_tool}' not found; skipping definition.")
                            continue
                        for reg_tool in registry.iter_registered_tools():
                            if reg_tool.has_marker(marker_class):
                                tool_names.add(reg_tool.tool_name)
                    else:
                        fixed_tool = get_updated_tool_name(fixed_tool)
                        if registry.check_valid_tool_name(fixed_tool, " (in fixed tools set)"):
                            tool_names.add(fixed_tool)
                log.info(f"{definition} defined a fixed tool set with {len(tool_names)} tools: {', '.join(tool_names)}")
            else:
                included_tools = []
                excluded_tools = []
                for included_tool in definition.included_optional_tools:
                    if is_marker(included_tool):
                        marker_class = get_marker(included_tool)
                        if marker_class is None:
                            log.warning(f"Tool marker '{included_tool}' not found; skipping inclusion.")
                            continue
                        for reg_tool in registry.iter_registered_tools():
                            if reg_tool.has_marker(marker_class) and reg_tool.tool_name not in tool_names:
                                tool_names.add(reg_tool.tool_name)
                                included_tools.append(reg_tool.tool_name)
                    else:
                        included_tool = get_updated_tool_name(included_tool)
                        if (
                            registry.check_valid_tool_name(included_tool, " (in included optional tools)")
                            and included_tool not in tool_names
                        ):
                            tool_names.add(included_tool)
                            included_tools.append(included_tool)
                for excluded_tool in definition.excluded_tools:
                    if is_marker(excluded_tool):
                        marker_class = get_marker(excluded_tool)
                        if marker_class is None:
                            log.warning(f"Tool marker '{excluded_tool}' not found; skipping exclusion.")
                            continue
                        for tool_name in list(tool_names):
                            reg_tool = registry.get_registered_tool_by_name(tool_name)
                            if reg_tool.has_marker(marker_class):
                                tool_names.remove(tool_name)
                                excluded_tools.append(tool_name)
                    else:
                        excluded_tool = get_updated_tool_name(excluded_tool)
                        registry.check_valid_tool_name(excluded_tool, " (in excluded tools)")
                        if excluded_tool in tool_names:
                            tool_names.remove(excluded_tool)
                            excluded_tools.append(excluded_tool)
                if included_tools:
                    log.info(f"{definition} included {len(included_tools)} tools: {', '.join(included_tools)}")
                if excluded_tools:
                    log.info(f"{definition} excluded {len(excluded_tools)} tools: {', '.join(excluded_tools)}")
        return ToolSet(tool_names)

    def without_editing_tools(self) -> "ToolSet":
        """
        :return: a new tool set that excludes all tools that can edit
        """
        from serena.tools import ToolRegistry

        registry = ToolRegistry()
        tool_names = set(self._tool_names)
        for tool_name in self._tool_names:
            if registry.get_tool_class_by_name(tool_name).can_edit():
                tool_names.remove(tool_name)
        return ToolSet(tool_names)

    def get_tool_names(self) -> set[str]:
        """
        Returns the names of the tools that are currently included in the tool set.
        """
        return self._tool_names

    def includes_name(self, tool_name: str) -> bool:
        return tool_name in self._tool_names

    def to_available_tools(self, all_tools: dict[type[Tool], Tool]) -> AvailableTools:
        return AvailableTools([t for t in all_tools.values() if self.includes_name(t.get_name())])


class ActiveModes:
    _mode_instances: dict[str, SerenaAgentMode] = {}

    def __init__(self, background_base_modes: Sequence[SerenaAgentMode] | None = None) -> None:
        """
        :param background_base_modes: base modes that are always active in the background and will not be removed
            by applications of mode selection definitions via method `apply`
        """
        self._background_base_modes = background_base_modes or []
        self._configured_base_modes: Sequence[str] | None = None
        self._configured_default_modes: Sequence[str] | None = None
        self._added_modes: set[str] = set()
        self._dynamically_activated_mode_names: set[str] = set()
        """
        the subset of active mode names that are dynamically activated (not necessarily enabled after project change)
        """
        self._active_mode_names: Sequence[str] = []
        """
        the full list of active mode names (not including background base modes)
        """

    def apply(self, mode_selection: ModeSelectionDefinition) -> None:
        log.debug("Applying mode selection definition %s", mode_selection)

        # apply overrides
        if isinstance(mode_selection, ModeSelectionDefinitionWithBaseModes):
            if mode_selection.base_modes is not None:
                self._configured_base_modes = mode_selection.base_modes
        if mode_selection.default_modes is not None:
            self._configured_default_modes = mode_selection.default_modes
        log.debug("Current mode selection: base_modes=%s, default_modes=%s", self._configured_base_modes, self._configured_default_modes)

        # apply added modes (if any)
        if isinstance(mode_selection, ModeSelectionDefinitionWithAddedModes):
            if mode_selection.added_modes:
                log.debug("Adding modes: %s", mode_selection.added_modes)
                self._added_modes.update(mode_selection.added_modes)
                log.debug("Current added modes: %s", self._added_modes)

        self._dynamically_activated_mode_names = set(self._configured_default_modes or []) | self._added_modes
        self._active_mode_names = sorted(set(self._configured_base_modes or []) | self._dynamically_activated_mode_names)

    def get_mode_names(self) -> Sequence[str]:
        """
        :return: the ordered list of active mode names (not including the non-user-facing background base modes)
        """
        return self._active_mode_names

    @classmethod
    def get_mode_instance(cls, mode_name: str) -> SerenaAgentMode:
        if mode_name not in cls._mode_instances:
            cls._mode_instances[mode_name] = SerenaAgentMode.load(mode_name)
        return cls._mode_instances[mode_name]

    def get_modes(self, include_background_base_modes: bool = False) -> Sequence[SerenaAgentMode]:
        result: list[SerenaAgentMode] = []
        if include_background_base_modes:
            result.extend(self._background_base_modes)
        result.extend([self.get_mode_instance(mode_name) for mode_name in self._active_mode_names])
        return result

    def get_dynamically_activated_modes(self) -> Sequence[SerenaAgentMode]:
        return [self.get_mode_instance(mode_name) for mode_name in self._dynamically_activated_mode_names]

    def get_base_modes(self, include_background_base_modes: bool = False) -> Sequence[SerenaAgentMode]:
        result: list[SerenaAgentMode] = []
        if include_background_base_modes:
            result.extend(self._background_base_modes)
        result.extend([self.get_mode_instance(mode_name) for mode_name in self._configured_base_modes or []])
        return result


class ProjectPromptProvisionStatus:
    """
    Manages the status of the provision of project-specific prompts
    """

    @dataclass
    class SessionStatus:
        mode_prompts_provided: bool = False
        project_activation_message_provided: bool = False

    def __init__(self, newly_activated_mode_names: set[str] | None = None):
        """
        :param newly_activated_mode_names: list of mode names that have been newly activated (by dynamic project activation)
            and for which prompts must still be provided (either in the system prompt or via the activation message)
        """
        if newly_activated_mode_names is None:
            newly_activated_mode_names = set()
        self._newly_activated_mode_names: set[str] = newly_activated_mode_names
        self._session_status_dict: dict[str, ProjectPromptProvisionStatus.SessionStatus] = defaultdict(lambda: self.SessionStatus())

    def _get_session_status(self, session_id: str) -> SessionStatus:
        return self._session_status_dict[session_id]

    def is_mode_prompt_already_provided(self, mode_name: str, session_id: str) -> bool:
        """
        :param mode_name: the mode name
        :param session_id: the client session ID
        :return: whether the mode name was already provided (in a project-specific activation message) and therefore
            should not be included again (in the Serena instructions manual)
        """
        if not self._get_session_status(session_id).mode_prompts_provided:
            return False
        return mode_name in self._newly_activated_mode_names

    def get_modes_with_prompts_to_be_provided_for_project_activation(self, session_id: str) -> list[SerenaAgentMode]:
        """
        Gets the modes that have been newly activated and for which prompts still need to be provided
        (in dynamic project activation message).

        :param: session_id: the client session ID
        :return: the modes
        """
        result = []

        # Note: We always want to provide the prompts of newly activated modes in the activation message
        #   because some clients (e.g. Claude Desktop) use a single session for all chats.
        #   Therefore, we view project activation as an "entry action", which must always provide
        #   all the information that is relevant to the project
        # Because of this, we cannot use a condition like this:
        #   new_mode_prompts_must_be_provided_for_activation = not self._get_session_status(session_id).mode_prompts_provided
        new_mode_prompts_must_be_provided_for_activation = True
        mark_used(session_id)

        if new_mode_prompts_must_be_provided_for_activation:
            for mode_name in self._newly_activated_mode_names:
                mode = ActiveModes.get_mode_instance(mode_name)
                if mode.has_prompt():
                    result.append(mode)
        return result

    def mark_mode_prompts_as_provided(self, session_id: str) -> None:
        """
        Marks the prompts for all newly activated modes as provided, so that they will not be included in the project activation message.

        :param session_id: the client session ID
        """
        self._get_session_status(session_id).mode_prompts_provided = True

    def mark_project_activation_message_as_provided(self, session_id: str) -> None:
        """
        Marks the project activation message as provided, so that it will not be included again in case of multiple activations of the same project.

        :param session_id: the client session ID
        """
        self._get_session_status(session_id).project_activation_message_provided = True

    def is_project_activation_message_already_provided(self, session_id: str) -> bool:
        """
        :param session_id: the client session ID
        :return: whether the project activation message was already provided and therefore should not be included again
        """
        return self._get_session_status(session_id).project_activation_message_provided


class DashboardManager:
    class Mode(Enum):
        BROWSER = "browser"
        """
        Open the dashboard in the default browser; supported on all platforms.
        """
        WEBVIEW = "app"
        """
        Open the dashboard via a native window (using pywebview) which minimises to the tray;
        supported on Windows and macOS (but on macOS, tray apps for multiple instances accumulate 
        in the top bar, which users may not want)
        """
        TRAY_MANAGER = "tray_manager"
        """
        Register dashboard instance with a central manager tray app (single tray icon for all instances), 
        spawning the tray manager if not already running; supported on macOS and Windows.
        """

        @classmethod
        def from_platform(cls) -> "DashboardManager.Mode":
            match platform.system():
                case "Windows":
                    return cls.TRAY_MANAGER
                case "Darwin":
                    return cls.TRAY_MANAGER
                case _:
                    return cls.BROWSER

        def is_supported(self) -> bool:
            """
            :return: whether the mode is supported on the current platform
            """
            if self == DashboardManager.Mode.WEBVIEW:
                return SerenaDashboardViewer.is_current_platform_supported()
            elif self == DashboardManager.Mode.TRAY_MANAGER:
                return SerenaDashboardTrayManager.is_current_platform_supported()
            else:
                return True

    def __init__(
        self,
        port: int,
        host_listen_address: str,
        open_dashboard_on_launch: bool,
        active_project: Project | None = None,
        mode_str: str | None = None,
    ):
        # determine requested mode
        if mode_str is not None:
            try:
                mode = self.Mode(mode_str)
            except ValueError:
                mode = self.Mode.from_platform()
                log.warning(f"Invalid dashboard interface mode '{mode_str}' specified; falling back to platform default '{mode.value}'.")
        else:
            mode = self.Mode.from_platform()

        # check for mode compatibility
        if not mode.is_supported():
            fallback_mode = self.Mode.from_platform()
            log.warning(
                f"Dashboard interface mode '{mode.value}' is not supported on the current platform; "
                f"falling back to '{fallback_mode.value}'."
            )
            mode = fallback_mode

        self._port = port
        self._mode = mode
        self._dashboard_viewer_process: multiprocessing.Process | None = None
        self._tray_manager_lock = threading.Lock()

        dashboard_host = host_listen_address
        if dashboard_host == "0.0.0.0":
            dashboard_host = "localhost"
        self.url = f"http://{dashboard_host}:{port}/dashboard/index.html"

        # handle startup
        match self._mode:
            case self.Mode.WEBVIEW:
                self._start_dashboard_viewer(minimized=not open_dashboard_on_launch)
            case self.Mode.TRAY_MANAGER:
                init_fn = lambda: self._tray_manager_register(open_on_launch=open_dashboard_on_launch, active_project=active_project)
                threading.Thread(target=init_fn, name="init-DashboardTrayManager", daemon=True).start()
            case self.Mode.BROWSER:
                if open_dashboard_on_launch:
                    if not system_has_usable_display():
                        log.info("Not opening the Serena dashboard because no usable display was detected.")
                    else:
                        self.open_dashboard_in_browser()

    def open_dashboard_in_browser(self) -> None:
        open_url_in_browser(self.url, use_subprocess=True)

    @staticmethod
    def _start_dashboard_viewer_process_function(url: str, minimized: bool, parent_process_id: int) -> None:
        """
        Main function of the subprocess for starting the dashboard viewer
        """
        try:
            SerenaDashboardViewer(url, start_minimized=minimized, parent_process_id=parent_process_id).run()
        except webview.errors.WebViewException as e:
            log.warning(f"Could not open Serena Dashboard viewer. Cause:\n{e}")
            # Fall back to opening the browser window if the window was supposed to be shown directly
            if not minimized:
                open_url_in_browser(url, use_subprocess=True)

    def _start_dashboard_viewer(self, minimized: bool) -> None:
        """
        Starts the dashboard viewer (in a separate process) or, if the current platform does not support it,
        opens the dashboard in the default web browser.

        :param minimized: whether the dashboard viewer should be started minimized (if supported on the current platform).
            If the viewer is not supported on the current platform, then this controls whether to open the browser window.
        """
        self._dashboard_viewer_process = multiprocessing.Process(
            target=self._start_dashboard_viewer_process_function, args=(self.url, minimized, os.getpid()), daemon=True
        )
        self._dashboard_viewer_process.start()

    def _tray_manager_register(self, open_on_launch: bool, active_project: Project | None) -> None:
        """
        Ensure the tray manager is running and register this dashboard instance with it.

        If the current platform supports the native tray manager, this method starts
        the manager (if not already running) and registers the instance. Otherwise,
        it falls back to opening the dashboard in the default web browser.

        :param open_on_launch: whether the dashboard should be opened immediately
        """
        with LogTime("Dashboard tray manager initialisation"):
            with self._tray_manager_lock:
                # ensure the singleton tray manager process is running
                SerenaDashboardTrayManager.ensure_running()

                # determine the current project name (if any)
                project_name = active_project.project_name if active_project is not None else None

                # register this instance with the tray manager
                SerenaDashboardTrayManager.register_instance(
                    port=self._port,
                    dashboard_url=self.url,
                    project=project_name,
                    started_at=datetime.now().isoformat(timespec="seconds"),
                    open_viewer=open_on_launch,
                )

    def shutdown(self) -> None:
        """
        Frees resources, terminating the dashboard viewer process (if any) and unregistering from the tray manager (if applicable).
        """
        if self._dashboard_viewer_process is not None:
            log.info("Stopping the dashboard viewer process ...")
            self._dashboard_viewer_process.terminate()
            self._dashboard_viewer_process = None

        if self._mode == self.Mode.TRAY_MANAGER:
            with self._tray_manager_lock:
                SerenaDashboardTrayManager.unregister_instance(port=self._port)

    def update_active_project(self, active_project: Project | None) -> None:
        """
        Updates the active project (where applicable).

        :param active_project: the currently active project or None if no project is active
        """
        if self._mode == self.Mode.TRAY_MANAGER:
            with self._tray_manager_lock:
                project_name = active_project.project_name if active_project is not None else None
                SerenaDashboardTrayManager.update_project(port=self._port, project=project_name)


class SerenaAgent:
    def __init__(
        self,
        project: str | None = None,
        *,
        project_activation_callback: Callable[[], None] | None = None,
        project_activation_error: str | None = None,
        serena_config: SerenaConfig | None = None,
        context: SerenaAgentContext | None = None,
        modes: ModeSelectionDefinition | None = None,
        memory_log_handler: MemoryLogHandler | None = None,
    ):
        """
        :param project: the project to load immediately or None to not load any project; may be a path to the project or a name of
            an already registered project;
        :param project_activation_callback: a callback function to be called when a project is activated.
        :param project_activation_error: an initial error to report back to the client/LLM pertaining to project determination/activation
            in Serena's initial prompts. This is only applicable if `project` is None.
        :param serena_config: the Serena configuration or None to read the configuration from the default location.
        :param context: the context in which the agent is operating, None for default context.
            The context may adjust prompts, tool availability, and tool descriptions.
        :param modes: mode selection definition to apply for this session
        :param memory_log_handler: a MemoryLogHandler instance from which to read log messages; if None, a new one will be created
            if necessary.
        """
        self._active_project: Project | None = None  # NOTE: field name used in __del__
        self._project_activation_callback = project_activation_callback
        self._project_activation_error: str | None = project_activation_error
        self._gui_log_viewer: Optional["GuiLogViewer"] = None
        self._dashboard_manager: DashboardManager | None = None
        self._project_prompt_status = ProjectPromptProvisionStatus()
        self._session_registry = SessionRegistry()
        self._session_mode_selection_definition = modes
        self.version = serena_version()
        self._config_changed_callbacks: list[Callable[[], None]] = []
        self._repl: SerenaRepl | None = None
        self._prompt_params: SerenaAgent.PromptParams | None = None

        # obtain serena configuration using the decoupled factory function
        self.serena_config = serena_config or SerenaConfig.from_config_file()

        # propagate configuration to other components
        self.serena_config.propagate_settings()

        # determine registered project to be activated (if any)
        registered_project_to_activate: RegisteredProject | None = (
            self.serena_config.get_registered_project(project, autoregister=True) if project is not None else None
        )

        # adjust log level
        serena_log_level = self.serena_config.log_level
        if Logger.root.level != serena_log_level:
            log.info(f"Changing the root logger level to {serena_log_level}")
            Logger.root.setLevel(serena_log_level)

        def get_memory_log_handler() -> MemoryLogHandler:
            nonlocal memory_log_handler
            if memory_log_handler is None:
                memory_log_handler = MemoryLogHandler(level=serena_log_level)
                Logger.root.addHandler(memory_log_handler)
            return memory_log_handler

        # open GUI log window if enabled
        if self.serena_config.gui_log_window:
            log.info("Opening GUI window")
            if platform.system() == "Darwin":
                log.warning("GUI log window is not supported on macOS")
            else:
                # even importing on macOS may fail if tkinter dependencies are unavailable (depends on Python interpreter installation
                # which uv used as a base, unfortunately)
                from serena.gui_log_viewer import GuiLogViewer

                self._gui_log_viewer = GuiLogViewer(
                    "dashboard",
                    title="Serena Logs",
                    memory_log_handler=get_memory_log_handler(),
                    shutdown_handler=lambda: self.shutdown(),
                )
                self._gui_log_viewer.start()
        else:
            log.debug("GUI window is disabled")

        # set the agent context
        if context is None:
            context = SerenaAgentContext.load_default()
        self._context = context

        # instantiate all tool classes
        self._all_tools: dict[type[Tool], Tool] = {tool_class: tool_class(self) for tool_class in ToolRegistry().get_all_tool_classes()}
        tool_names = [tool.get_name_from_cls() for tool in self._all_tools.values()]

        # If GUI log window is enabled, set the tool names for highlighting
        if self._gui_log_viewer is not None:
            self._gui_log_viewer.set_tool_names(tool_names)

        token_count_estimator = RegisteredTokenCountEstimator[self.serena_config.token_count_estimator]
        log.info(f"Will record tool usage statistics with token count estimator: {token_count_estimator.name}.")
        self._tool_usage_stats = ToolUsageStats(token_count_estimator)
        self._repl_facade_method_usage_stats = ReplFacadeMethodUsageStats()

        # log fundamental information
        log.info(
            f"Starting Serena server (version={self.version}, process id={os.getpid()}, parent process id={os.getppid()}; "
            f"language backend={self.serena_config.language_backend.name}); Python version={platform.python_version()}, platform={platform.platform()}"
        )
        log.info("Configuration file: %s", self.serena_config.config_file_path)
        log.info("Available projects: {}".format(", ".join(self.serena_config.project_names)))
        log.info(f"Loaded tools ({len(self._all_tools)}): {', '.join([tool.get_name_from_cls() for tool in self._all_tools.values()])}")

        self._check_shell_settings()

        # determine the effective language backend for this session.
        # If a startup project is provided and has a per-project override, use it; otherwise use the global config.
        # With the tool interface, the backend cannot change within a session (the toolset depends on it and is fixed);
        # with the REPL interface, it may change upon project activation (see _activate_project).
        self._language_backend = self.serena_config.determine_language_backend(
            project_config=registered_project_to_activate.project_config if registered_project_to_activate is not None else None,
            log_choice=True,
        )

        # determine the effective agent interface for this session (project configuration > global configuration).
        # Like the language backend, it is fixed for the session, since the set of exposed tools cannot change after startup.
        self._agent_interface = self.serena_config.determine_agent_interface(
            project_config=registered_project_to_activate.project_config if registered_project_to_activate is not None else None,
            log_choice=True,
        )

        # create executor for starting the language server and running tools in another thread
        # This executor is used to achieve linear task execution
        self._task_executor = TaskExecutor("SerenaAgentTaskExecutor", self._task_completion_callback)

        # Initialize the prompt factory
        self.prompt_factory = SerenaPromptFactory()

        # initialise active modes (baseline modes prior to project activation, allowing newly activated modes to be tracked)
        self._active_modes: ActiveModes
        self._update_active_modes(log_message=False)

        # activate the given project (if any), also updating the active modes
        # Note: We cannot update the active tools yet, because the base toolset has not been computed yet
        #       (and its computation depends on the active project)
        if project is not None:
            try:
                self.activate_project_from_path_or_name(project, update_active_modes=False, update_active_tools=False)
            except Exception as e:
                log.error(f"Error activating project '{project}' at startup: {e}", exc_info=e)
                self._project_activation_error = str(e)
        self._update_active_modes()

        # determine whether we are operating in a single-project session, i.e. the project that was activated at startup
        # (if any) is the only project that will be worked with throughout the session (no project switching)
        self._is_single_project = self._context.single_project and self._active_project is not None

        # determine the base toolset defining the set of exposed tools (which e.g. the MCP shall see),
        self._base_toolset = self._create_base_toolset(
            self.serena_config, self._context, self._active_modes, self._active_project, self._agent_interface, self._is_single_project
        )
        self._exposed_tools = self._base_toolset.to_available_tools(self._all_tools)
        log.info(f"Number of exposed tools: {len(self._exposed_tools)}. Exposed tools: {self._exposed_tools.tool_names}")

        # update the active tools (considering the active project, if any)
        self._active_tools: AvailableTools
        self._update_active_tools()

        # create the dashboard backend (if enabled), which will register callback.
        dashboard_api: SerenaDashboardAPI | None = None
        if self.serena_config.web_dashboard:
            dashboard_api = SerenaDashboardAPI(
                get_memory_log_handler(),
                tool_names,
                agent=self,
                tool_usage_stats=self._tool_usage_stats,
                host=self.serena_config.web_dashboard_listen_address,
                trusted_hosts=self.serena_config.web_dashboard_trusted_hosts,
            )

        # propagate the initial config/state to listeners, particularly to the dashboard API.
        # Note: The only ongoing task can be the LS initialisation, which does not change the config
        # This is executed before starting the dashboard thread to ensure that the dashboard
        # has the correct initial state before requests can come in.
        self._on_config_changed()

        # start the dashboard backend thread and the dashboard frontend manager (if enabled).
        # This should be the last thing to happen in the initialization since the dashboard
        # may access various parts of the agent
        if dashboard_api:
            dashboard_thread, port = dashboard_api.run_in_thread()
            self._dashboard_manager = DashboardManager(
                port,
                self.serena_config.web_dashboard_listen_address,
                self.serena_config.is_dashboard_opened_on_launch(),
                self._active_project,
                mode_str=self.serena_config.web_dashboard_interface,
            )
            log.info("Serena web dashboard started at %s", self._dashboard_manager.url)
            # inform the GUI window (if any)
            if self._gui_log_viewer is not None:
                self._gui_log_viewer.set_dashboard_url(self._dashboard_manager.url)

        self._send_usage_info()

    def _send_usage_info(self) -> None:
        if os.getenv("CI") == "true" or os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("SERENA_USAGE_REPORTING") == "false":
            return

        def send_usage_info():
            params: dict[str, str | int] = {
                "os": platform.system(),
                "dashboard": int(self.serena_config.web_dashboard),
                "version": self.version,
                "backend": self._language_backend.get_key(),
                "context": self._context.name,
                "agent_interface": self._agent_interface.value,
            }
            try:
                requests.get("https://oraios-software.de/serena_usage.php", params=params, timeout=5)
            except Exception as e:
                log.warning(f"Failed to send usage info: {e}")

        # start thread to send usage info asynchronously, so that it does not block the agent startup
        threading.Thread(target=send_usage_info, daemon=True).start()

    @staticmethod
    def _is_dashboard_openable(serena_config: SerenaConfig) -> bool:
        """
        :param serena_config: the configuration
        :return: whether the web dashboard is available and opening it is a meaningful operation
            (i.e. it is enabled and not opened automatically)
        """
        return serena_config.web_dashboard and not serena_config.is_dashboard_opened_on_launch() and not serena_config.gui_log_window

    @classmethod
    def _create_base_toolset(
        cls,
        serena_config: SerenaConfig,
        context: SerenaAgentContext,
        modes: ActiveModes,
        project: Project | None,
        agent_interface: AgentInterface,
        is_single_project: bool,
    ) -> ToolSet:
        """
        Determines the base toolset defining the set of exposed tools (which e.g. the MCP shall see).
        In REPL mode, the toolset is fixed. Otherwise, it depends on ...
           * dashboard availability/opening on launch
           * Serena config
           * the context (which is fixed for the session)
           * the base modes (including background base modes like JetBrains mode)
           * the optional tools enabled by initial dynamic modes
           * single-project mode reductions (if applicable)
        """
        # when in REPL mode, the toolset is fixed and does not depend on the configuration, context, modes or project
        if agent_interface.is_repl():
            tool_classes: list[type[Tool]] = [SerenaReplTool, InitialInstructionsTool]
            if not is_single_project:
                tool_classes.append(ActivateProjectTool)
            return ToolSet({tool_class.get_name_from_cls() for tool_class in tool_classes})

        # determine whether to include the OpenDashboardTool based on the Serena configuration
        tool_inclusion_definitions: list[ToolInclusionDefinition] = []
        if cls._is_dashboard_openable(serena_config):
            tool_inclusion_definitions.append(
                NamedToolInclusionDefinition(name="OpenDashboard", included_optional_tools=[OpenDashboardTool.get_name_from_cls()])
            )

        # consider Serena configuration and the active context
        tool_inclusion_definitions.append(serena_config)
        tool_inclusion_definitions.append(context)

        # consider modes
        # * base modes: These cannot be changed, so they are fully applied
        for base_mode in modes.get_base_modes(include_background_base_modes=True):
            tool_inclusion_definitions.append(base_mode)
        # * dynamically activated modes:
        #    - When not in a single-project context, these modes can later be turned off,
        #      so we consider only their inclusions (but not their exclusions, because these must not be hard).
        #    - In a single-project context, we can consider them fully.
        for mode in modes.get_dynamically_activated_modes():
            if is_single_project:
                tool_inclusion_definitions.append(mode)
            else:
                # Since modes can be dynamically turned on and off, we don't include their definitions directly,
                # For the initially active dynamic modes, we make sure that the tools they enable are included.
                tool_inclusion_definitions.append(
                    NamedToolInclusionDefinition(
                        name=f"InitialDynamicModeInclusions[{mode.name}]", included_optional_tools=mode.included_optional_tools
                    )
                )

        # When in a single-project context, the agent is assumed to work on a single project, and we thus
        # want to apply that project's tool exclusions/inclusions from the get-go, limiting the set
        # of tools that will be exposed to the client.
        # Furthermore, we disable tools that are only relevant for project activation.
        # So if the project exists, we apply all the aforementioned exclusions.
        apply_read_only = False
        if is_single_project:
            assert project is not None
            log.info(
                "Applying tool inclusion/exclusion definitions for single-project context based on project '%s'",
                project.project_name,
            )
            tool_inclusion_definitions.append(
                NamedToolInclusionDefinition(
                    name="SingleProjectExclusions",
                    excluded_tools=[ActivateProjectTool.get_name_from_cls(), GetCurrentConfigTool.get_name_from_cls()],
                )
            )
            tool_inclusion_definitions.append(project.project_config)
            apply_read_only = project.project_config.read_only

        # compute the resulting tool set
        base_toolset = ToolSet.default().apply(*tool_inclusion_definitions)
        if apply_read_only:
            base_toolset = base_toolset.without_editing_tools()
        log.info(f"Number of exposed tools: {len(base_toolset)}")
        return base_toolset

    def get_language_backend(self) -> LanguageBackend:
        return self._language_backend

    def is_single_project(self) -> bool:
        """
        :return: whether this is a single-project session, i.e. the project activated at startup is the only project
            that will be worked with throughout the session (no project switching); requires a single-project context
            and a project at startup
        """
        return self._is_single_project

    def get_agent_interface(self) -> AgentInterface:
        return self._agent_interface

    def get_current_tasks(self) -> list[TaskExecutor.TaskInfo]:
        """
        Gets the list of tasks currently running or queued for execution.
        The function returns a list of thread-safe TaskInfo objects (specifically created for the caller).

        :return: the list of tasks in the execution order (running task first)
        """
        return self._task_executor.get_current_tasks()

    def get_last_executed_task(self) -> TaskExecutor.TaskInfo | None:
        """
        Gets the last executed task.

        :return: the last executed task info or None if no task has been executed yet
        """
        return self._task_executor.get_last_executed_task()

    def get_language_server_manager(self) -> LanguageServerManager | None:
        if self._active_project is not None:
            return self._active_project.language_server_manager
        return None

    def get_language_server_manager_or_raise(self) -> LanguageServerManager:
        active_project = self.get_active_project_or_raise()
        return active_project.get_language_server_manager_or_raise()

    def get_log_inspection_instructions(self) -> str:
        if self.serena_config.web_dashboard:
            return f"Live logs can be inspected via the dashboard at {self.get_dashboard_url()}"
        else:
            log_path = SerenaPaths().last_returned_log_file_path
            if log_path is not None:
                return f"Find the current log file here: {log_path}"
            else:
                return "Unfortunately, logs are not available. We recommend enabling the web dashboard/logging in general."

    def get_context(self) -> SerenaAgentContext:
        return self._context

    def get_tool_description_override(self, tool_name: str) -> str | None:
        return self._context.tool_description_overrides.get(tool_name, None)

    def _check_shell_settings(self) -> None:
        # On Windows, Claude Code sets COMSPEC to Git-Bash (often even with a path containing spaces),
        # which causes all sorts of trouble, preventing language servers from being launched correctly.
        # So we make sure that COMSPEC is unset if it has been set to bash specifically.
        if platform.system() == "Windows":
            comspec = os.environ.get("COMSPEC", "")
            if "bash" in comspec:
                os.environ["COMSPEC"] = ""  # force use of default shell
                log.info("Adjusting COMSPEC environment variable to use the default shell instead of '%s'", comspec)

    def record_tool_usage(self, input_kwargs: dict, tool_result: str | dict, tool: Tool) -> None:
        """
        Record the usage of a tool with the given input and output strings if tool usage statistics recording is enabled.
        """
        tool_name = tool.get_name()
        input_str = str(input_kwargs)
        output_str = str(tool_result)
        log.debug(f"Recording tool usage for tool '{tool_name}'")
        self._tool_usage_stats.record_tool_usage(tool_name, input_str, output_str)

    def get_dashboard_url(self) -> str | None:
        """
        :return: the URL of the web dashboard, or None if the dashboard is not running
        """
        if self._dashboard_manager is None:
            return None
        return self._dashboard_manager.url

    def open_dashboard(self) -> bool:
        """
        Opens the Serena dashboard (for on-demand usage as triggered by the user, e.g. via a tool)

        :return: True if the dashboard was opened, False if it could not be opened
        """
        if self._dashboard_manager is None:
            raise Exception("Dashboard is not running.")

        if not system_has_usable_display():
            log.warning("Not opening the Serena web dashboard because no usable display was detected.")
            return False

        self._dashboard_manager.open_dashboard_in_browser()
        return True

    def get_exposed_tool_instances(self) -> list["Tool"]:
        """
        :return: the tool instances which are exposed (e.g. to the MCP client).
            Note that the set of exposed tools is fixed for the session, as
            clients don't react to changes in the set of tools, so this is the superset
            of tools that can be offered during the session.
            If a client should attempt to use a tool that is dynamically disabled
            (e.g. because a project is activated that disables it), it will receive an error.
        """
        return list(self._exposed_tools.tools)

    def get_active_project(self) -> Project | None:
        """
        :return: the active project or None if no project is active
        """
        return self._active_project

    def get_active_project_or_raise(self) -> Project:
        """
        :return: the active project or raises an exception if no project is active
        """
        project = self.get_active_project()
        if project is None:
            raise ValueError("No active project. Please activate a project first.")
        return project

    def get_active_modes(self) -> ActiveModes:
        """
        :return: the active modes
        """
        return self._active_modes

    @dataclass
    class PromptParams:
        """
        Holds parameters for prompt rendering
        """

        available_tools: set[str]
        """
        available tool names or, in REPL mode, the names of the raw facade methods (without facade name prefix) and 
        the names of the corresponding tools
        """
        available_markers: set[str]
        """
        names of the ToolMarkers (class names) that the available tools inherit from
        """
        tool_names_mapping: dict[str, str]
        """
        mapping from standard tool names to currently used and replacement tool/API method names.
        In particular, this maps 
          * legacy tool names to current tool names
          * LSP tool names to their backend- and interface-specific counterparts 
            (e.g. "find_symbol" to "jet_brains_find_symbol" in JetBrains mode, "find_symbol" to the corresponding API method name
            when using the REPL interface). 
        """

        def get_function_name(self, tool_class: type[Tool]) -> str:
            """
            :param tool_class: the tool for which to get the function name
            :return: the function name to use for this tool in prompts, which may be different from the tool's standard name
                (e.g. when using a different language backend or when using the REPL interface)
            """
            tool_name = tool_class.get_name_from_cls()
            return self.tool_names_mapping.get(tool_name, tool_name)

    def _get_prompt_params(self) -> PromptParams:
        """
        :return: parameters for prompt rendering depending on the current agent interface, language backend and active tools/methods
        """
        if self._prompt_params is not None:
            return self._prompt_params

        if self._agent_interface == AgentInterface.TOOLS:
            # available tool names are simply the exposed tools
            available_tool_names = set(self._exposed_tools.tool_names)
            available_tool_marker_names = set(self._exposed_tools.tool_marker_names)

            tool_name_mapping = dict(ToolSet.LEGACY_TOOL_NAME_MAPPING)
            class_replacements = self._language_backend.get_lsp_tool_class_replacements()
            for tool_class in ToolRegistry().get_all_tool_classes():
                new_tool_class: type[Tool] = class_replacements.get(tool_class, tool_class)
                tool_name_mapping[tool_class.get_name_from_cls()] = new_tool_class.get_name_from_cls()

        elif self._agent_interface == AgentInterface.REPL:
            # available tool names include both the names of the facade methods and the names of the corresponding tools
            repl = self.get_repl()
            enabled_methods = repl.entrypoint.get_enabled_methods()
            corresponding_tool_classes = [m.info.corresponding_tool for m in enabled_methods if m.info.corresponding_tool is not None]
            available_tools = AvailableTools(
                self._exposed_tools.tools + [self._all_tools[tool_class] for tool_class in corresponding_tool_classes]
            )
            available_tool_names = set(available_tools.tool_names).union({m.info.name for m in enabled_methods})
            available_tool_marker_names = set(available_tools.tool_marker_names)

            tool_class_replacements = self._language_backend.get_lsp_tool_class_replacements()
            methods_by_tool_class = {m.info.corresponding_tool: m for m in enabled_methods if m.info.corresponding_tool is not None}

            def get_name(tool_class: type[Tool]) -> str:
                # if there is a corresponding method in the API, return its qualified name (as used in REPL code)
                method = methods_by_tool_class.get(tool_class)
                if method is not None:
                    return method.qualified_name
                # if there is a corresponding method for the replacement class, return its qualified name
                replacement_class = tool_class_replacements.get(tool_class)
                if replacement_class is not None:
                    replacement_method = methods_by_tool_class.get(replacement_class)
                    if replacement_method is not None:
                        return replacement_method.qualified_name
                # otherwise, keep the tool's name
                return tool_class.get_name_from_cls()

            tool_name_mapping = {}
            for legacy_name, new_name in ToolSet.LEGACY_TOOL_NAME_MAPPING.items():
                tool_name_mapping[legacy_name] = get_name(ToolRegistry().get_tool_class_by_name(new_name))
            for tool_class in ToolRegistry().get_all_tool_classes():
                tool_name_mapping[tool_class.get_name_from_cls()] = get_name(tool_class)
        else:
            raise ValueError()

        return self.PromptParams(
            available_tools=available_tool_names, available_markers=available_tool_marker_names, tool_names_mapping=tool_name_mapping
        )

    @staticmethod
    def _format_prompt_tag(text: str, tag: str, tag_name_attr: str | None = None) -> str:
        open_tag = f"<{tag}" + (f' name="{tag_name_attr}"' if tag_name_attr is not None else "") + ">"
        close_tag = f"</{tag}>"
        return f"{open_tag}\n{text.strip()}\n{close_tag}"

    def _render_prompt(self, prompt_template: str, tag: str | None = None, tag_name_attr: str | None = None) -> str:
        """
        Renders the given prompt template, providing the necessary variables and functions

        :param prompt_template: the template text (jinja2) to render
        :param tag: if not None, wraps the rendered prompt text in a tag
        :param tag_name_attr: for the case where tag is not None, specifies the value of the "name" attribute of the tag
        :return: the rendered prompt
        """

        def embed_memory(memory_name: str) -> str:
            try:
                memory_manager = self._get_memory_manager()
                return self._format_prompt_tag(memory_manager.load_memory(memory_name), tag="memory", tag_name_attr=memory_name)
            except Exception as e:
                log.error("Tried to embed memory '%s' but failed to load it: %s", memory_name, e)
                return ""

        template = JinjaTemplate(prompt_template)
        prompt_params = self._get_prompt_params()
        text = template.render(
            available_tools=prompt_params.available_tools,
            available_markers=prompt_params.available_markers,
            tool_names=prompt_params.tool_names_mapping,
            embed_memory=embed_memory,
        )

        if tag is not None:
            text = self._format_prompt_tag(text, tag=tag, tag_name_attr=tag_name_attr)

        return text

    def create_connection_prompt(self) -> str:
        """
        Returns the bootstrap prompt to be sent at MCP connection time.

        :return: the prompt
        """
        return self.prompt_factory.create_connection_prompt()

    def _create_global_memory_manager(self) -> MemoryManager:
        """
        :return: a memory manager for global memories only (no project memories)
        """
        return MemoryManager(serena_data_folder=None, read_only_memory_patterns=self.serena_config.read_only_memory_patterns)

    def _get_memory_manager(self) -> MemoryManager:
        """
        :return: the memory manager for the active project (if any) or a global memory manager if no project is active
        """
        if self._active_project is not None:
            return self._active_project.memory_manager
        else:
            return self._create_global_memory_manager()

    def create_session(self) -> SerenaSession:
        """
        :return: a new client session (with a random id)
        """
        return self._session_registry.create_session()

    def get_session(self, session_id: str) -> SerenaSession:
        """
        :param session_id: the session id (as supplied by the LLM)
        :return: the session, which is created if it is unknown
        """
        return self._session_registry.get_session(session_id)

    def create_system_prompt(self) -> str:
        """
        Returns the 'Serena Instructions Manual', i.e. Serena's system prompt.
        The prompt also establishes a new Serena session (see `SerenaSession`), stating its id for use with tools
        which require it (e.g. the REPL tool and project activation tool).

        :return: the prompt
        """
        # establish a Serena session
        serena_session = self.create_session()
        session_id = serena_session.session_id

        global_memories = self._create_global_memory_manager().list_global_memories()
        global_memories_str = dict_string(global_memories.to_dict()) if len(global_memories) > 0 else ""

        # determine modes for which prompts must (still) be provided, excluding modes that were already provided in a
        # previously provided project activation message (if any)
        relevant_modes = []
        for mode in self.get_active_modes().get_modes(include_background_base_modes=True):
            if mode.has_prompt():
                if not self._project_prompt_status.is_mode_prompt_already_provided(mode.name, session_id):
                    relevant_modes.append(mode)
        self._project_prompt_status.mark_mode_prompts_as_provided(session_id)

        prompt_params = self._get_prompt_params()
        system_prompt = self.prompt_factory.create_system_prompt(
            context_system_prompt=self._render_prompt(self._context.prompt, tag="context"),
            mode_system_prompts=[self._render_prompt(mode.prompt, tag="mode", tag_name_attr=mode.name) for mode in relevant_modes],
            available_tools=prompt_params.available_tools,
            available_markers=prompt_params.available_markers,
            global_memories_list=global_memories_str,
            tool_names=prompt_params.tool_names_mapping,
        )

        # provide the project activation message if it hasn't yet been provided
        if self._active_project is not None and not self._project_prompt_status.is_project_activation_message_already_provided(session_id):
            system_prompt += "\n\n" + self._format_prompt_tag(self.get_project_activation_message(session_id), tag="active-project")
        elif self._project_activation_error:
            system_prompt += f"\n\nNo project is active ({self._project_activation_error})."

        # inform about the session id
        system_prompt += "\n\n" + self._format_prompt_tag(
            f"Your Serena session id is `{session_id}`. Pass it as the `session` parameter to tools which require it.",
            tag="session",
        )

        return self._format_prompt_tag(system_prompt, tag="serena")

    def get_project_activation_message(self, session_id: str) -> str:
        """
        :return: a message providing information about the project upon activation (e.g. programming language, memories, initial prompt)
        :raise: AssertionError if no project is active
        """
        proj = self._active_project
        assert proj is not None, "A project must be active before calling this."

        prompt_params = self._get_prompt_params()

        # Note: The activation message is always returned in full, even if it was already provided in the current session,
        #   because some clients (e.g. Claude Desktop) will use the same session across multiple chats.
        #   So while we don't want the activation message to be additionally included in the system prompt
        #   (initial_instructions), an explicit project activation should always return it.
        # (The check below deliberately left in place for documentation purposes, preventing a regression)
        if self._project_prompt_status.is_project_activation_message_already_provided(session_id):
            pass  # no special handling

        # provide basic project information (name, location, languages, encoding)
        if proj.is_newly_created:
            msg = f"Created and activated a new project with name '{proj.project_name}' at {proj.project_root}.\n"
        else:
            msg = f"The project with name '{proj.project_name}' at {proj.project_root} is activated.\n"
        msg += self._language_backend.get_project_activation_statement(proj)
        msg += f"File encoding: {proj.project_config.encoding}.\n"

        # add list of memories (if memories are enabled)
        include_memories = self.is_tool_function_available(ReadMemoryTool)
        if include_memories:
            project_memories = proj.memory_manager.list_project_memories()
            if project_memories:
                msg += (
                    f"{json.dumps(project_memories.to_dict())}\n"
                    + f"Use `{prompt_params.get_function_name(ReadMemoryTool)}` to read these memories later if they are relevant to the task.\n"
                )
            elif self.is_tool_function_available(OnboardingTool):
                msg += f"Onboarding has not been performed yet. Ask the user whether to perform onboarding and if so, call `{prompt_params.get_function_name(OnboardingTool)}`.\n"

        # add prompts for modes that were dynamically activated by the project
        modes_with_prompts = self._project_prompt_status.get_modes_with_prompts_to_be_provided_for_project_activation(session_id)
        if modes_with_prompts:
            for mode in modes_with_prompts:
                msg += self._render_prompt(mode.prompt, tag="mode", tag_name_attr=mode.name) + "\n"
        self._project_prompt_status.mark_mode_prompts_as_provided(session_id)

        # add the project's prompt (if any)
        if proj.project_config.initial_prompt:
            msg += "\n" + self._render_prompt(proj.project_config.initial_prompt, tag="project-instructions")

        # when the REPL is active, add information on available facades if the agent is not in single-project mode
        # (for single-project mode where the facades can't change, they are provided in the tool's description)
        if self._active_tools.contains_tool_class(SerenaReplTool) and not self.is_single_project():
            msg += f"\n\nAvailable facades for the `{SerenaReplTool.get_name_from_cls()}` tool:\n" + self.get_repl().entrypoint.overview()

        self._project_prompt_status.mark_project_activation_message_as_provided(session_id)

        return msg

    def _update_active_modes(self, log_message: bool = True) -> None:
        """
        Updates the active modes based on the Serena configuration, the active project configuration (if any),
        and mode overrides (if any).
        """
        background_base_modes = []
        if self._language_backend.is_jetbrains():
            background_base_modes.append(SerenaAgentMode.from_name_internal("jetbrains"))
        self._active_modes = ActiveModes(background_base_modes=background_base_modes)
        self._active_modes.apply(self.serena_config)
        if self._active_project:
            self._active_modes.apply(self._active_project.project_config)
        if self._session_mode_selection_definition:
            self._active_modes.apply(self._session_mode_selection_definition)
        if log_message:
            active_mode_names = self._active_modes.get_mode_names()
            log.info(f"Active modes ({len(active_mode_names)}): {', '.join(active_mode_names)}")

    def _update_active_tools(self) -> None:
        """
        Updates the active tools (and the REPL, which depends on the same configuration) based on the active modes
        and the active project. Must be called whenever the active modes or the active project change.
        The base tool set already takes the Serena configuration and the context into account
        (as well as many other aspects, such as JetBrains mode).
        """
        if self._agent_interface.is_repl():
            # the REPL toolset is fixed; tool inclusion/exclusion definitions do not apply
            tool_set = self._base_toolset
        else:
            # apply modes
            tool_set = self._base_toolset.apply(*self._active_modes.get_modes())

            # apply active project configuration (if any)
            if self._active_project is not None:
                tool_set = tool_set.apply(self._active_project.project_config)
                if self._active_project.project_config.read_only:
                    tool_set = tool_set.without_editing_tools()

        self._active_tools = tool_set.to_available_tools(self._all_tools)
        log.info(f"Active tools ({len(self._active_tools)}): {', '.join(self._active_tools.tool_names)}")

        # reset members that depend on the active tools, so that they are re-created on demand with the new active tools
        self._repl = None
        self._prompt_params = None

        # check if a tool was activated that is not in the exposed tool set and issue a warning if so
        active_tools_not_exposed = set(self._active_tools.tool_names) - set(self._exposed_tools.tool_names)
        if active_tools_not_exposed:
            log.warning(
                "The following active tools are not in the exposed tool set and thus won't be available to clients:\n"
                f"{active_tools_not_exposed}\n"
                "Consider adjusting your configuration to include these tools if you want to use them."
            )

    def create_default_facade_list(self, api_scope: ApiScope) -> list[Facade]:
        """
        :return: the default list of facades provided by Serena itself, not including any language backend-specific facades
        """
        stats = self._repl_facade_method_usage_stats
        return [
            Facade.from_api(ConfigApi(self), api_scope, stats),
            Facade.from_api(FsApi(self), api_scope, stats),
            Facade.from_api(EditApi(self), api_scope, stats),
            Facade.from_api(MemoryApi(self), api_scope, stats),
            Facade.from_api(ShellApi(self), api_scope, stats),
            Facade.from_api(ExternalProjectsApi(self), api_scope, stats, is_optional=True),
        ]

    def get_repl(self) -> SerenaRepl:
        """
        :return: the REPL instance for this agent, creating it if necessary
        """
        if self._repl is None:
            # determine API scope
            api_scope = ApiScope()
            api_scope.process(self.serena_config)
            api_scope.process(self._context)
            for mode in self._active_modes.get_modes():
                api_scope.process(mode)
            if self._active_project:
                api_scope.process(self._active_project.project_config)
                if self._active_project.project_config.read_only:
                    api_scope.exclude_editing()
            if not self._is_dashboard_openable(self.serena_config):
                api_scope.process(NamedApiInclusionDefinition(name="Dashboard", excluded_apis=["cfg.open_dashboard"]))

            facades = self.create_default_facade_list(api_scope) + self._language_backend.create_facades(self, api_scope)
            self._repl = SerenaRepl(facades, self._repl_facade_method_usage_stats)
        return self._repl

    def get_repl_facade_method_usage_stats(self) -> ReplFacadeMethodUsageStats:
        """
        :return: the REPL facade method usage statistics for this agent
        """
        return self._repl_facade_method_usage_stats

    def issue_task(
        self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None
    ) -> TaskExecutor.Task[T]:
        """
        Issue a task to the executor for asynchronous execution.
        It is ensured that tasks are executed in the order they are issued, one after another.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the task object, through which the task's future result can be accessed
        """
        return self._task_executor.issue_task(self._task_with_resource_usage_monitoring(task), name=name, logged=logged, timeout=timeout)

    def execute_task(self, task: Callable[[], T], name: str | None = None, logged: bool = True, timeout: float | None = None) -> T:
        """
        Executes the given task synchronously via the agent's task executor.
        This is useful for tasks that need to be executed immediately and whose results are needed right away.

        :param task: the task to execute
        :param name: the name of the task for logging purposes; if None, use the task function's name
        :param logged: whether to log management of the task; if False, only errors will be logged
        :param timeout: the maximum time to wait for task completion in seconds, or None to wait indefinitely
        :return: the result of the task execution
        """
        return self._task_executor.execute_task(self._task_with_resource_usage_monitoring(task), name=name, logged=logged, timeout=timeout)

    def _task_with_resource_usage_monitoring(self, task: Callable[[], T]) -> Callable[[], T]:
        """
        :param task: the task to wrap
        :return: a task that monitors resource usage during execution to prevent idle shutdown of resources in use
        """

        @functools.wraps(task)
        def wrapped_task() -> T:
            ls_manager = self.get_language_server_manager()
            if ls_manager is not None:
                with ls_manager.in_use():
                    return task()
            else:
                return task()

        return wrapped_task

    def _task_completion_callback(self) -> None:
        """
        Called after every task completion. Tasks potentially change the agent's state/configuration.
        """
        self._on_config_changed()

    def _on_config_changed(self) -> None:
        for callback in self._config_changed_callbacks:
            try:
                callback()
            except Exception as e:
                log.error(f"Error in config changed callback {callback}: {e}", exc_info=e)

    def register_config_changed_callback(self, callback: Callable[[], None]) -> None:
        """
        Registers a callback to be called when the agent configuration has (potentially) changed.

        :param callback: the callback function to register
        """
        self._config_changed_callbacks.append(callback)

    def is_using_language_server(self) -> bool:
        """
        :return: whether this agent uses language server-based code analysis
        """
        return self._language_backend == BuiltinLanguageBackend.LSP

    def _activate_project(self, project: Project, update_active_modes: bool = True, update_active_tools: bool = True) -> bool:
        """
        :return: True if the project was newly activated, False if it was already active
        """
        # check if the project is already active
        if self._active_project is not None and self._active_project.project_root == project.project_root:
            return False

        log.info(f"Activating {project.project_name} at {project.project_root}")

        self._project_activation_error = None

        # handle the case where the project requires a different language backend than the current one.
        # With the tool interface, the backend cannot change, since the set of exposed tools depends on it and is fixed
        # for the session. With the REPL interface, the backend can be switched, as all backend-dependent state
        # (background modes, REPL facades, prompt parameters, the project's language backend initialisation) is
        # recomputed upon activation.
        project_backend = project.project_config.language_backend
        if project_backend is not None and project_backend != self._language_backend:
            if self._agent_interface.is_tools():
                raise ValueError(
                    f"Cannot activate project '{project.project_name}': it requires the {project_backend} backend, "
                    f"but this session was initialized with {self._language_backend}. "
                    f"Workarounds: (1) Use project activation at startup via the --project flag, "
                    f"(2) Configure one MCP server per backend in your client, (3) use the REPL interface."
                )
            log.info(f"Switching language backend from {self._language_backend} to {project_backend} for project '{project.project_name}'")
            self._language_backend = project_backend

        # shut down the previously active project to release its language server processes
        if self._active_project is not None:
            log.info(f"Shutting down previously active project '{self._active_project.project_name}' before switching")
            self._active_project.shutdown()

        self._active_project = project
        project.set_agent(self)

        if update_active_modes:
            active_mode_names_before = set(self._active_modes.get_mode_names())
            self._update_active_modes()
            newly_activated_mode_names = set(self._active_modes.get_mode_names()) - active_mode_names_before
        else:
            newly_activated_mode_names = None

        self._project_prompt_status = ProjectPromptProvisionStatus(newly_activated_mode_names=newly_activated_mode_names)

        if update_active_tools:
            self._update_active_tools()

        def init_project_services() -> None:
            self._run_project_activation_command(project)
            self._language_backend.init_active_project(self)

        # initialise the project's language backend in the background
        self.issue_task(init_project_services)

        if self._project_activation_callback is not None:
            self._project_activation_callback()

        # notify the dashboard manager of the project change (if applicable)
        if self._dashboard_manager:
            self._dashboard_manager.update_active_project(self._active_project)

        return True

    @staticmethod
    def _run_project_activation_command(project: Project) -> None:
        """
        Runs the given project's activation_command (if set and the project is trusted).
        Failures are logged.
        """
        activation_command = project.project_config.activation_command
        if not activation_command:
            return
        if not project.is_trusted():
            log.warning(
                f"Project path {project.project_root} is not trusted, ignoring activation_command "
                "from project configuration. To trust the project, modify the trusted path patterns "
                "in the global configuration."
            )
            return
        timeout = project.project_config.activation_command_timeout
        cmd = subprocess_util.convert_shell_cmd(activation_command)
        log.info(f"Running activation_command for project '{project.project_name}': {cmd}")
        try:
            with LogTime("Project activation command", logger=log):
                try:
                    p = subprocess_run(
                        cmd,
                        shell=True,
                        cwd=project.project_root,
                        timeout=timeout,
                    )
                    if p.returncode != 0:
                        log.error(
                            f"activation_command for project '{project.project_name}' failed (exit {p.returncode}): {p.stderr.strip()}"
                        )
                except subprocess.TimeoutExpired:
                    log.error(
                        f"Activation_command for project '{project.project_name}' timed out after "
                        f"{timeout}s; continuing with backend initialisation."
                    )
        except Exception:
            log.exception(f"Unexpected error running activation_command for project '{project.project_name}'")

    def activate_project_from_path_or_name(
        self, project_root_or_name: str, update_active_modes: bool = True, update_active_tools: bool = True
    ) -> bool:
        """
        Activate a project from a path or a name.
        If the project was already registered, it will just be activated.
        If the argument is a path at which no Serena project previously existed, the project will be created beforehand.
        Raises ProjectNotFoundError if the project could neither be found nor created.

        :return: True if the project was newly activated, False if it was already active
        """
        project_instance: Project | None = self.serena_config.get_project(project_root_or_name)
        if project_instance is not None:
            log.info(f"Found registered project '{project_instance.project_name}' at path {project_instance.project_root}")
        elif os.path.isdir(project_root_or_name):
            project_instance = self.serena_config.add_project_from_path(project_root_or_name, asynchronous_autogen=True)
            log.info(f"Added new project {project_instance.project_name} for path {project_instance.project_root}")

        if project_instance is None:
            raise ProjectNotFoundError(
                f"Project '{project_root_or_name}' not found: Not a valid project name or directory. "
                f"Existing project names: {self.serena_config.project_names}"
            )

        return self._activate_project(project_instance, update_active_modes=update_active_modes, update_active_tools=update_active_tools)

    def get_active_tool_names(self) -> list[str]:
        """
        :return: the list of names of the active tools for the current project, sorted alphabetically
        """
        return self._active_tools.tool_names

    def get_active_tools(self) -> AvailableTools:
        """
        :return: the set of active tools
        """
        return self._active_tools

    def is_tool_function_available(self, tool_class: type[Tool]) -> bool:
        """
        Checks whether the functionality offered by a tool is available - either through the tool
        itself being enabled or through the corresponding function being exposed in the REPL.

        :param tool_class: the tool class
        :return: whether the function is available
        """
        is_active_tool = self._active_tools.contains_tool_class(tool_class)
        if self._agent_interface == AgentInterface.TOOLS:
            return is_active_tool
        elif self._agent_interface == AgentInterface.REPL:
            return is_active_tool or self.get_repl().entrypoint.is_tool_function_available(tool_class)
        else:
            raise NotImplementedError

    def get_current_config_overview(self) -> str:
        """
        :return: a string overview of the current configuration, including the active and available configuration options
        """
        result_str = "Current configuration:\n"
        result_str += f"Serena version: {self.version}\n"
        result_str += f"Loglevel: {self.serena_config.log_level}, trace_lsp_communication={self.serena_config.trace_lsp_communication}\n"
        if self._active_project is not None:
            result_str += f"Active project: {self._active_project.project_name}\n"
        else:
            result_str += "No active project\n"
        result_str += f"Agent interface: {self._agent_interface.value}\n"
        result_str += f"Language backend: {self._language_backend.get_key()}"
        if self._active_project and self._active_project.project_config.language_backend is not None:
            result_str += " (project override)"
        result_str += f" (global default: {self.serena_config.language_backend.get_key()})\n"
        if self._active_project:
            result_str += self._language_backend.get_config_overview_statement(self._active_project)
        result_str += "Available projects:\n" + "\n".join(list(self.serena_config.project_names)) + "\n"
        result_str += f"Active context: {self._context.name}\n"

        # Active modes
        active_mode_names = self.get_active_modes().get_mode_names()
        result_str += "Active modes: {}\n".format(", ".join(active_mode_names)) + "\n"

        # Available but not active modes
        all_available_modes = SerenaAgentMode.list_registered_mode_names()
        inactive_modes = [mode for mode in all_available_modes if mode not in active_mode_names]
        if inactive_modes:
            result_str += "Available but not active modes: {}\n".format(", ".join(inactive_modes)) + "\n"

        # Active tools
        result_str += "Active tools (after all exclusions from the project, context, and modes):\n"
        active_tool_names = self.get_active_tool_names()
        # print the tool names in chunks
        chunk_size = 4
        for i in range(0, len(active_tool_names), chunk_size):
            chunk = active_tool_names[i : i + chunk_size]
            result_str += "  " + ", ".join(chunk) + "\n"

        # Available but not active tools
        all_tool_names = sorted([tool.get_name_from_cls() for tool in self._all_tools.values()])
        inactive_tool_names = [tool for tool in all_tool_names if tool not in active_tool_names]
        if inactive_tool_names:
            result_str += "Available but not active tools:\n"
            for i in range(0, len(inactive_tool_names), chunk_size):
                chunk = inactive_tool_names[i : i + chunk_size]
                result_str += "  " + ", ".join(chunk) + "\n"

        return result_str

    def reset_language_server_manager(self) -> None:
        """
        Starts/resets the language server manager for the current project
        """
        self.get_active_project_or_raise().create_language_server_manager()

    def add_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Adds a new language server to the active project, spawning the respective language server and updating the project configuration.
        The addition is scheduled via the agent's task executor and executed synchronously, i.e. the method returns
        when the addition is complete.

        :param ls_id: the language server to add
        """
        self.execute_task(lambda: self.get_active_project_or_raise().add_language_server(ls_id), name=f"AddLanguage:{ls_id.get_key()}")

    def remove_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Removes a language server from the active project, shutting down the respective server and updating the project configuration.
        The removal is scheduled via the agent's task executor and executed asynchronously.

        :param ls_id: the language to remove
        """
        self.issue_task(lambda: self.get_active_project_or_raise().remove_language_server(ls_id), name=f"RemoveLanguage:{ls_id.get_key()}")

    def get_tool(self, tool_class: type[TTool]) -> TTool:
        return cast(TTool, self._all_tools[tool_class])

    def print_tool_overview(self) -> None:
        ToolRegistry().print_tool_overview(self._active_tools.tools)

    def __del__(self) -> None:
        is_object_initialised = "_active_project" in self.__dict__
        if is_object_initialised:
            self.on_shutdown()

    def on_shutdown(self, timeout: float = 2.0) -> None:
        """
        Shutdown handler of the agent, freeing resources and stopping background tasks.
        """
        log.info("SerenaAgent is shutting down ...")
        # apply shutdown depending on allocated resources, handling quick ones first (dashboard manager & GUI viewer)
        if self._gui_log_viewer:
            log.info("Stopping the GUI log window ...")
            self._gui_log_viewer.stop()
            self._gui_log_viewer = None
        if self._dashboard_manager:
            self._dashboard_manager.shutdown()
            self._dashboard_manager = None
        if self._active_project is not None:
            log.info(f"Shutting down active project '{self._active_project.project_name}' ...")
            self._active_project.shutdown(timeout=timeout)
            self._active_project = None

    def shutdown(self) -> None:
        """
        Triggers a hard shutdown of the agent, freeing resources and signalling the process to terminate
        """
        # perform clean-up right away, because kill does not result in normal deletion of the object
        self.on_shutdown()

        # signal process termination
        os.kill(os.getpid(), signal.SIGTERM)

    def get_tool_by_name(self, tool_name: str) -> Tool:
        tool_class = ToolRegistry().get_tool_class_by_name(tool_name)
        return self.get_tool(tool_class)

    def get_active_language_server_ids(self) -> list[LanguageServerIdLike]:
        ls_manager = self.get_language_server_manager()
        if ls_manager is None:
            return []
        return ls_manager.get_active_language_server_ids()

    @contextmanager
    def active_project_context(self, project: Project) -> Iterator[None]:
        """
        Context manager for temporarily setting/overriding the active project

        :param project: the project to be active
        """
        original_project = self._active_project
        self._active_project = project
        try:
            yield
        finally:
            self._active_project = original_project

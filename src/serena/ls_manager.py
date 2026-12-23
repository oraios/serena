# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os.path
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sensai.util.logging import LogTime

from serena.config.serena_config import LanguageServerFileSystemSyncStrategy, ProjectConfig, SerenaPaths
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerIdLike
from solidlsp.lsp_protocol_handler.lsp_types import DidChangeWatchedFilesParams, FileChangeType, FileEvent
from solidlsp.settings import SolidLSPSettings

if TYPE_CHECKING:
    from .project import Project

log = logging.getLogger(__name__)


class LanguageServerManagerInitialisationError(Exception):
    def __init__(self, message: str):
        super().__init__(message)


class LanguageServerFactory:
    def __init__(
        self,
        project_root: str,
        project_config: ProjectConfig,
        project_data_path: str,
        encoding: str,
        ignored_patterns: list[str],
        ls_timeout: float | None = None,
        ls_specific_settings: dict | None = None,
        trace_lsp_communication: bool = False,
        is_project_trusted: bool = True,
    ):
        self.project_root = project_root
        self.project_config = project_config
        self.project_data_path = project_data_path
        self.encoding = encoding
        self.ignored_patterns = ignored_patterns
        self.ls_timeout = ls_timeout
        self.ls_specific_settings = ls_specific_settings
        self.trace_lsp_communication = trace_lsp_communication
        self.is_project_trusted = is_project_trusted

    def create_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        ls_config = LanguageServerConfig(
            workspace_folders=self.project_config.ls_workspace_folders,
            additional_workspace_folders=self.project_config.ls_additional_workspace_folders,
            ls_id=ls_id,
            ignored_paths=self.ignored_patterns,
            trace_lsp_communication=self.trace_lsp_communication,
            encoding=self.encoding,
            is_project_trusted=self.is_project_trusted,
        )

        log.info(f"Creating language server instance for {self.project_root}, language={ls_id}.")
        return SolidLanguageServer.create(
            ls_config,
            self.project_root,
            timeout=self.ls_timeout,
            solidlsp_settings=SolidLSPSettings(
                solidlsp_dir=SerenaPaths().serena_user_home_dir,
                project_data_path=self.project_data_path,
                ls_specific_settings=self.ls_specific_settings or {},
            ),
        )


class LanguageServerManager:
    """
    Manages one or more language servers for a project.
    """

    _CACHE_SAVE_INTERVAL = 30.0
    """
    the minimum time, in seconds, between two cache saves triggered by tool calls (see `save_all_caches_if_due`)
    """

    _IDLE_CHECK_INTERVAL = 60.0
    """
    the time, in seconds, between two checks for language servers that have been idle for longer than the idle shutdown timeout
    """

    def __init__(
        self,
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer],
        language_server_factory: LanguageServerFactory,
        project: "Project",
        idle_shutdown_timeout: float | None = None,
    ) -> None:
        """
        :param language_servers: a mapping from language to language server; the servers are assumed to be already started.
            The first server in the iteration order is used as the default server.
            All servers are assumed to serve the same project root.
        :param language_server_factory: factory for language server creation; if None, dynamic (re)creation of language servers
            is not supported
        :param project: the project for which the language servers are managed
        :param idle_shutdown_timeout: the time, in seconds, after which a language server that has not been used is stopped
            (saving its cache); it is restarted when it is next used. No server is stopped while the servers are marked
            as in use (see `in_use`). If None, language servers are never stopped for being idle.
        """
        self._language_servers = language_servers
        self._language_server_factory = language_server_factory
        self._last_cache_save_time: float | None = None
        self._lock = threading.RLock()
        self._file_change_notifier = LanguageServerFileChangeNotifier(project, self)

        self._idle_shutdown_timeout = idle_shutdown_timeout
        self._last_usage_times: dict[LanguageServerIdLike, float] = {ls_id: time.monotonic() for ls_id in language_servers}
        self._num_uses_in_progress = 0
        self._stopped = threading.Event()

        if idle_shutdown_timeout is not None:
            threading.Thread(target=self._stop_idle_language_servers_periodically, name="LSIdleShutdown", daemon=True).start()

    @property
    def _default_language_server(self) -> SolidLanguageServer:
        if len(self._language_servers) == 0:
            raise ValueError("No language servers available in the manager")
        return next(iter(self._language_servers.values()))

    @staticmethod
    def from_languages(
        languages: list[LanguageServerIdLike],
        factory: LanguageServerFactory,
        project: "Project",
        idle_shutdown_timeout: float | None = None,
    ) -> "LanguageServerManager":
        """
        Creates a manager with language servers for the given languages using the given factory.
        The language servers are started in parallel threads.

        :param languages: the languages for which to spawn language servers
        :param factory: the factory for language server creation
        :param project: the project for which the language servers are created
        :param idle_shutdown_timeout: see the constructor
        :return: the instance
        """

        class StartLSThread(threading.Thread):
            def __init__(self, ls_id: LanguageServerIdLike):
                super().__init__(target=self._start_language_server, name="StartLS:" + ls_id.get_key())
                self.ls_id = ls_id
                self.language_server: SolidLanguageServer | None = None
                self.exception: Exception | None = None

            def _start_language_server(self) -> None:
                try:
                    with LogTime(f"Language server startup (ls_id={self.ls_id.get_key()})"):
                        self.language_server = factory.create_language_server(self.ls_id)
                        self.language_server.start()
                        if not self.language_server.is_running():
                            raise RuntimeError(f"Failed to start the language server {self.ls_id.get_key()}")
                except Exception as e:
                    log.error(f"Error starting language server {self.ls_id.get_key()}: {e}", exc_info=e)
                    self.exception = e

        # start language servers in parallel threads
        threads = []
        for language in languages:
            thread = StartLSThread(language)
            thread.start()
            threads.append(thread)

        # collect language servers and exceptions
        language_servers: dict[LanguageServerIdLike, SolidLanguageServer] = {}
        exceptions: dict[LanguageServerIdLike, Exception] = {}
        for thread in threads:
            thread.join()
            if thread.exception is not None:
                exceptions[thread.ls_id] = thread.exception
            elif thread.language_server is not None:
                language_servers[thread.ls_id] = thread.language_server

        # If any server failed to start up, raise an exception and stop all started language servers.
        # A server whose own thread raised has already stopped its own process, since
        # SolidLanguageServer.start() cleans up after itself on failure; only the servers that
        # started successfully (and are therefore absent from `exceptions`) still need stopping.
        # We intentionally fail fast here. The user's intention is to work with all the specified languages,
        # so if any of them is not available, it is better to make symbolic tool calls fail, bringing the issue to the
        # user's attention instead of silently continuing with a subset of the language servers and potentially
        # causing suboptimal agent behaviour.
        if exceptions:
            for ls in language_servers.values():
                ls.stop()
            failure_messages = "\n".join([f"{ls_id.get_key()}: {e}" for ls_id, e in exceptions.items()])
            raise LanguageServerManagerInitialisationError(f"Failed to start {len(exceptions)} language server(s):\n{failure_messages}")

        return LanguageServerManager(language_servers, factory, project, idle_shutdown_timeout=idle_shutdown_timeout)

    def _ensure_functional_ls(self, ls: SolidLanguageServer) -> SolidLanguageServer:
        with self._lock:
            if not ls.is_running():
                log.info(f"Language server for language {ls.ls_id} is not running; restarting ...")
                ls = self.restart_language_server(ls.ls_id)
            self._last_usage_times[ls.ls_id] = time.monotonic()
            return ls

    @contextmanager
    def in_use(self) -> Iterator[None]:
        """
        Marks the managed language servers as in use for the duration of the context, during which none of them
        is stopped for being idle (e.g. while a tool is being executed). The servers used within the context are
        considered last used when it ends.
        """
        with self._lock:
            self._num_uses_in_progress += 1
            start_time = time.monotonic()
        try:
            yield
        finally:
            with self._lock:
                self._num_uses_in_progress -= 1
                end_time = time.monotonic()
                for ls_id, last_usage_time in self._last_usage_times.items():
                    if last_usage_time >= start_time:
                        self._last_usage_times[ls_id] = end_time

    def _stop_idle_language_servers_periodically(self) -> None:
        assert self._idle_shutdown_timeout is not None
        while not self._stopped.wait(self._IDLE_CHECK_INTERVAL):
            with self._lock:
                if self._num_uses_in_progress > 0:
                    continue
                for ls_id, ls in self._language_servers.items():
                    if ls.is_running() and time.monotonic() - self._last_usage_times[ls_id] > self._idle_shutdown_timeout:
                        log.info(f"Language server for language {ls_id} has been idle for more than {self._idle_shutdown_timeout} s")
                        self._stop_language_server(ls, save_cache=True)

    def _get_suitable_language_server(self, relative_path: str) -> SolidLanguageServer | None:
        """:param relative_path: relative path to a file"""
        for candidate in self._language_servers.values():
            if not candidate.is_ignored_path(relative_path, ignore_unsupported_files=True):
                return candidate
        return None

    def get_language_server(self, relative_path: str) -> SolidLanguageServer:
        """:param relative_path: relative path to a file"""
        ls: SolidLanguageServer | None = None
        if len(self._language_servers) > 1:
            if os.path.isdir(relative_path):
                raise ValueError(f"Expected a file path, but got a directory: {relative_path}")
            ls = self._get_suitable_language_server(relative_path)
        if ls is None:
            ls = self._default_language_server
        return self._ensure_functional_ls(ls)

    def _create_and_start_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        if self._language_server_factory is None:
            raise ValueError(f"No language server factory available to create language server for {ls_id}")
        language_server = self._language_server_factory.create_language_server(ls_id)
        language_server.start()
        self._language_servers[ls_id] = language_server
        self._last_usage_times[ls_id] = time.monotonic()
        return language_server

    def restart_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Forces recreation and restart of the language server for the given language.
        The previous instance is stopped first, releasing any processes it left behind.

        :param ls_id: the language server identifier
        :return: the newly created language server
        """
        if ls_id not in self._language_servers:
            raise ValueError(f"No language server for language {ls_id.get_key()} present; cannot restart")

        # keep the cache entries of the replaced server, which the new server loads from disk
        self._language_servers[ls_id].save_cache()

        self._stop_language_server(self._language_servers[ls_id])

        return self._create_and_start_language_server(ls_id)

    def add_language_server(self, ls_id: LanguageServerIdLike) -> SolidLanguageServer:
        """
        Dynamically adds a new language server for the given language.

        :param ls_id: the language server to add
        :return: the newly created language server
        """
        if ls_id in self._language_servers:
            raise ValueError(f"Language server {ls_id.get_key()} already present")
        return self._create_and_start_language_server(ls_id)

    def remove_language_server(self, ls_id: LanguageServerIdLike, save_cache: bool = False) -> None:
        """
        Removes the language server for the given language, stopping it if it is running.

        :param ls_id: the language
        """
        if ls_id not in self._language_servers:
            raise ValueError(f"No language server for language {ls_id.get_key()} present; cannot remove")
        ls = self._language_servers.pop(ls_id)
        self._last_usage_times.pop(ls_id, None)
        self._stop_language_server(ls, save_cache=save_cache)

    def get_active_language_server_ids(self) -> list[LanguageServerIdLike]:
        """
        Returns the list of languages for which language servers are currently managed.

        :return: list of languages
        """
        return list(self._language_servers.keys())

    @staticmethod
    def _stop_language_server(ls: SolidLanguageServer, save_cache: bool = False, timeout: float = 2.0) -> None:
        if save_cache and ls.is_running():
            ls.save_cache()
        log.info(f"Stopping language server for language {ls.ls_id} ...")
        ls.stop(shutdown_timeout=timeout)

    def iter_language_servers(self) -> Iterator[SolidLanguageServer]:
        for ls in self._language_servers.values():
            yield self._ensure_functional_ls(ls)

    def iter_running_language_servers(self) -> Iterator[SolidLanguageServer]:
        """
        Iterates over the managed language servers that are currently running, without restarting any that are not.
        """
        for ls in list(self._language_servers.values()):
            if ls.is_running():
                yield ls

    def shutdown(self, save_cache: bool = False, timeout: float = 2.0) -> None:
        """
        Shuts down this manager, stopping all language servers and releasing their resources.
        The manager must not be used again after shutdown.

        :param save_cache: whether to save the cache before stopping
        :param timeout: timeout for shutdown of each language server
        """
        self._stopped.set()
        for ls in self._language_servers.values():
            self._stop_language_server(ls, save_cache=save_cache, timeout=timeout)
        # The file change notifier references this manager. Avoid keeping
        # large symbol caches alive until the cycle is collected.
        self._language_servers = {}

    def save_all_caches(self) -> None:
        """
        Saves the caches of all running language servers.
        """
        for ls in self.iter_running_language_servers():
            ls.save_cache()
        self._last_cache_save_time = time.monotonic()

    def save_all_caches_if_due(self) -> None:
        """
        Saves the caches of all managed language servers unless they were saved less than `_CACHE_SAVE_INTERVAL`
        seconds ago, such that frequent tool calls do not rewrite large caches every time.
        Changes not saved yet are saved when the language servers are stopped or restarted.
        """
        if self._last_cache_save_time is not None and time.monotonic() - self._last_cache_save_time < self._CACHE_SAVE_INTERVAL:
            return
        self.save_all_caches()

    def has_suitable_ls_for_file(self, relative_file_path: str) -> bool:
        return self._get_suitable_language_server(relative_file_path) is not None

    def sync_file_system_changes(self) -> int:
        """
        Polls the file system for changes to source files and notifies the language servers of any changes
        (particularly changes that happened outside of Serena's own file tools, which are not covered by
        the notifications sent by those tools/CodeEditor).

        :return: the number of individual file change events detected (0 if nothing changed).
        """
        with LogTime("File system synchronization", logger=log):
            return self._file_change_notifier.poll_and_notify()

    def send_project_file_events(self, events: list["LanguageServerFileChangeEvent"]) -> None:
        """
        Notifies managed language servers of the given events, which are assumed to have happened in the project.

        :param events: the file change events to send
        """
        self._file_change_notifier.notify_external_events(events)


@dataclass
class LanguageServerFileChangeEvent:
    """
    Represents a file-related event that occurred in the project and should be sent to the language servers.
    """

    relative_path: str
    """
    the relative path within the project that changed
    """
    change_type: FileChangeType


class LanguageServerFileChangeNotifier:
    """
    Detects changes to source files on disk and notifies language servers of those changes.
    """

    def __init__(self, project: "Project", language_server_manager: LanguageServerManager, initial_poll: bool = True) -> None:
        self._project = project
        self._language_server_manager = language_server_manager
        if project.ls_file_system_sync_strategy == LanguageServerFileSystemSyncStrategy.FULL:
            self._event_detector: LanguageServerFileChangeEventDetector = LanguageServerFileChangeEventDetectorFullTraversal(project)
        elif project.ls_file_system_sync_strategy == LanguageServerFileSystemSyncStrategy.NONE:
            self._event_detector = LanguageServerFileChangeEventDetectorNone()
        else:
            raise ValueError(f"Unsupported language-server file-system synchronization strategy: {project.ls_file_system_sync_strategy}")

        if initial_poll:
            # initialize change detection; full synchronization establishes its baseline on the first call
            with LogTime("Initialising file change notifier"):
                self.poll_and_notify()

    def poll_and_notify(self) -> int:
        """
        Detects source file that were changed, created or deleted on disk since the last call
        and notifies every language server of the respective events.

        This exists because Serena's own file and symbol tools notify the language server inline
        (via didOpen/didChange/didClose) when they edit a file, but edits made through any other
        channel (another editor, a second agent, a git checkout, a build step) are otherwise
        invisible to a warm language server, causing symbolic queries to answer from a stale index.

        :return: the number of change events sent (0 if nothing changed, if no language server is
            running yet, or while full synchronization establishes its baseline).
        """
        events = self._event_detector.detect_events()
        if not events:
            return 0
        else:
            self._notify(events)
            return len(events)

    def notify_external_events(self, events: list[LanguageServerFileChangeEvent]) -> None:
        """
        Notifies the language servers of any file changes that were explicitly reported externally, i.e. outside of the
        instance's own event detection.
        """
        self._event_detector.register_external_events(events)
        self._notify(events)

    def _notify(self, events: list[LanguageServerFileChangeEvent]) -> None:
        # create parameters for the didChangeWatchedFiles notification
        changes: list[FileEvent] = [
            {"uri": Path(self._project.project_root, e.relative_path).resolve().as_uri(), "type": e.change_type} for e in events
        ]
        params: DidChangeWatchedFilesParams = {"changes": changes}

        # determine paths of newly created files
        created_paths = [e.relative_path for e in events if e.change_type == FileChangeType.Created]

        # notify all language servers of the changes
        for ls in self._language_server_manager.iter_running_language_servers():
            # send the didChangeWatchedFiles notification to the language server
            try:
                ls.server.notify.did_change_watched_files(params)
            except Exception as e:
                log.error("Failed to notify language server of watched file changes", exc_info=e)

            # A didChangeWatchedFiles(Created) notification alone is not enough for every backend
            # (observed with pyright) to fold a brand-new file into its cross-file reference graph;
            # an open/close cycle forces the parse+bind that Serena's own file tools trigger via
            # SolidLanguageServer.open_file().
            relevant_created_paths = [
                rel_path for rel_path in created_paths if not ls.is_ignored_path(rel_path, ignore_unsupported_files=True)
            ]
            if relevant_created_paths:
                try:
                    ls.notify_files_created(relevant_created_paths)
                except Exception as e:
                    log.error("Failed to notify language server of newly created files", exc_info=e)
            for rel_path in relevant_created_paths:
                try:
                    with ls.open_file(rel_path):
                        pass
                except Exception as e:
                    log.error(f"Failed to refresh newly created file {rel_path!r} in language server", exc_info=e)


class LanguageServerFileChangeEventDetector(ABC):
    """Detects source-file changes made outside Serena."""

    @abstractmethod
    def detect_events(self) -> list[LanguageServerFileChangeEvent]:
        """
        Detects file changes since the previous call.

        :return: list of events
        """

    @abstractmethod
    def register_external_events(self, events: list[LanguageServerFileChangeEvent]) -> None:
        """
        Registers file changes that were reported externally, i.e. outside of the instance's own event detection,
        adapting the internal state of the detector accordingly.

        :param events: the file change events to register
        """


class LanguageServerFileChangeEventDetectorFullTraversal(LanguageServerFileChangeEventDetector):
    """
    Detects source file changes by comparing full file system snapshots.

    The snapshots contain exactly the files returned by the project's source file discovery.
    """

    def __init__(self, project: "Project") -> None:
        self._project = project
        self._last_seen_mtimes: dict[str, float] | None = None
        self._lock = threading.Lock()

    def detect_events(self) -> list[LanguageServerFileChangeEvent]:
        # gather the current source-file snapshot
        current: dict[str, float] = {}
        for source_file in self._project.gather_source_files():
            try:
                stat = source_file.dir_entry.stat()
                current[source_file.rel_path] = stat.st_mtime
            except OSError:
                continue

        # read, compare and replace snapshots under the lock only
        with self._lock:
            previous = self._last_seen_mtimes
            self._last_seen_mtimes = current

            if previous is None:
                return []

            events: list[LanguageServerFileChangeEvent] = []
            for rel_path, mtime in current.items():
                prev_mtime = previous.get(rel_path)
                if prev_mtime is None:
                    events.append(LanguageServerFileChangeEvent(rel_path, FileChangeType.Created))
                elif mtime > prev_mtime:
                    events.append(LanguageServerFileChangeEvent(rel_path, FileChangeType.Changed))
            events.extend(
                LanguageServerFileChangeEvent(rel_path, FileChangeType.Deleted) for rel_path in previous if rel_path not in current
            )

        return events

    def register_external_events(self, events: list[LanguageServerFileChangeEvent]) -> None:
        with self._lock:
            if self._last_seen_mtimes is None:
                return
            for event in events:
                try:
                    relative_path = self._project.normalise_relative_path(event.relative_path)
                    if event.change_type == FileChangeType.Created or event.change_type == FileChangeType.Changed:
                        if self._project.is_ignored_path(relative_path, ignore_non_source_files=True, is_file=True):
                            continue
                        stat = os.stat(os.path.join(self._project.project_root, relative_path))
                        self._last_seen_mtimes[relative_path] = stat.st_mtime
                    elif event.change_type == FileChangeType.Deleted:
                        self._last_seen_mtimes.pop(relative_path, None)
                except Exception as e:
                    log.warning(f"Failed to register external file change event for {event.relative_path}: {e}", exc_info=e)


class LanguageServerFileChangeEventDetectorNone(LanguageServerFileChangeEventDetector):
    """
    A dummy detector, which does not detect any changes and does not maintain any state.
    """

    def detect_events(self) -> list[LanguageServerFileChangeEvent]:
        return []

    def register_external_events(self, events: list[LanguageServerFileChangeEvent]) -> None:
        pass

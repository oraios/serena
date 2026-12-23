# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import pathspec
from sensai.util.logging import LogTime
from sensai.util.string import TextBuilder, ToStringMixin

from serena.config.serena_config import (
    ProjectConfig,
    ProjectConfigAutoGenerationMode,
    SerenaConfig,
)
from serena.language_backend import LanguageBackend
from serena.ls_manager import LanguageServerFactory, LanguageServerManager
from serena.memories.memory_manager import MemoryManager
from serena.util.file_proxy import FileCollection, FileProxy
from serena.util.file_system import GitignoreParser, ScanResult, dir_entry_from_path, match_path, walk_dir_entries
from serena.util.text_utils import MatchedConsecutiveLines, search_files
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerIdLike

if TYPE_CHECKING:
    from serena.agent import SerenaAgent

log = logging.getLogger(__name__)


def merge_ls_specific_settings(global_settings: dict, project_settings: dict) -> dict:
    """
    Merge project-level LS-specific settings on top of the global ones, language block by language block.

    The merge is per language and not per key: a project-level block for a language replaces the
    global block for that language entirely, so keys the project block omits silently fall back to
    the language server's own defaults. That is easy to misread as a small override, so any global
    key hidden this way is logged.

    :param global_settings: the ``ls_specific_settings`` from the global configuration
    :param project_settings: the ``ls_specific_settings`` from the project configuration
    :return: a new dict containing the merged settings
    """
    merged_settings = dict(global_settings)
    for ls_key, project_ls_settings in project_settings.items():
        global_ls_settings = global_settings.get(ls_key)
        if isinstance(global_ls_settings, dict) and isinstance(project_ls_settings, dict):
            hidden_keys = sorted(set(global_ls_settings) - set(project_ls_settings))
            if hidden_keys:
                log.warning(
                    f"Project-level settings for language server '{ls_key}' replace the global settings for the same "
                    f"language and hide: {', '.join(hidden_keys)}. Copy the global values into the project "
                    f"configuration to keep them."
                )
        merged_settings[ls_key] = project_ls_settings
    return merged_settings


class Project(ToStringMixin):
    def __init__(
        self,
        *,
        project_root: str,
        project_config: ProjectConfig,
        serena_config: SerenaConfig,
        is_newly_created: bool = False,
    ):
        """
        :param project_root: path to the project's root folder; it is assumed to be fully resolved
        :param project_config: the project's configuration
        :param serena_config: the global Serena configuration
        :param is_newly_created: whether the project was newly created
        """
        assert serena_config is not None
        self.project_root = project_root
        self.project_config = project_config
        self.serena_config = serena_config
        self._serena_data_folder = serena_config.get_project_serena_folder(self.project_root)
        log.info("Serena project data folder: %s", self._serena_data_folder)

        read_only_memory_patterns = serena_config.read_only_memory_patterns + project_config.read_only_memory_patterns
        ignored_memory_patterns = serena_config.ignored_memory_patterns + project_config.ignored_memory_patterns
        self.memory_manager = MemoryManager(
            self._serena_data_folder,
            read_only_memory_patterns=read_only_memory_patterns,
            ignored_memory_patterns=ignored_memory_patterns,
        )

        # resolve line ending (project -> global)
        self.line_ending = project_config.line_ending or serena_config.line_ending
        self.ls_file_system_sync_strategy = serena_config.determine_ls_file_system_sync_strategy(project_config)

        self.language_server_manager: LanguageServerManager | None = None
        self._language_server_manager_init_error: Exception | None = None
        self.is_newly_created = is_newly_created
        self._agent: Optional["SerenaAgent"] = None

        # create .gitignore file in the project's Serena data folder if not yet present
        serena_data_gitignore_path = os.path.join(self._serena_data_folder, ".gitignore")
        if not os.path.exists(serena_data_gitignore_path):
            os.makedirs(os.path.dirname(serena_data_gitignore_path), exist_ok=True)
            log.info(f"Creating .gitignore file in {serena_data_gitignore_path}")
            with open(serena_data_gitignore_path, "w", encoding="utf-8") as f:
                f.write(f"/{SolidLanguageServer.CACHE_FOLDER_NAME}\n")
                f.write(f"/{ProjectConfig.SERENA_LOCAL_PROJECT_FILE}\n")

        # prepare ignore spec asynchronously, ensuring immediate project activation.
        self.__ignored_patterns: list[str] | None = None
        self.__ignore_spec: pathspec.PathSpec | None = None
        self._ignore_spec_available = threading.Event()
        threading.Thread(name=f"gather-ignorespec[{self.project_config.project_name}]", target=self._gather_ignorespec, daemon=True).start()

    def _gather_ignorespec(self) -> None:
        with LogTime(f"Gathering ignore spec for project {self.project_config.project_name}", logger=log):
            # gather ignored paths from the global configuration, project configuration, and gitignore files
            try:
                # extend the ignored paths from the global config with ".git" to ensure that .git folders (anywhere in the project)
                # are always ignored
                global_ignored_paths = [".git"] + self.serena_config.ignored_paths

                # Only configured paths need separator normalization; gitignore patterns already use POSIX syntax and escapes.
                configured_patterns = [
                    pattern.replace(os.path.sep, "/") for pattern in [*global_ignored_paths, *self.project_config.ignored_paths]
                ]

                ignored_patterns = list(configured_patterns)
                if len(global_ignored_paths) > 0:
                    log.info(f"Using {len(global_ignored_paths)} ignored paths from the global configuration.")
                    log.debug(f"Global ignored paths: {list(global_ignored_paths)}")
                if len(self.project_config.ignored_paths) > 0:
                    log.info(f"Using {len(self.project_config.ignored_paths)} ignored paths from the project configuration.")
                    log.debug(f"Project ignored paths: {self.project_config.ignored_paths}")
                log.debug(f"Combined ignored patterns: {ignored_patterns}")
                if self.project_config.ignore_all_files_in_gitignore:
                    # Directories excluded by the configured patterns are never entered by the .gitignore
                    # discovery walk (the configured patterns have the final say, see below, so nested
                    # .gitignore rules under such a directory could never change a verdict anyway).
                    prune_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, configured_patterns)
                    gitignore_parser = GitignoreParser(self.project_root, prune_spec=prune_spec)
                    for spec in gitignore_parser.get_ignore_specs():
                        log.debug(f"Adding {len(spec.patterns)} patterns from {spec.file_path} to the ignored paths.")
                        ignored_patterns.extend(spec.patterns)
                    # Explicit configuration has the final say, in its configured order: re-appending it after
                    # the .gitignore patterns means neither a .gitignore negation can re-include a configured
                    # exclusion nor a .gitignore rule can narrow a configured re-inclusion. This is what keeps
                    # discovery pruning (by configuration) and the final verdict consistent by construction.
                    ignored_patterns.extend(configured_patterns)
                self.__ignored_patterns = ignored_patterns

                # Set up the pathspec matcher for the ignored paths
                log.debug(f"Processing {len(ignored_patterns)} ignored paths")
                self.__ignore_spec = pathspec.PathSpec.from_lines(pathspec.patterns.GitWildMatchPattern, ignored_patterns)
            except Exception as e:
                log.error(f"Error while gathering ignore spec for project {self.project_config.project_name}: {e}", exc_info=e)

        self._ignore_spec_available.set()

    def _tostring_includes(self) -> list[str]:
        return []

    def _tostring_additional_entries(self) -> dict[str, Any]:
        return {"root": self.project_root, "name": self.project_name}

    def set_agent(self, agent: "SerenaAgent") -> None:
        self._agent = agent

    @property
    def project_name(self) -> str:
        return self.project_config.project_name

    @property
    def language_backend(self) -> LanguageBackend:
        # The backend configuration is fundamentally owned by the agent, so it takes
        # precedence. (Note: The agent does not necessarily honour the project's choice,
        # as it may be invalid.)
        if self._agent is not None:
            return self._agent.get_language_backend()
        else:
            return self.serena_config.determine_language_backend(self.project_config)

    @classmethod
    def load(
        cls,
        project_root: str | Path,
        serena_config: "SerenaConfig",
        autogen: ProjectConfigAutoGenerationMode = ProjectConfigAutoGenerationMode.SYNCHRONOUS,
    ) -> "Project":
        assert serena_config is not None
        project_root = Path(project_root).resolve()
        if not project_root.exists():
            raise FileNotFoundError(f"Project root not found: {project_root}")
        project_config = ProjectConfig.load(project_root, serena_config=serena_config, autogen=autogen)
        return Project(project_root=str(project_root), project_config=project_config, serena_config=serena_config)

    def save_config(self) -> None:
        """
        Saves the current project configuration to disk.
        """
        self.project_config.save(self.path_to_project_yml())

    def path_to_serena_data_folder(self) -> str:
        return self._serena_data_folder

    def path_to_project_yml(self) -> str:
        return self.serena_config.get_project_yml_location(self.project_root)

    def is_trusted(self) -> bool:
        """
        Checks whether the project is trusted, based on the global configuration.

        :return: True if the project is trusted, False otherwise
        """
        return self.serena_config.is_trusted_project_path(self.project_root)

    def read_file(self, relative_path: str) -> str:
        """
        Reads a project file.

        :param relative_path: the path to the file relative to the project root or an external
            path token like "<ext:FileUtil.class|472e0a13>"
        :return: the content of the file
        """
        return FileProxy.from_project_relative_path(self, relative_path).get_contents()

    @property
    def _ignore_spec(self) -> pathspec.PathSpec:
        """
        :return: the pathspec matcher for the paths that were configured to be ignored,
            either explicitly or implicitly through .gitignore files, with explicit configuration taking precedence.
        """
        if not self._ignore_spec_available.is_set():
            log.info("Waiting for ignore spec to become available ...")
            self._ignore_spec_available.wait()
            if self.__ignore_spec is not None:
                log.info("Ignore spec is now available for project; proceeding")
        if self.__ignore_spec is None:
            raise ValueError(
                "The ignore spec could not be computed; please check the log for errors and report here: https://github.com/oraios/serena/issues"
            )
        return self.__ignore_spec

    @property
    def _ignored_patterns(self) -> list[str]:
        """
        :return: the list of ignored path patterns
        """
        if not self._ignore_spec_available.is_set():
            log.info("Waiting for ignored patterns to become available ...")
            self._ignore_spec_available.wait()
            if self.__ignored_patterns is not None:
                log.info("Ignored patterns are now available for project; proceeding")
        if self.__ignored_patterns is None:
            raise ValueError(
                "The ignored patterns could not be computed; please check the log for errors and report here: https://github.com/oraios/serena/issues"
            )
        return self.__ignored_patterns

    def _is_ignored_relative_path(
        self, relative_path: str | Path, ignore_non_source_files: bool = True, is_file: bool | None = None
    ) -> bool:
        """
        Determine whether a path should be ignored based on file type and ignore patterns.
        Returns False for non-existent paths since they cannot be matched by ignore patterns.

        :param relative_path: Relative path to check
        :param ignore_non_source_files: whether files that are not source files (according to the file masks
            determined by the project's programming language) shall be ignored
        :param is_file: whether the path exists and is a file, for callers that already know

        :return: whether the path should be ignored
        """
        # special case, never ignore the project root itself
        # If the user ignores hidden files, "." might match against the corresponding PathSpec pattern.
        # The empty string also points to the project root and should never be ignored.
        if str(relative_path) in [".", ""]:
            return False

        abs_path = os.path.join(self.project_root, relative_path)
        if is_file is None:
            if not os.path.exists(abs_path):
                log.debug(f"Path {abs_path} does not exist, skipping ignore check")
                return False

        # check code file restriction (depending on backend)
        if ignore_non_source_files:
            if is_file is None:
                is_file = os.path.isfile(abs_path)
            if is_file:
                # non-source files are ignored
                if not self.language_backend.is_source_file(abs_path, self):
                    return True

        is_dir = None if is_file is None else not is_file
        return match_path(str(relative_path), self._ignore_spec, root_path=self.project_root, is_dir=is_dir)

    def is_ignored_path(self, path: str | Path, ignore_non_source_files: bool = False, is_file: bool | None = None) -> bool:
        """
        Checks whether the given path is ignored

        :param path: the path to check, can be absolute or relative
        :param ignore_non_source_files: whether to ignore files that are not source files
            (according to the file masks determined by the project's programming language)
        :param is_file: whether the path exists and is a file, for callers that already know;
            see :meth:`_is_ignored_relative_path`. `None` determines it from the filesystem.
        """
        if os.path.isabs(path):
            try:
                relative_path = os.path.relpath(path, start=self.project_root)
            except ValueError:
                # If the path is not relative to the project root, we consider it as an absolute path outside the project
                # (which we ignore)
                log.warning(f"Path {path} is not relative to the project root {self.project_root} and was therefore ignored")
                return True
        else:
            relative_path = path

        return self._is_ignored_relative_path(str(relative_path), ignore_non_source_files=ignore_non_source_files, is_file=is_file)

    def scan_directory(
        self,
        relative_path: str = "",
        *,
        recursive: bool = False,
        skip_ignored_paths: bool = False,
        is_matching_file: Callable[[os.DirEntry], bool] | None = None,
    ) -> ScanResult:
        """
        Scans the directory at the given path, returning the directories and files it contains
        as paths relative to the project root.

        In an untrusted project, symbolic links are ignored entirely: they are neither followed nor
        contained in the result, so that a link cannot lead the scan outside of the project root.

        :param relative_path: the path of the directory to scan, relative to the project root
        :param recursive: whether to scan subdirectories recursively
        :param skip_ignored_paths: whether to skip paths that are ignored according to the project's
            ignore settings; has no effect if the given path is itself ignored
        :param is_matching_file: an optional additional filter; if given, only files for which this
            function returns True are included in the result
        :return: the directories and files found by the scan
        """
        abs_path = os.path.join(self.project_root, relative_path)
        if not self.is_path_in_project(abs_path):
            raise ValueError(f"Path {relative_path} points outside the project root ({self.project_root})")

        follow_links = self.is_trusted()

        # ignore rules can only be applied if the start path is not itself ignored
        # (if it is, we return everything below it, since the caller explicitly requested it)
        apply_ignore_rules = skip_ignored_paths and not self.is_ignored_path(abs_path)

        def is_ignored_dir(entry: os.DirEntry) -> bool:
            # links to directories are already excluded by the walk when links are not followed
            return apply_ignore_rules and self.is_ignored_path(entry.path, is_file=False)

        def is_ignored_file(entry: os.DirEntry) -> bool:
            if not follow_links and entry.is_symlink():
                return True
            if apply_ignore_rules and self.is_ignored_path(entry.path, is_file=True):
                return True
            return is_matching_file is not None and not is_matching_file(entry)

        def log_scan_error(error: OSError) -> None:
            log.debug(f"Skipping directory {error.filename} which cannot be scanned", exc_info=error)

        def relpath(e: os.DirEntry) -> str:
            try:
                return os.path.relpath(e.path, start=self.project_root)
            except ValueError:
                log.debug("Could not convert %s to project-relative path; returning absolute path", e.path)
                return e.path

        directories: list[str] = []
        files: list[str] = []
        for _root, dir_entries, file_entries in walk_dir_entries(
            abs_path, followlinks=follow_links, recursive=recursive, is_ignored_dir=is_ignored_dir, onerror=log_scan_error
        ):
            directories.extend(relpath(entry) for entry in dir_entries)
            for entry in file_entries:
                if not is_ignored_file(entry):
                    files.append(relpath(entry))

        return ScanResult(directories, files)

    def _is_symlink_escaping_project_trust_boundary(self, path: str | Path) -> bool:
        """
        Checks whether the given path escapes the project's trust boundary through a symlink.
        An untrusted project cannot contain symlinks that point outside of the project root,
        whereas it is allowed for trusted projects.

        :param path: the path to check, absolute or relative to the project root
        :return: whether the path escapes the trust boundary
        """
        if self.is_trusted():
            return False

        if not os.path.isabs(path):
            path = os.path.join(self.project_root, path)

        # resolve symlinks to determine the location the path actually refers to
        resolved_path = os.path.realpath(path)

        try:
            escapes = os.path.commonpath([self.project_root, resolved_path]) != self.project_root
        except ValueError:
            # occurs, in particular, if paths are on different drives on Windows
            escapes = True

        if escapes:
            log.debug(f"Path {path} resolves outside the project root {self.project_root} and the project is not trusted")
        return escapes

    def is_path_in_project(self, path: str | Path) -> bool:
        """
        Checks if the given (absolute or relative) path is within the project's trust boundary.

        Containment is decided based on the lexically normalized path, which catches ".." segments, and,
        for untrusted projects, the path with symlinks resolved (symlinks that point outside the project root
        are only allowed in trusted projects).
        """
        if not os.path.isabs(path):
            path = os.path.join(self.project_root, path)

        # collapse any ".." or "." segments (purely lexically)
        path = os.path.normpath(path)

        try:
            if os.path.commonpath([self.project_root, path]) != self.project_root:
                return False
        except ValueError:
            # occurs, in particular, if paths are on different drives on Windows
            return False

        return not self._is_symlink_escaping_project_trust_boundary(path)

    def relative_path_exists(self, relative_path: str, require_file: bool = False) -> bool:
        """
        Checks if the given relative path exists in the project directory.

        :param relative_path: the path to check, relative to the project root
        :param require_file: whether to return True only if the path exists and is a file
        :return: True if the path exists, False otherwise
        """
        abs_path = Path(self.project_root) / relative_path
        exists = abs_path.exists()
        if require_file:
            return exists and abs_path.is_file()
        else:
            return exists

    def validate_relative_path(self, relative_path: str, require_not_ignored: bool = False) -> None:
        """
        Validates that the given relative path is within the project directory
        (and, optionally, not ignored according to the project's ignore settings),
        raising a ValueError if the validation fails.

        :param relative_path: the path to validate, relative to the project root
        :param require_not_ignored: if True, the path must not be ignored according to the project's ignore settings
        """
        if FileProxy.is_external_path(relative_path, self):
            return

        if not self.is_path_in_project(relative_path):
            raise ValueError(f"{relative_path=} points outside the project root ({self.project_root})")

        if require_not_ignored:
            if self.is_ignored_path(relative_path):
                raise ValueError(f"Path {relative_path} is ignored")

    def normalise_relative_path(self, relative_path: str) -> str:
        """
        Normalises the given relative path to the project root, collapsing any ".." or "." segments
        and standardising the path separators.

        Raises a ValueError if the path is outside the project root.

        :param relative_path: the path to normalise, relative to the project root
        :return: the normalised path, relative to the project root
        """
        abs_path = os.path.join(self.project_root, relative_path)
        if not self.is_path_in_project(abs_path):
            raise ValueError(f"{relative_path=} points outside the project root ({self.project_root})")

        # collapse any ".." or "." segments (purely lexically)
        return os.path.relpath(os.path.normpath(abs_path), start=self.project_root)

    class ProjectFile(ToStringMixin):
        def __init__(self, dir_entry: os.DirEntry, rel_path: str):
            self.dir_entry = dir_entry
            """
            the directory entry which can be used to retrieve metadata
            """
            self.rel_path = rel_path
            """
            the path relative to the project root
            """

        @staticmethod
        def from_abs_path(abs_path: str, project: "Project") -> "Project.ProjectFile":
            rel_path = os.path.relpath(abs_path, start=project.project_root)
            dir_entry = dir_entry_from_path(abs_path)
            return Project.ProjectFile(dir_entry, rel_path)

        def _tostring_includes(self) -> list[str]:
            return ["rel_path"]

    def gather_source_files(self, relative_path: str = "") -> list[ProjectFile]:
        """
        Retrieves all (non-ignored) project source files, optionally limited to the given path.
        The limitation to source files depends on the language backend and its identification of
        source files.

        :param relative_path: if provided, restrict search to this path
        :return: list of project files
        """
        return self.gather_project_files(relative_path=relative_path, code_files_only=True)

    def gather_project_files(
        self, relative_path: str = "", code_files_only: bool = False, skip_ignored_files: bool = True
    ) -> list[ProjectFile]:
        """
        Retrieves all (non-ignored) project files, optionally limited to the given path

        In an untrusted project, symbolic links are ignored entirely: they are neither followed nor
        contained in the result, so that a link cannot lead the discovery outside of the project root.

        :param relative_path: if provided, restrict search to this path
        :param code_files_only: whether to ignore files that are not source files.
            The identification of source files depends on the language backend.
        :return: list of project files
        """
        start_path = os.path.join(self.project_root, relative_path)
        if not self.is_path_in_project(start_path):
            raise ValueError(f"Path {relative_path} points outside the project root ({self.project_root})")
        if not os.path.exists(start_path):
            raise FileNotFoundError(f"Root directory {start_path} not found.")

        # in an untrusted project, links are not part of the project's file set, since they may
        # point outside of the project root
        follow_links = self.is_trusted()

        if os.path.isfile(start_path):
            if not (skip_ignored_files or code_files_only) or not self.is_ignored_path(
                start_path, ignore_non_source_files=code_files_only, is_file=True
            ):
                return [self.ProjectFile.from_abs_path(start_path, self)]
            else:
                return []
        else:
            # we can only apply the ignore rules if the start path is not itself ignored
            # (if the root is ignored, we return all files under it, since the caller explicitly requested them)
            can_apply_ignore_rules = not self.is_ignored_path(start_path)

            if skip_ignored_files and can_apply_ignore_rules:

                def is_ignored_dir(d: os.DirEntry) -> bool:
                    try:
                        rel_path = os.path.relpath(d.path, start=self.project_root)
                    except ValueError:
                        log.warning(
                            "Ignoring directory '%s' because it appears to be outside of the project root (%s)", d.path, self.project_root
                        )
                        return True
                    return self._is_ignored_relative_path(rel_path, is_file=False)

                def is_ignored_file(rel_path: str, abs_path: str) -> bool:
                    return self._is_ignored_relative_path(rel_path, ignore_non_source_files=code_files_only, is_file=True)
            else:

                def is_ignored_dir(d: os.DirEntry) -> bool:
                    return False

                language_backend = self.language_backend

                def is_ignored_file(rel_path: str, abs_path: str) -> bool:
                    if code_files_only:
                        return not language_backend.is_source_file(abs_path, self)
                    else:
                        return False

            # collect non-ignored files
            result = []
            for root, dirs, files in walk_dir_entries(start_path, followlinks=follow_links, is_ignored_dir=is_ignored_dir):
                for file in files:
                    if not follow_links and file.is_symlink():
                        continue
                    abs_file_path = file.path
                    try:
                        try:
                            rel_file_path = os.path.relpath(abs_file_path, start=self.project_root)
                        except Exception:
                            log.warning(
                                "Ignoring file '%s' because it appears to be outside of the project root (%s)",
                                abs_file_path,
                                self.project_root,
                            )
                            continue
                        if not is_ignored_file(rel_file_path, abs_file_path):
                            result.append(self.ProjectFile(file, rel_file_path))
                    except FileNotFoundError:
                        log.warning(
                            f"File {abs_file_path} not found (possibly due it being a symlink), skipping it in request_parsed_files",
                        )

            return result

    def create_file_collection(self, relative_path: str, *, code_files_only: bool, skip_ignored_files: bool) -> FileCollection:
        """
        Creates the file collection for the given relative path.

        :param relative_path: the relative path to create the file collection for, relative to the project root
        :param code_files_only: whether to include only (non-ignored) code files
        :param skip_ignored_files: whether to skip ignored files; has no effect if `code_files_only` is True
        :return:
        """
        if FileProxy.is_external_path(relative_path, self):
            # single external path: create appropriate proxy
            file_collection = FileCollection([FileProxy.from_project_relative_path(self, relative_path)])
        else:
            project_files = self.gather_project_files(
                relative_path=relative_path, code_files_only=code_files_only, skip_ignored_files=skip_ignored_files
            )
            file_collection = FileCollection.from_project_files(project_files, self)

        return file_collection

    def search_project_files_for_pattern(
        self,
        pattern: str,
        relative_path: str = "",
        context_lines_before: int = 0,
        context_lines_after: int = 0,
        paths_include_glob: str | None = None,
        paths_exclude_glob: str | None = None,
        multiline: bool = True,
        code_files_only: bool = True,
        skip_ignored_files: bool = True,
    ) -> list[MatchedConsecutiveLines]:
        """
        Search for a pattern across all (non-ignored) source files

        :param pattern: regular expression pattern to search for, either as a compiled Pattern or string
        :param relative_path: the relative path to search in, relative to the project root; if empty, search in the entire project
        :param context_lines_before: number of lines of context to include before each match
        :param context_lines_after: number of lines of context to include after each match
        :param paths_include_glob: glob pattern to filter which files to include in the search
        :param paths_exclude_glob: glob pattern to filter which files to exclude from the search. Takes precedence over paths_include_glob.
        :param multiline: whether to compile the regex with the DOTALL flag (`.` matches newlines).
        :param code_files_only: whether to include only (non-ignored) code files
        :param skip_ignored_files: whether to skip ignored files; has no effect if `code_files_only` is True
        :return: list of matches
        """
        file_collection = self.create_file_collection(relative_path, code_files_only=code_files_only, skip_ignored_files=skip_ignored_files)
        return search_files(
            file_collection,
            pattern,
            context_lines_before=context_lines_before,
            context_lines_after=context_lines_after,
            paths_include_glob=paths_include_glob,
            paths_exclude_glob=paths_exclude_glob,
            multiline=multiline,
        )

    def retrieve_content_around_line(
        self, relative_file_path: str, line: int, context_lines_before: int = 0, context_lines_after: int = 0
    ) -> MatchedConsecutiveLines:
        """
        Retrieve the content of the given file around the given line.

        :param relative_file_path: The relative path of the file to retrieve the content from
        :param line: The line number to retrieve the content around
        :param context_lines_before: The number of lines to retrieve before the given line
        :param context_lines_after: The number of lines to retrieve after the given line

        :return MatchedConsecutiveLines: A container with the desired lines.
        """
        file_contents = self.read_file(relative_file_path)
        return MatchedConsecutiveLines.from_file_contents(
            file_contents,
            line=line,
            context_lines_before=context_lines_before,
            context_lines_after=context_lines_after,
            source_file_path=relative_file_path,
        )

    def _get_ls_idle_shutdown_seconds(self) -> float | None:
        """
        :return: the time, in seconds, after which an unused language server of this project is stopped,
            or None if language servers shall never be stopped for being idle
        """
        minutes = self.project_config.ls_idle_shutdown_minutes
        if minutes is None:
            minutes = self.serena_config.ls_idle_shutdown_minutes
        return minutes * 60 if minutes else None

    def create_language_server_manager(self) -> LanguageServerManager:
        """
        Creates the language server manager for the project, starting one language server per configured programming language.

        :return: the language server manager, which is also stored in the project instance
        """
        try:
            # ensure that the project configuration, particularly the list of languages is complete,
            # despite asynchronous first-time project configuration generation (which may not have completed yet)
            self.project_config.await_asynchronous_completion()

            # determine timeout to use for LS calls
            tool_timeout = self.serena_config.tool_timeout
            if tool_timeout is None or tool_timeout < 0:
                ls_timeout = None
            else:
                if tool_timeout < 10:
                    raise ValueError(f"Tool timeout must be at least 10 seconds, but is {tool_timeout} seconds")
                ls_timeout = tool_timeout - 5  # the LS timeout is for a single call, it should be smaller than the tool timeout

            # if there is an existing instance, stop its language servers first
            if self.language_server_manager is not None:
                log.info("Stopping existing language server manager ...")
                self.language_server_manager.shutdown(save_cache=True)
                self.language_server_manager = None

            log.info(f"Creating language server manager for {self.project_root}")
            self._language_server_manager_init_error = None
            is_trusted = self.is_trusted()
            ls_specific_settings = dict(self.serena_config.ls_specific_settings)
            if self.project_config.ls_specific_settings:
                if is_trusted:
                    ls_specific_settings = merge_ls_specific_settings(
                        self.serena_config.ls_specific_settings, self.project_config.ls_specific_settings
                    )
                else:
                    log.warning(
                        f"Project path {self.project_root} is not trusted, ignoring LS-specific settings from project configuration. "
                        "To trust the project, modify the trusted path patterns in the global configuration."
                    )
            factory = LanguageServerFactory(
                project_root=self.project_root,
                project_config=self.project_config,
                project_data_path=self._serena_data_folder,
                encoding=self.project_config.encoding,
                ignored_patterns=self._ignored_patterns,
                ls_timeout=ls_timeout,
                ls_specific_settings=ls_specific_settings,
                trace_lsp_communication=self.serena_config.trace_lsp_communication,
                is_project_trusted=is_trusted,
            )
            self.language_server_manager = LanguageServerManager.from_languages(
                self.project_config.language_servers, factory, self, idle_shutdown_timeout=self._get_ls_idle_shutdown_seconds()
            )
            return self.language_server_manager
        except Exception as e:
            self._language_server_manager_init_error = e
            raise

    def get_language_server_manager_status(self) -> str:
        """
        :return: a status string describing the state of the language server manager; if its initialisation resulted in an
            error, the error message is included in the status string
        """
        if self.language_server_manager is None:
            if self._language_server_manager_init_error is not None:
                return f"error ({self._language_server_manager_init_error})"
            else:
                return "not initialized"
        else:
            return "ready"

    def get_language_server_manager_or_raise(self) -> LanguageServerManager:
        if self.language_server_manager is None:
            msg = TextBuilder("The language server manager is not initialized, indicating a problem during project initialisation.")
            if self._language_server_manager_init_error is not None:
                msg.with_text(str(self._language_server_manager_init_error))
            if self._agent is not None:
                msg.with_text("For details, please check the logs. " + self._agent.get_log_inspection_instructions())
            msg.with_text(
                "IMPORTANT: Stop, do not attempt workarounds. Inform the user and wait for further instructions before you continue!"
            )
            raise Exception(msg.build())
        return self.language_server_manager

    def add_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Adds a new language server to the project configuration, starting the corresponding
        server instance if the LS manager is active.
        The project configuration is saved to disk after adding the language.

        :param ls_id: the language server to add
        """
        if ls_id in self.project_config.language_servers:
            log.info(f"Language server {ls_id.get_key()} is already present in the project configuration.")
            return

        # start the language server (if the LS manager is active)
        if self.language_server_manager is None:
            log.info("Language server manager is not active; skipping language server startup for the new language.")
        else:
            log.info("Adding and starting the language server '%s' ...", ls_id.get_key())
            self.language_server_manager.add_language_server(ls_id)

        # update the project configuration
        self.project_config.language_servers.append(ls_id)
        self.save_config()

    def remove_language_server(self, ls_id: LanguageServerIdLike) -> None:
        """
        Removes a language server from the project configuration, stopping the corresponding
        server instance if the LS manager is active.
        The project configuration is saved to disk after removing the language.

        :param ls_id: the language server to remove
        """
        if ls_id not in self.project_config.language_servers:
            log.info(f"Language {ls_id.get_key()} is not present in the project configuration.")
            return
        # update the project configuration
        self.project_config.language_servers.remove(ls_id)
        self.save_config()

        # stop the language server (if the LS manager is active)
        if self.language_server_manager is None:
            log.info("Language server manager is not active; skipping language server shutdown for the removed language.")
        else:
            log.info("Removing and stopping the language server for language %s ...", ls_id.get_key())
            self.language_server_manager.remove_language_server(ls_id)

    def ls_sync_file_system_changes(self) -> int:
        """
        Synchronizes file system changes with the project's associated language server(s), if applicable
        """
        if self.language_server_manager:
            return self.language_server_manager.sync_file_system_changes()
        return 0

    def shutdown(self, timeout: float = 2.0) -> None:
        """
        Shuts down the project, calling the language backend-specific shutdown of the active project.

        :param timeout: the timeout, in seconds
        """
        # clean up internal resources
        if self.language_server_manager is not None:
            self.language_server_manager.shutdown(save_cache=True, timeout=timeout)
            self.language_server_manager = None
        # trigger additional backend-specific shutdown
        self.language_backend.shutdown_active_project(self, timeout=timeout)

# SPDX-License-Identifier: MIT

import logging
import os
import sys
import typing
from pathlib import Path
from typing import Any, Optional

from sensai.util.pickle import dump_pickle, load_pickle

from solidlsp.util.pickle_util import SafePickleLoader

log = logging.getLogger(__name__)


def load_cache(path: str, version: Any, loader: SafePickleLoader | None = None) -> Optional[Any]:
    if loader is None:
        data = load_pickle(path)
    else:
        data = loader.load(path)
    if not isinstance(data, dict) or "__cache_version" not in data:
        log.info("Cache is outdated (expected version %s). Ignoring cache at %s", version, path)
        return None
    saved_version = data["__cache_version"]
    if saved_version != version:
        log.info("Cache is outdated (expected version %s, got %s). Ignoring cache at %s", version, saved_version, path)
        return None
    return data["obj"]


def save_cache(path: str, version: Any, obj: Any) -> None:
    data = {"__cache_version": version, "obj": obj}
    dump_pickle(data, path)


TValue = typing.TypeVar("TValue")


class RelativePathCache(typing.Generic[TValue]):
    """
    A cache that stores data keyed by relative file paths and where values are tuples (hash, value),
    the hash identifying the file content.
    """

    def __init__(self, storage_file_path: Path, name: str, version: Any, loader: SafePickleLoader, root_path: str) -> None:
        """
        :param storage_file_path: the location of the cache file on disk
        :param name: the name of the cache (used for logging, use lower-case)
        :param version: the version of the cache (used to invalidate old caches)
        :param loader: the loader to use for safe unpickling of the cache
        :param root_path: the repository root path which relative paths are relative to
        """
        self._storage_file_path = storage_file_path
        self._name = name
        self._version = version
        self._loader = loader
        self._root_path = root_path
        self._data: dict[str, tuple[str, TValue]] = {}
        self._is_modified = False
        is_windows = sys.platform == "win32"
        self._apply_normalisation = is_windows
        if self._storage_file_path.exists():
            self._load()

    def _normalise_relative_path(self, relative_path: str) -> str:
        if self._apply_normalisation:
            return relative_path.replace(os.sep, "/")
        else:
            return relative_path

    def _load(self) -> None:
        path_str = str(self._storage_file_path)
        log.info("Loading %s from %s", self._name, path_str)
        try:
            data = load_cache(path_str, self._version, loader=self._loader)
            if data is not None:
                if self._apply_normalisation:
                    self._data = {self._normalise_relative_path(rel_path): v for rel_path, v in data.items()}
                else:
                    self._data = data
                self._is_modified = False
                log.info("Loaded %d entries from %s.", len(data), self._name)
        except Exception as e:
            # cache can become corrupt, so just skip loading it
            log.warning(
                "Failed to load document symbols cache from %s (%s); Ignoring cache.",
                path_str,
                e,
            )

    def save(self) -> None:
        path_str = str(self._storage_file_path)
        if not self._is_modified:
            log.debug("No changes to %s, skipping save", self._name)
            return

        log.info("Saving updated %s to %s", self._name, path_str)
        try:
            save_cache(path_str, self._version, self._data)
            self._is_modified = False
        except Exception as e:
            log.error(
                "Failed to save document symbols cache to %s (%s). Note: this may have resulted in a corrupted cache file.",
                path_str,
                e,
            )

    def put(self, relative_path: str, file_hash: str, value: TValue) -> None:
        relative_path = self._normalise_relative_path(relative_path)
        self._data[relative_path] = (file_hash, value)
        self._is_modified = True

    def get_value(self, relative_path: str, file_hash: str) -> Optional[TValue]:
        relative_path = self._normalise_relative_path(relative_path)
        entry = self._data.get(relative_path)
        if entry is None:
            return None
        stored_hash, value = entry
        if stored_hash != file_hash:
            return None
        return value

    def prune_stale_entries(self, valid_relative_paths: set[str]) -> None:
        """
        Removes entries from the cache that are not in the provided set of valid relative paths
        and whose corresponding files do not exist on disk.
        """
        if self._apply_normalisation:
            normalised_valid_paths = {self._normalise_relative_path(p) for p in valid_relative_paths}
        else:
            normalised_valid_paths = valid_relative_paths
        potentially_stale_relative_paths = [key for key in self._data.keys() if key not in normalised_valid_paths]
        num_removed_entries = 0
        for relative_path in potentially_stale_relative_paths:
            absolute_path = os.path.join(self._root_path, relative_path)
            if not os.path.isfile(absolute_path):
                del self._data[relative_path]
                num_removed_entries += 1
        if num_removed_entries > 0:
            log.info("Removed %d stale entries from %s", num_removed_entries, self._name)
            self._is_modified = True

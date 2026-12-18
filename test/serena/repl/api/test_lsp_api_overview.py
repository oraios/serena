"""Tests for symbol overviews and symbol counts of files and directories through the language-server facade."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, create_autospec

import pytest

from serena.agent import SerenaAgent
from serena.config.context_mode import SerenaAgentMode
from serena.ls_manager import LanguageServerManager
from serena.project import Project
from serena.repl.api.lsp_api import LspApi
from serena.repl.facade import get_facade_method_info
from serena.tools import CountSymbolsTool, ToolMarkerSymbolicRead, ToolRegistry
from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_types import SymbolKind
from test.conftest import create_default_serena_config

PYTHON = LanguageServerId.PYTHON


def _mock_language_server(ls_id: LanguageServerId) -> MagicMock:
    server = create_autospec(SolidLanguageServer, instance=True)
    matcher = ls_id.get_source_fn_matcher()
    server.is_running.return_value = True
    server.is_ignored_path.side_effect = lambda relative_path, ignore_unsupported_files: (
        ignore_unsupported_files and not matcher.is_relevant_filename(relative_path)
    )
    return server


def _overview_api(project_root: Path, *server_ids: LanguageServerId) -> tuple[LspApi, dict[LanguageServerId, MagicMock]]:
    """An LSP facade for the given project root with mocked language servers, which have no symbols unless configured."""
    servers = {ls_id: _mock_language_server(ls_id) for ls_id in server_ids}
    project = MagicMock(spec=Project)
    project.project_root = str(project_root)
    project.get_language_server_manager_or_raise.return_value = LanguageServerManager(dict(servers), MagicMock(), project)
    agent = MagicMock()
    agent.get_active_project_or_raise.return_value = project
    agent.get_language_backend().is_lsp.return_value = True
    agent.serena_config.default_max_tool_answer_chars = 10000
    return LspApi(agent), servers


def _symbol(name: str, kind: SymbolKind, relative_path: str, *children: dict) -> dict:
    """A synthetic unified symbol information with the given children, located in the given project-relative file."""
    return {"name": name, "kind": kind, "children": list(children), "location": {"relativePath": relative_path}}


def _symbol_tree(name: str, kind: SymbolKind, *children: tuple) -> dict:
    """A synthetic symbol with the given children, each given as a (name, kind[, children...]) tuple like the root."""
    return {"name": name, "kind": kind, "children": [_symbol_tree(*child) for child in children]}


def _python_symbols_by_file() -> dict[str, list[dict]]:
    """Synthetic top-level symbols of three Python files, keyed by the OS-native relative path as language servers report it."""
    symbols_by_file = {}
    for relative_path, top_level_symbols in {
        "src/Zed.py": [_symbol_tree("zed_func", SymbolKind.Function)],
        "src/a.py": [
            _symbol_tree(
                "AlphaService",
                SymbolKind.Class,
                ("handle_request_async", SymbolKind.Method),
                ("validate_payload_headers", SymbolKind.Method),
                ("compute_checksum_digest", SymbolKind.Method),
            ),
            _symbol_tree("parse_configuration_file", SymbolKind.Function, ("local_variable", SymbolKind.Variable)),
            _symbol_tree("DEFAULT_RETRY_LIMIT", SymbolKind.Constant),
        ],
        "src/sub/b.py": [
            _symbol_tree(
                "BetaRepository",
                SymbolKind.Class,
                (
                    "QueryBuilder",
                    SymbolKind.Class,
                    ("build_select_clause", SymbolKind.Method),
                    ("append_where_clause", SymbolKind.Method),
                ),
                ("find_by_identifier", SymbolKind.Method),
                ("persist_entity_graph", SymbolKind.Method),
            ),
            _symbol_tree("load_fixtures_from_directory", SymbolKind.Function, ("resolve_fixture_path", SymbolKind.Function)),
        ],
    }.items():
        os_relative_path = str(Path(relative_path))
        for symbol in top_level_symbols:
            _add_relative_path(symbol, os_relative_path)
        symbols_by_file[os_relative_path] = top_level_symbols
    return symbols_by_file


def _add_relative_path(symbol: dict, relative_path: str) -> None:
    symbol["location"] = {"relativePath": relative_path}
    for child in symbol["children"]:
        _add_relative_path(child, relative_path)


def _set_overview(server: MagicMock, symbols_by_file: dict[str, list[dict]]) -> None:
    """Makes the mocked language server report the given symbols, keyed by path, for file requests and directory requests alike."""
    symbols_by_posix_path = {path.replace("\\", "/"): symbols for path, symbols in symbols_by_file.items()}

    def request_overview(relative_path: str) -> dict[str, list[dict]]:
        if relative_path in symbols_by_posix_path:
            return {relative_path: symbols_by_posix_path[relative_path]}
        return {path: symbols for path, symbols in symbols_by_posix_path.items() if path.startswith(relative_path + "/")}

    server.request_overview.side_effect = request_overview


def _use_python_symbols(servers: dict[LanguageServerId, MagicMock]) -> None:
    _set_overview(servers[PYTHON], _python_symbols_by_file())


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    """A project with a directory tree of Python files, a directory with a single file and an unsupported file."""
    for relative_path in ("src/a.py", "src/Zed.py", "src/sub/b.py", "single/a.py", "notes.md"):
        file_path = tmp_path / relative_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.touch()
    return tmp_path


def test_get_symbols_overview_directory_merges_all_language_servers(project_root: Path) -> None:
    """
    Scenario: a directory with Python and TypeScript files and two active language servers
    Expected: the directory overview contains the symbols of all files; every language server is asked for the directory
    """
    api, servers = _overview_api(project_root, PYTHON, LanguageServerId.TYPESCRIPT)
    _set_overview(servers[PYTHON], {"src/a.py": [_symbol("A", SymbolKind.Class, "src/a.py")]})
    _set_overview(
        servers[LanguageServerId.TYPESCRIPT],
        {"src/sub/b.ts": [_symbol("B", SymbolKind.Class, str(Path("src") / "sub" / "b.ts"))]},
    )

    result = json.loads(api.get_symbols_overview("src").represent())

    assert result == {"src/a.py": {"Class": ["A"]}, "src/sub/b.ts": {"Class": ["B"]}}
    for server in servers.values():
        server.request_overview.assert_called_once_with("src")


def test_get_symbols_overview_directory_first_server_reporting_a_file_wins(project_root: Path) -> None:
    """
    Scenario: two language servers report symbols for the same file
    Expected: the symbols reported by the first active language server are used, mirroring the server selection for files
    """
    api, servers = _overview_api(project_root, PYTHON, LanguageServerId.TYPESCRIPT)
    _set_overview(servers[PYTHON], {"src/shared.py": [_symbol("from_python", SymbolKind.Function, "src/shared.py")]})
    _set_overview(
        servers[LanguageServerId.TYPESCRIPT],
        {
            "src/shared.py": [_symbol("from_typescript", SymbolKind.Function, "src/shared.py")],
            "src/sub/b.ts": [_symbol("B", SymbolKind.Class, "src/sub/b.ts")],
        },
    )

    result = json.loads(api.get_symbols_overview("src").represent())

    assert result == {"src/shared.py": {"Function": ["from_python"]}, "src/sub/b.ts": {"Class": ["B"]}}


def test_get_symbols_overview_directory_groups_symbols_by_file(project_root: Path) -> None:
    """
    Scenario: a directory overview of files with different default depths (Python and Java), default depth requested
    Expected: the symbols are grouped by file (sorted ignoring case), each file with its language-specific depth
    """
    api, servers = _overview_api(project_root, PYTHON, LanguageServerId.JAVA)
    _use_python_symbols(servers)
    _set_overview(
        servers[LanguageServerId.JAVA],
        {str(Path("src/App.java")): [_symbol("App", SymbolKind.Class, "src/App.java", _symbol("main", SymbolKind.Method, "src/App.java"))]},
    )

    result = json.loads(api.get_symbols_overview("src").represent())

    assert list(result) == ["src/a.py", "src/App.java", "src/sub/b.py", "src/Zed.py"]
    assert result["src/App.java"] == {"Class": [{"App": {"Method": ["main"]}}]}
    assert result["src/a.py"] == {"Class": ["AlphaService"], "Function": ["parse_configuration_file"], "Constant": ["DEFAULT_RETRY_LIMIT"]}
    assert result["src/sub/b.py"] == {"Class": ["BetaRepository"], "Function": ["load_fixtures_from_directory"]}
    assert result["src/Zed.py"] == {"Function": ["zed_func"]}


def test_get_symbols_overview_directory_with_single_file_equals_file_overview(project_root: Path) -> None:
    """
    Scenario: a directory containing exactly one analyzable file
    Expected: the directory overview maps the file's path to the very overview the file itself has
    """
    api, servers = _overview_api(project_root, PYTHON)
    file_symbols = [_symbol_tree("A", SymbolKind.Class, ("method_a", SymbolKind.Method))]
    _add_relative_path(file_symbols[0], str(Path("single/a.py")))
    _set_overview(servers[PYTHON], {str(Path("single/a.py")): file_symbols})

    file_overview = api.get_symbols_overview("single/a.py", depth=1).represent()
    directory_overview = api.get_symbols_overview("single", depth=1).represent()

    assert json.loads(directory_overview) == {"single/a.py": json.loads(file_overview)}


def test_get_symbols_overview_file_output_is_unchanged(project_root: Path) -> None:
    """
    Scenario: a symbol overview of a single file
    Expected: the file's overview is rendered as before, i.e. like a directory overview of the file with an explicit depth
    """
    api, servers = _overview_api(project_root, PYTHON)
    _use_python_symbols(servers)

    assert json.loads(api.get_symbols_overview("src/a.py", depth=1).represent()) == {
        "Class": [{"AlphaService": {"Method": ["handle_request_async", "validate_payload_headers", "compute_checksum_digest"]}}],
        "Function": ["parse_configuration_file"],
        "Constant": ["DEFAULT_RETRY_LIMIT"],
    }


def test_get_symbols_overview_directory_falls_back_to_shorter_results(project_root: Path) -> None:
    """
    Scenario: a directory overview exceeding max_answer_chars
    Expected: progressively shorter results are returned: a depth-0 overview, top-level symbol counts per file, a summary
    """
    api, servers = _overview_api(project_root, PYTHON)
    _use_python_symbols(servers)

    full_result = api.get_symbols_overview("src", depth=1, max_answer_chars=100_000).represent()
    assert not full_result.startswith("The answer is too long")

    depth_0_result = api.get_symbols_overview("src", depth=1, max_answer_chars=len(full_result) - 1).represent()
    message, depth_0_overview = depth_0_result.split("\n", 1)
    assert message.startswith("The answer is too long")
    assert depth_0_overview.startswith("Depth 0 overview:\n")
    assert json.loads(depth_0_overview.split("\n", 1)[1]) == {
        "src/Zed.py": {"Function": ["zed_func"]},
        "src/a.py": {"Class": ["AlphaService"], "Function": ["parse_configuration_file"], "Constant": ["DEFAULT_RETRY_LIMIT"]},
        "src/sub/b.py": {"Class": ["BetaRepository"], "Function": ["load_fixtures_from_directory"]},
    }

    file_counts_result = api.get_symbols_overview("src", depth=1, max_answer_chars=len(depth_0_result) - 1).represent()
    message, file_counts = file_counts_result.split("\n", 1)
    assert message.startswith("The answer is too long")
    assert file_counts.startswith("Symbol counts per file:\n")
    assert json.loads(file_counts.split("\n", 1)[1]) == {"src/Zed.py": 1, "src/a.py": 3, "src/sub/b.py": 2}

    summary_result = api.get_symbols_overview("src", depth=1, max_answer_chars=len(file_counts_result) - 1).represent()
    message, summary = summary_result.split("\n", 1)
    assert message.startswith("The answer is too long")
    assert summary == "6 symbols in 3 files in src"

    assert api.get_symbols_overview("src", depth=1, max_answer_chars=len(summary_result) - 1).represent() == (
        f"The answer is too long ({len(full_result)} characters). You can adjust your query or raise the max_answer_chars parameter."
    )


def _count_symbols(grouped_overview: dict, depth: int) -> int:
    """
    :param grouped_overview: the rendered symbol overview of a single file
    :param depth: the depth up to which to count
    :return: the number of symbols in the overview up to the given depth (symbols are the names and the keys of the
        form `name: children` in the kind groups)
    """
    count = 0
    for symbols_of_kind in grouped_overview.values():
        for symbol in symbols_of_kind:
            count += 1
            if depth > 0 and isinstance(symbol, dict):
                count += _count_symbols(next(iter(symbol.values())), depth - 1)
    return count


def test_count_symbols_directory_reports_subtree_totals_of_direct_children(project_root: Path) -> None:
    """
    Scenario: counting the symbols of a directory tree up to depth 2
    Expected: the directory's totals cover the whole tree; each direct subdirectory (with its subtree totals, directories
        first) and each direct file is reported with its own totals; nothing below the direct children
    """
    api, servers = _overview_api(project_root, PYTHON)
    _use_python_symbols(servers)

    result = json.loads(api.count_symbols("src", depth=2).represent())

    assert result == {
        "path": "src",
        "files": 3,
        "counts_by_depth": [6, 13, 15],
        "children": [
            {"path": "src/sub", "files": 1, "counts_by_depth": [2, 6, 8]},
            {"path": "src/a.py", "files": 1, "counts_by_depth": [3, 6, 6]},
            {"path": "src/Zed.py", "files": 1, "counts_by_depth": [1, 1, 1]},
        ],
    }


def test_count_symbols_file_is_single_entry_without_children(project_root: Path) -> None:
    """
    Scenario: counting the symbols of a single file
    Expected: one file is counted and there are no children
    """
    api, servers = _overview_api(project_root, PYTHON)
    _use_python_symbols(servers)

    result = json.loads(api.count_symbols("src/a.py").represent())

    assert result == {"path": "src/a.py", "files": 1, "counts_by_depth": [3, 6], "children": []}


def test_count_symbols_empty_directory_has_zero_counts(project_root: Path) -> None:
    """
    Scenario: a directory without analyzable files
    Expected: no files and zero symbols are counted, without an error
    """
    (project_root / "empty").mkdir()
    api, servers = _overview_api(project_root, PYTHON)
    servers[PYTHON].request_overview.return_value = {}

    result = json.loads(api.count_symbols("empty").represent())

    assert result == {"path": "empty", "files": 0, "counts_by_depth": [0, 0], "children": []}
    assert json.loads(api.get_symbols_overview("empty").represent()) == {}


def test_count_symbols_negative_depth_raises_value_error(project_root: Path) -> None:
    """
    Scenario: counting symbols with a negative depth (the convention for the language-specific default in symbol overviews)
    Expected: a ValueError explaining the constraint; the language server is not queried
    """
    api, servers = _overview_api(project_root, PYTHON)

    with pytest.raises(ValueError, match="depth must be a non-negative integer, got depth=-1"):
        api.count_symbols("src", depth=-1)

    servers[PYTHON].request_overview.assert_not_called()


def test_count_symbols_directory_falls_back_to_shorter_results(project_root: Path) -> None:
    """
    Scenario: symbol counts of a directory with many files and two subdirectories exceeding max_answer_chars
    Expected: progressively shorter results are returned: only the subdirectory entries, then the totals without children
    """
    api, servers = _overview_api(project_root, PYTHON)
    symbols_by_file = {str(Path("src") / f"module_{i:02d}.py"): [] for i in range(30)}
    for relative_path in ("src/sub/b.py", "src/util/c.py"):
        symbols_by_file[str(Path(relative_path))] = []
    _set_overview(servers[PYTHON], symbols_by_file)

    full_result = api.count_symbols("src").represent()
    assert not full_result.startswith("The answer is too long")
    assert [child["path"] for child in json.loads(full_result)["children"]] == ["src/sub", "src/util"] + [
        f"src/module_{i:02d}.py" for i in range(30)
    ]

    directories_result = api.count_symbols("src", max_answer_chars=len(full_result) - 1).represent()
    message, directories = directories_result.split("\n", 1)
    assert message.startswith("The answer is too long")
    assert json.loads(directories) == {
        "path": "src",
        "files": 32,
        "counts_by_depth": [0, 0],
        "children": [
            {"path": "src/sub", "files": 1, "counts_by_depth": [0, 0]},
            {"path": "src/util", "files": 1, "counts_by_depth": [0, 0]},
        ],
    }

    totals_result = api.count_symbols("src", max_answer_chars=len(directories_result) - 1).represent()
    message, totals = totals_result.split("\n", 1)
    assert message.startswith("The answer is too long")
    assert json.loads(totals) == {"path": "src", "files": 32, "counts_by_depth": [0, 0]}


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_count_symbols_directory_equals_symbols_in_directory_overview(project_root: Path, depth: int) -> None:
    """
    Scenario: symbol counts and a full symbol overview of the same directory with the same depth
    Expected: for every depth level, the counts equal the number of symbols actually contained in the overview,
        for the directory as a whole as well as for each file
    """
    api, servers = _overview_api(project_root, PYTHON)
    _use_python_symbols(servers)

    entry = api.count_symbols("src", depth=depth).entry
    overview = json.loads(api.get_symbols_overview("src", depth=depth, max_answer_chars=100_000).represent())

    # the overview comprises the direct files and all files below the direct subdirectories
    direct_file_children = [child for child in entry.children if not child.is_directory]
    assert set(child.relative_path for child in direct_file_children) <= set(overview)
    assert entry.file_count == len(overview)
    assert sum(child.file_count for child in entry.children) == entry.file_count
    assert list(entry.counts.counts_by_depth) == [
        sum(_count_symbols(file_overview, level) for file_overview in overview.values()) for level in range(depth + 1)
    ]
    for child in direct_file_children:
        assert list(child.counts.counts_by_depth) == [_count_symbols(overview[child.relative_path], level) for level in range(depth + 1)]


def test_overview_and_counts_reject_nonexistent_path(project_root: Path) -> None:
    """
    Scenario: requesting a symbol overview resp. symbol counts for a path that does not exist
    Expected: a FileNotFoundError in both cases
    """
    api, servers = _overview_api(project_root, PYTHON)

    with pytest.raises(FileNotFoundError, match="does_not_exist.py does not exist in the project"):
        api.get_symbols_overview("does_not_exist.py")
    with pytest.raises(FileNotFoundError, match="does_not_exist.py does not exist in the project"):
        api.count_symbols("does_not_exist.py")
    servers[PYTHON].request_overview.assert_not_called()


def test_overview_and_counts_reject_unsupported_file(project_root: Path) -> None:
    """
    Scenario: requesting a symbol overview resp. symbol counts for an existing file no language server supports
    Expected: the same ValueError in both cases; the language server is not queried
    """
    api, servers = _overview_api(project_root, PYTHON)

    with pytest.raises(ValueError, match="Cannot extract symbols from file notes.md"):
        api.get_symbols_overview("notes.md")
    with pytest.raises(ValueError, match="Cannot extract symbols from file notes.md"):
        api.count_symbols("notes.md")
    servers[PYTHON].request_overview.assert_not_called()


def test_count_symbols_is_a_default_enabled_symbolic_read_tool() -> None:
    """
    Scenario: the tool registry
    Expected: count_symbols is registered, enabled by default and a symbolic read operation
    """
    registered_tool = ToolRegistry().get_registered_tool_by_name("count_symbols")

    assert registered_tool.tool_class is CountSymbolsTool
    assert not registered_tool.is_optional
    assert registered_tool.has_marker(ToolMarkerSymbolicRead)


def test_count_symbols_is_excluded_in_jetbrains_mode() -> None:
    """
    Scenario: the internal mode active with the JetBrains backend
    Expected: the count_symbols tool is excluded, as the backend provides no symbol counts
    """
    assert "count_symbols" in SerenaAgentMode.from_name_internal("jetbrains").excluded_tools


def test_count_symbols_facade_method_corresponds_to_count_symbols_tool() -> None:
    """
    Scenario: the facade method count_symbols
    Expected: it corresponds to the count_symbols tool
    """
    method_info = get_facade_method_info(LspApi.count_symbols)

    assert method_info is not None
    assert method_info.get_corresponding_tool_name() == "count_symbols"


@contextmanager
def _python_project_api(project_root: Path) -> Iterator[LspApi]:
    """Activates the given temporary project with a real Python language server and provides the LSP facade for it."""
    (project_root / ".serena").mkdir()
    (project_root / ".serena" / "project.yml").write_text("project_name: overview-test\nlanguage_servers: [python]\n", encoding="utf-8")
    agent = SerenaAgent(project=str(project_root), serena_config=create_default_serena_config())
    try:
        agent.execute_task(lambda: None)
        yield LspApi(agent)
    finally:
        agent.on_shutdown()


@pytest.mark.python
class TestDirectoryOverviewWithLanguageServer:
    """Integration tests for directory symbol overviews and counts with a real Python language server"""

    @pytest.fixture
    def project(self, tmp_path: Path) -> Path:
        root = tmp_path / "project"
        (root / "pkg" / "sub").mkdir(parents=True)
        (root / ".git").mkdir()
        (root / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
        (root / "pkg" / "mod.py").write_text("class Mod:\n    def run(self):\n        pass\n", encoding="utf-8")
        (root / "pkg" / "sub" / "deep.py").write_text("def deep():\n    return 2\n", encoding="utf-8")
        (root / ".git" / "hook.py").write_text("def hook():\n    pass\n", encoding="utf-8")
        return root

    def test_get_symbols_overview_directory_contains_files_in_subdirectories(self, project: Path) -> None:
        """
        Scenario: a directory with a file and a subdirectory containing another file
        Expected: the overview contains the symbols of both files, keyed by file path
        """
        with _python_project_api(project) as api:
            result = json.loads(api.get_symbols_overview("pkg").represent())

        assert result == {"pkg/mod.py": {"Class": ["Mod"]}, "pkg/sub/deep.py": {"Function": ["deep"]}}

    def test_get_symbols_overview_and_count_symbols_root_path_cover_whole_project(self, project: Path) -> None:
        """
        Scenario: the project root is passed as relative path
        Expected: the overview and the counts comprise all files of the project
        """
        with _python_project_api(project) as api:
            overview = json.loads(api.get_symbols_overview(".").represent())
            counts = json.loads(api.count_symbols(".").represent())

        assert overview == {
            "main.py": {"Function": ["main"]},
            "pkg/mod.py": {"Class": ["Mod"]},
            "pkg/sub/deep.py": {"Function": ["deep"]},
        }
        assert counts == {
            "path": ".",
            "files": 3,
            "counts_by_depth": [3, 4],
            "children": [
                {"path": "pkg", "files": 2, "counts_by_depth": [2, 3]},
                {"path": "main.py", "files": 1, "counts_by_depth": [1, 1]},
            ],
        }

    def test_get_symbols_overview_and_count_symbols_nonexistent_path_raises_error(self, project: Path) -> None:
        """
        Scenario: a path that does not exist in the project
        Expected: a FileNotFoundError for the overview as well as for the counts
        """
        with _python_project_api(project) as api:
            with pytest.raises(FileNotFoundError, match="does not exist in the project"):
                api.get_symbols_overview("missing")
            with pytest.raises(FileNotFoundError, match="does not exist in the project"):
                api.count_symbols("missing")

    def test_get_symbols_overview_and_count_symbols_ignored_path_raises_error(self, project: Path) -> None:
        """
        Scenario: an ignored directory containing a source file
        Expected: a ValueError for the overview as well as for the counts
        """
        with _python_project_api(project) as api:
            with pytest.raises(ValueError, match="ignored"):
                api.get_symbols_overview(".git")
            with pytest.raises(ValueError, match="ignored"):
                api.count_symbols(".git")

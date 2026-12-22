from pathlib import Path
from unittest.mock import MagicMock

import pytest

from serena.jetbrains.jetbrains_types import SymbolDTO, SymbolDTOKey
from serena.project import Project
from serena.symbol import (
    LanguageServerSymbol,
    LanguageServerSymbolRetriever,
    NamePathComponent,
    NamePathMatcher,
    SymbolCountEntry,
    SymbolCounts,
)
from solidlsp.ls_types import SymbolKind
from test.solidlsp.conftest import PYTHON_BACKEND_LANGUAGES


class TestSymbolNameMatching:
    def _create_assertion_error_message(
        self,
        name_path_pattern: str,
        name_path_components: list[NamePathComponent],
        is_substring_match: bool,
        expected_result: bool,
        actual_result: bool,
    ) -> str:
        """Helper to create a detailed error message for assertions."""
        qnp_repr = "/".join(map(str, name_path_components))

        return (
            f"Pattern '{name_path_pattern}' (substring: {is_substring_match}) vs "
            f"Name path components {name_path_components} (as '{qnp_repr}'). "
            f"Expected: {expected_result}, Got: {actual_result}"
        )

    @pytest.mark.parametrize(
        "name_path_pattern, symbol_name_path_parts, is_substring_match, expected",
        [
            # Exact matches, anywhere in the name (is_substring_match=False)
            pytest.param("foo", ["foo"], False, True, id="'foo' matches 'foo' exactly (simple)"),
            pytest.param("foo/", ["foo"], False, True, id="'foo/' matches 'foo' exactly (simple)"),
            pytest.param("foo", ["bar", "foo"], False, True, id="'foo' matches ['bar', 'foo'] exactly (simple, last element)"),
            pytest.param("foo", ["foobar"], False, False, id="'foo' does not match 'foobar' exactly (simple)"),
            pytest.param(
                "foo", ["bar", "foobar"], False, False, id="'foo' does not match ['bar', 'foobar'] exactly (simple, last element)"
            ),
            pytest.param(
                "foo", ["path", "to", "foo"], False, True, id="'foo' matches ['path', 'to', 'foo'] exactly (simple, last element)"
            ),
            # Exact matches, absolute patterns (is_substring_match=False)
            pytest.param("/foo", ["foo"], False, True, id="'/foo' matches ['foo'] exactly (absolute simple)"),
            pytest.param("/foo", ["foo", "bar"], False, False, id="'/foo' does not match ['foo', 'bar'] (absolute simple, len mismatch)"),
            pytest.param("/foo", ["bar"], False, False, id="'/foo' does not match ['bar'] (absolute simple, name mismatch)"),
            pytest.param(
                "/foo", ["bar", "foo"], False, False, id="'/foo' does not match ['bar', 'foo'] (absolute simple, position mismatch)"
            ),
            # Substring matches, anywhere in the name (is_substring_match=True)
            pytest.param("foo", ["foobar"], True, True, id="'foo' matches 'foobar' as substring (simple)"),
            pytest.param("foo", ["bar", "foobar"], True, True, id="'foo' matches ['bar', 'foobar'] as substring (simple, last element)"),
            pytest.param(
                "foo", ["barfoo"], True, True, id="'foo' matches 'barfoo' as substring (simple)"
            ),  # This was potentially ambiguous before
            pytest.param("foo", ["baz"], True, False, id="'foo' does not match 'baz' as substring (simple)"),
            pytest.param("foo", ["bar", "baz"], True, False, id="'foo' does not match ['bar', 'baz'] as substring (simple, last element)"),
            pytest.param("foo", ["my_foobar_func"], True, True, id="'foo' matches 'my_foobar_func' as substring (simple)"),
            pytest.param(
                "foo",
                ["ClassA", "my_foobar_method"],
                True,
                True,
                id="'foo' matches ['ClassA', 'my_foobar_method'] as substring (simple, last element)",
            ),
            pytest.param("foo", ["my_bar_func"], True, False, id="'foo' does not match 'my_bar_func' as substring (simple)"),
            # Substring matches, absolute patterns (is_substring_match=True)
            pytest.param("/foo", ["foobar"], True, True, id="'/foo' matches ['foobar'] as substring (absolute simple)"),
            pytest.param("/foo/", ["foobar"], True, True, id="'/foo/' matches ['foobar'] as substring (absolute simple, last element)"),
            pytest.param("/foo", ["barfoobaz"], True, True, id="'/foo' matches ['barfoobaz'] as substring (absolute simple)"),
            pytest.param(
                "/foo", ["foo", "bar"], True, False, id="'/foo' does not match ['foo', 'bar'] as substring (absolute simple, len mismatch)"
            ),
            pytest.param("/foo", ["bar"], True, False, id="'/foo' does not match ['bar'] (absolute simple, no substr)"),
            pytest.param(
                "/foo", ["bar", "foo"], True, False, id="'/foo' does not match ['bar', 'foo'] (absolute simple, position mismatch)"
            ),
            pytest.param(
                "/foo/", ["bar", "foo"], True, False, id="'/foo/' does not match ['bar', 'foo'] (absolute simple, position mismatch)"
            ),
        ],
    )
    def test_match_simple_name(self, name_path_pattern, symbol_name_path_parts, is_substring_match, expected):
        """Tests matching for simple names (no '/' in pattern)."""
        symbol_name_path_components = [NamePathComponent(part) for part in symbol_name_path_parts]
        result = NamePathMatcher(name_path_pattern, is_substring_match).matches_reversed_components(reversed(symbol_name_path_components))
        error_msg = self._create_assertion_error_message(name_path_pattern, symbol_name_path_parts, is_substring_match, expected, result)
        assert result == expected, error_msg

    @pytest.mark.parametrize(
        "name_path_pattern, symbol_name_path_parts, is_substring_match, expected",
        [
            # --- Relative patterns (suffix matching) ---
            # Exact matches, relative patterns (is_substring_match=False)
            pytest.param("bar/foo", ["bar", "foo"], False, True, id="R: 'bar/foo' matches ['bar', 'foo'] exactly"),
            pytest.param("bar/foo", ["mod", "bar", "foo"], False, True, id="R: 'bar/foo' matches ['mod', 'bar', 'foo'] exactly (suffix)"),
            pytest.param(
                "bar/foo", ["bar", "foo", "baz"], False, False, id="R: 'bar/foo' does not match ['bar', 'foo', 'baz'] (pattern shorter)"
            ),
            pytest.param("bar/foo", ["bar"], False, False, id="R: 'bar/foo' does not match ['bar'] (pattern longer)"),
            pytest.param("bar/foo", ["baz", "foo"], False, False, id="R: 'bar/foo' does not match ['baz', 'foo'] (first part mismatch)"),
            pytest.param("bar/foo", ["bar", "baz"], False, False, id="R: 'bar/foo' does not match ['bar', 'baz'] (last part mismatch)"),
            pytest.param("bar/foo", ["foo"], False, False, id="R: 'bar/foo' does not match ['foo'] (pattern longer)"),
            pytest.param(
                "bar/foo", ["other", "foo"], False, False, id="R: 'bar/foo' does not match ['other', 'foo'] (first part mismatch)"
            ),
            pytest.param(
                "bar/foo", ["bar", "otherfoo"], False, False, id="R: 'bar/foo' does not match ['bar', 'otherfoo'] (last part mismatch)"
            ),
            # Substring matches, relative patterns (is_substring_match=True)
            pytest.param("bar/foo", ["bar", "foobar"], True, True, id="R: 'bar/foo' matches ['bar', 'foobar'] as substring"),
            pytest.param(
                "bar/foo", ["mod", "bar", "foobar"], True, True, id="R: 'bar/foo' matches ['mod', 'bar', 'foobar'] as substring (suffix)"
            ),
            pytest.param("bar/foo", ["bar", "bazfoo"], True, True, id="R: 'bar/foo' matches ['bar', 'bazfoo'] as substring"),
            pytest.param("bar/fo", ["bar", "foo"], True, True, id="R: 'bar/fo' matches ['bar', 'foo'] as substring"),  # codespell:ignore
            pytest.param("bar/foo", ["bar", "baz"], True, False, id="R: 'bar/foo' does not match ['bar', 'baz'] (last no substr)"),
            pytest.param(
                "bar/foo", ["baz", "foobar"], True, False, id="R: 'bar/foo' does not match ['baz', 'foobar'] (first part mismatch)"
            ),
            pytest.param(
                "bar/foo", ["bar", "my_foobar_method"], True, True, id="R: 'bar/foo' matches ['bar', 'my_foobar_method'] as substring"
            ),
            pytest.param(
                "bar/foo",
                ["mod", "bar", "my_foobar_method"],
                True,
                True,
                id="R: 'bar/foo' matches ['mod', 'bar', 'my_foobar_method'] as substring (suffix)",
            ),
            pytest.param(
                "bar/foo",
                ["bar", "another_method"],
                True,
                False,
                id="R: 'bar/foo' does not match ['bar', 'another_method'] (last no substr)",
            ),
            pytest.param(
                "bar/foo",
                ["other", "my_foobar_method"],
                True,
                False,
                id="R: 'bar/foo' does not match ['other', 'my_foobar_method'] (first part mismatch)",
            ),
            pytest.param("bar/f", ["bar", "foo"], True, True, id="R: 'bar/f' matches ['bar', 'foo'] as substring"),
            # Exact matches, absolute patterns (is_substring_match=False)
            pytest.param("/bar/foo", ["bar", "foo"], False, True, id="A: '/bar/foo' matches ['bar', 'foo'] exactly"),
            pytest.param(
                "/bar/foo", ["bar", "foo", "baz"], False, False, id="A: '/bar/foo' does not match ['bar', 'foo', 'baz'] (pattern shorter)"
            ),
            pytest.param("/bar/foo", ["bar"], False, False, id="A: '/bar/foo' does not match ['bar'] (pattern longer)"),
            pytest.param("/bar/foo", ["baz", "foo"], False, False, id="A: '/bar/foo' does not match ['baz', 'foo'] (first part mismatch)"),
            pytest.param(
                "/bar/foo",
                ["baz", "bar", "foo"],
                False,
                False,
                id="A: '/bar/foo' does not match ['baz', 'bar', 'foo'] (only suffix match for abs pattern)",
            ),
            pytest.param("/bar/foo", ["bar", "baz"], False, False, id="A: '/bar/foo' does not match ['bar', 'baz'] (last part mismatch)"),
            # Substring matches (is_substring_match=True)
            pytest.param("/bar/foo", ["bar", "foobar"], True, True, id="A: '/bar/foo' matches ['bar', 'foobar'] as substring"),
            pytest.param("/bar/foo", ["bar", "bazfoo"], True, True, id="A: '/bar/foo' matches ['bar', 'bazfoo'] as substring"),
            pytest.param("/bar/fo", ["bar", "foo"], True, True, id="A: '/bar/fo' matches ['bar', 'foo'] as substring"),  # codespell:ignore
            pytest.param("/bar/foo", ["bar", "baz"], True, False, id="A: '/bar/foo' does not match ['bar', 'baz'] (last no substr)"),
            pytest.param(
                "/bar/foo", ["baz", "foobar"], True, False, id="A: '/bar/foo' does not match ['baz', 'foobar'] (first part mismatch)"
            ),
        ],
    )
    def test_match_name_path_pattern_path_len_2(self, name_path_pattern, symbol_name_path_parts, is_substring_match, expected):
        """Tests matching for qualified names (e.g. 'module/class/func')."""
        symbol_name_path_components = [NamePathComponent(part) for part in symbol_name_path_parts]
        result = NamePathMatcher(name_path_pattern, is_substring_match).matches_reversed_components(reversed(symbol_name_path_components))
        error_msg = self._create_assertion_error_message(name_path_pattern, symbol_name_path_parts, is_substring_match, expected, result)
        assert result == expected, error_msg

    @pytest.mark.parametrize(
        "name_path_pattern, symbol_name_path_components, expected",
        [
            pytest.param(
                "bar/foo",
                [NamePathComponent("bar"), NamePathComponent("foo", 0)],
                True,
                id="R: 'bar/foo' matches ['bar', 'foo'] with overload_index=0",
            ),
            pytest.param(
                "bar/foo",
                [NamePathComponent("bar"), NamePathComponent("foo", 1)],
                True,
                id="R: 'bar/foo' matches ['bar', 'foo'] with overload_index=1",
            ),
            pytest.param(
                "bar/foo[0]",
                [NamePathComponent("bar"), NamePathComponent("foo", 0)],
                True,
                id="R: 'bar/foo[0]' matches ['bar', 'foo'] with overload_index=0",
            ),
            pytest.param(
                "bar/foo[1]",
                [NamePathComponent("bar"), NamePathComponent("foo", 0)],
                False,
                id="R: 'bar/foo[1]' does not match ['bar', 'foo'] with overload_index=0",
            ),
            pytest.param(
                "bar/foo", [NamePathComponent("bar", 0), NamePathComponent("foo")], True, id="R: 'bar/foo' matches ['bar[0]', 'foo']"
            ),
            pytest.param(
                "bar/foo", [NamePathComponent("bar", 0), NamePathComponent("foo", 1)], True, id="R: 'bar/foo' matches ['bar[0]', 'foo[1]']"
            ),
            pytest.param(
                "bar[0]/foo", [NamePathComponent("bar", 0), NamePathComponent("foo")], True, id="R: 'bar[0]/foo' matches ['bar[0]', 'foo']"
            ),
            pytest.param(
                "bar[0]/foo[1]",
                [NamePathComponent("bar", 0), NamePathComponent("foo", 1)],
                True,
                id="R: 'bar[0]/foo[1]' matches ['bar[0]', 'foo[1]']",
            ),
            pytest.param(
                "bar[0]/foo[1]",
                [NamePathComponent("bar", 1), NamePathComponent("foo", 0)],
                False,
                id="R: 'bar[0]/foo[1]' does not match ['bar[1]', 'foo[0]']",
            ),
        ],
    )
    def test_match_name_path_pattern_with_overload_idx(self, name_path_pattern, symbol_name_path_components, expected):
        """Tests matching for qualified names (e.g. 'module/class/func')."""
        matcher = NamePathMatcher(name_path_pattern, False)
        result = matcher.matches_reversed_components(reversed(symbol_name_path_components))
        error_msg = self._create_assertion_error_message(name_path_pattern, symbol_name_path_components, False, expected, result)
        assert result == expected, error_msg


@pytest.mark.python
class TestLanguageServerSymbolRetriever:
    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_request_info(self, project_with_ls: Project):
        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)
        create_user_method_symbol = symbol_retriever.find("UserService/create_user", within_relative_path="test_repo/services.py")[0]
        create_user_method_symbol_info = symbol_retriever.request_info_for_symbol(create_user_method_symbol)
        assert "Create a new user and store it" in create_user_method_symbol_info


class TestSymbolDictTypes:
    @staticmethod
    def check_key_type(dict_type: type, key_type: type):
        """
        :param dict_type: a TypedDict type
        :param key_type: the corresponding key type (Literal[...]) that the dict should have for keys
        """
        dict_type_keys = dict_type.__annotations__.keys()
        assert len(dict_type_keys) == len(key_type.__args__), (  # type: ignore
            f"Expected {len(key_type.__args__)} keys in {dict_type}, but got {len(dict_type_keys)}"  # type: ignore
        )
        for expected_key in key_type.__args__:  # type: ignore
            assert expected_key in dict_type_keys, f"Expected key '{expected_key}' not found in {dict_type}"

    def test_ls_symbol_dict_type(self):
        self.check_key_type(LanguageServerSymbol.OutputDict, LanguageServerSymbol.OutputDictKey)

    def test_jb_symbol_dict_type(self):
        self.check_key_type(SymbolDTO, SymbolDTOKey)


def _make_mock_symbols(count: int, *, relative_path: str = "test_repo/services.py") -> list[MagicMock]:
    symbols: list[MagicMock] = []
    for i in range(count):
        sym = MagicMock()
        sym.relative_path = relative_path
        sym.line = i + 1
        sym.column = 0
        sym.symbol_root = {}
        symbols.append(sym)
    return symbols


@pytest.mark.python
class TestHoverBudget:
    """Tests for symbol_info_budget time budget behavior."""

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_budget_not_exceeded_all_lookups_performed(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """With a large budget, all hover lookups are performed."""
        # Create symbol retriever with a mock agent that has large budget
        project_with_ls.serena_config.symbol_info_budget = 10.0
        project_with_ls.project_config.symbol_info_budget = 10.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls
        call_count = 0

        def counting_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            return f"info:{line}:{column}"

        monkeypatch.setattr(symbol_retriever, "_request_info", counting_request_info)

        # Create mock symbols with unique (line, col) pairs
        symbols = _make_mock_symbols(3)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # All 3 symbols should have info (no budget exceeded)
        assert call_count == 3
        assert all(info is not None for info in result.values())
        assert len(result) == 3

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_budget_exceeded_partial_info(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """With a small budget, hover lookups stop and remaining symbols get None info."""
        project_with_ls.serena_config.symbol_info_budget = 0.1
        project_with_ls.project_config.symbol_info_budget = 0.1

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls and simulate 0.05s per call
        call_count = 0
        simulated_time = [0.0]

        def slow_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            # Simulate each hover taking 0.05s
            simulated_time[0] += 0.05
            return f"info:{line}:{column}"

        # Mock perf_counter to return simulated time for hover duration
        def mock_perf_counter():
            return simulated_time[0]

        monkeypatch.setattr(symbol_retriever, "_request_info", slow_request_info)
        monkeypatch.setattr("serena.symbol.perf_counter", mock_perf_counter)

        # Create 5 mock symbols with unique (line, col) pairs
        symbols = _make_mock_symbols(5)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # Budget is 0.1s, each call takes 0.05s, so only 2 calls should succeed
        # After 2 calls: 0.1s >= 0.1s budget, remaining 3 should be skipped
        assert call_count == 2
        assert len(result) == 5

        # First 2 symbols should have info, last 3 should be None
        result_list = list(result.values())
        assert result_list[0] is not None
        assert result_list[1] is not None
        assert result_list[2] is None
        assert result_list[3] is None
        assert result_list[4] is None

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_budget_zero_means_unlimited(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """With budget=0, all hover lookups proceed (no early stopping)."""
        project_with_ls.serena_config.symbol_info_budget = 0.0
        project_with_ls.project_config.symbol_info_budget = 0.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls
        call_count = 0

        def counting_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            return f"info:{line}:{column}"

        monkeypatch.setattr(symbol_retriever, "_request_info", counting_request_info)

        # Create mock symbols
        symbols = _make_mock_symbols(5)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # All 5 symbols should be looked up (no budget limit)
        assert call_count == 5
        assert all(info is not None for info in result.values())

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_project_budget_overrides_global(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """Project-level budget overrides global budget."""
        # Create symbol retriever with global budget 10.0 but project budget 0.05
        project_with_ls.project_config.symbol_info_budget = 0.05
        project_with_ls.serena_config.symbol_info_budget = 10.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls and simulate time
        call_count = 0
        simulated_time = [0.0]

        def slow_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            simulated_time[0] += 0.03
            return f"info:{line}:{column}"

        def mock_perf_counter():
            return simulated_time[0]

        monkeypatch.setattr(symbol_retriever, "_request_info", slow_request_info)
        monkeypatch.setattr("serena.symbol.perf_counter", mock_perf_counter)

        # Create 5 mock symbols
        symbols = _make_mock_symbols(5)

        symbol_retriever.request_info_for_symbol_batch(symbols)

        # Project budget is 0.05s, each call takes 0.03s
        # Budget check happens BEFORE starting a new call:
        # - Before call 1: spent=0 < 0.05, proceed, spent becomes 0.03
        # - Before call 2: spent=0.03 < 0.05, proceed, spent becomes 0.06
        # - Before call 3: spent=0.06 >= 0.05, skip
        # So 2 calls succeed (proving project budget 0.05 overrode global 10.0)
        assert call_count == 2

    @pytest.mark.parametrize("project_with_ls", PYTHON_BACKEND_LANGUAGES, indirect=True)
    def test_project_null_inherits_global(self, project_with_ls: Project, monkeypatch: pytest.MonkeyPatch):
        """When project budget is None, global budget is used."""
        # Create symbol retriever with project budget=None (inherit global)
        project_with_ls.project_config.symbol_info_budget = None
        project_with_ls.serena_config.symbol_info_budget = 10.0

        symbol_retriever = LanguageServerSymbolRetriever(project_with_ls)

        # Track _request_info calls
        call_count = 0

        def counting_request_info(file_path, line, column, **kwargs):
            nonlocal call_count
            call_count += 1
            return f"info:{line}:{column}"

        monkeypatch.setattr(symbol_retriever, "_request_info", counting_request_info)

        # Create 3 mock symbols
        symbols = _make_mock_symbols(3)

        result = symbol_retriever.request_info_for_symbol_batch(symbols)

        # Global budget is 10s, all 3 should succeed
        assert call_count == 3
        assert all(info is not None for info in result.values())


def _symbol(name: str, kind: SymbolKind, *children: dict) -> dict:
    """A synthetic unified symbol information with the given children."""
    return {"name": name, "kind": kind, "children": list(children)}


def _not_low_level(symbol: LanguageServerSymbol) -> bool:
    return not symbol.is_low_level()


def _count_symbol_dicts(symbol_dict: dict) -> int:
    """The number of symbol dictionaries in a rendered symbol tree."""
    return 1 + sum(_count_symbol_dicts(child) for child in symbol_dict.get("children", []))


# a synthetic symbol tree with nested classes, methods, fields, variables and constants
_OUTER_CLASS = _symbol(
    "Outer",
    SymbolKind.Class,
    _symbol(
        "Inner",
        SymbolKind.Class,
        _symbol("deep_method", SymbolKind.Method, _symbol("local_variable", SymbolKind.Variable)),
        _symbol("INNER_CONSTANT", SymbolKind.Constant),
    ),
    _symbol("outer_method", SymbolKind.Method),
    _symbol("outer_field", SymbolKind.Field),
    _symbol("OUTER_CONSTANT", SymbolKind.Constant),
)
_TOP_LEVEL_FUNCTION = _symbol("top_level_function", SymbolKind.Function, _symbol("nested_function", SymbolKind.Function))
_TOP_LEVEL_VARIABLE = _symbol("TOP_LEVEL_VARIABLE", SymbolKind.Variable)
_SYMBOL_TREES = (_OUTER_CLASS, _TOP_LEVEL_FUNCTION, _TOP_LEVEL_VARIABLE)


class TestSymbolCounts:
    def test_add_two_counts_sums_each_depth_level(self) -> None:
        """Scenario: adding two symbol counts. Expected: the counts are summed depth level by depth level."""
        assert SymbolCounts((1, 2, 3)) + SymbolCounts((10, 20, 30)) == SymbolCounts((11, 22, 33))

    def test_add_zeros_to_counts_leaves_counts_unchanged(self) -> None:
        """Scenario: adding zero counts to symbol counts and vice versa. Expected: the symbol counts are unchanged."""
        counts = SymbolCounts((3, 5))

        assert SymbolCounts.zeros(2) + counts == counts
        assert counts + SymbolCounts.zeros(2) == counts

    def test_zeros_with_three_levels_is_three_zero_entries(self) -> None:
        """Scenario: creating zero counts for three depth levels. Expected: three zero entries."""
        assert SymbolCounts.zeros(3).counts_by_depth == (0, 0, 0)


class TestCountSymbolsByDepth:
    @pytest.mark.parametrize("max_depth", [0, 1, 2])
    @pytest.mark.parametrize("with_predicate", [False, True], ids=["all_children", "without_low_level_children"])
    def test_count_symbols_by_depth_symbol_tree_matches_to_dict(self, max_depth: int, with_predicate: bool) -> None:
        """
        Scenario: symbol trees with nested classes, methods, variables and constants, counted up to the given maximum depth
        Expected: for every depth level, the count equals the number of symbol dictionaries `to_dict` actually produces
        """
        child_inclusion_predicate = _not_low_level if with_predicate else None

        for symbol_root in _SYMBOL_TREES:
            symbol = LanguageServerSymbol(symbol_root)
            actual_counts = tuple(
                _count_symbol_dicts(symbol.to_dict(depth=depth, name=True, kind=True, child_inclusion_predicate=child_inclusion_predicate))
                for depth in range(max_depth + 1)
            )

            assert symbol.count_symbols_by_depth(max_depth, child_inclusion_predicate).counts_by_depth == actual_counts

    def test_count_symbols_by_depth_without_predicate_counts_all_children(self) -> None:
        """
        Scenario: counting the symbols of the synthetic tree without a child inclusion predicate
        Expected: all children are counted at every depth level
        """
        counts = LanguageServerSymbol(_OUTER_CLASS).count_symbols_by_depth(2)

        assert counts.counts_by_depth == (1, 5, 7)

    def test_count_symbols_by_depth_with_predicate_skips_low_level_children(self) -> None:
        """
        Scenario: counting the symbols of the synthetic tree with the overview's predicate
        Expected: fields, variables and constants below the top level are not counted
        """
        counts = LanguageServerSymbol(_OUTER_CLASS).count_symbols_by_depth(2, _not_low_level)

        assert counts.counts_by_depth == (1, 3, 4)

    @pytest.mark.parametrize(
        "kind",
        [SymbolKind.Class, SymbolKind.Function, SymbolKind.Method, SymbolKind.Variable, SymbolKind.Constant, SymbolKind.Field],
    )
    def test_count_symbols_by_depth_top_level_symbol_of_any_kind_is_counted(self, kind: SymbolKind) -> None:
        """
        Scenario: a top-level symbol of a low-level kind with a predicate that would exclude such children
        Expected: the top-level symbol is counted anyway
        """
        counts = LanguageServerSymbol(_symbol("symbol", kind)).count_symbols_by_depth(1, _not_low_level)

        assert counts.counts_by_depth == (1, 1)

    @pytest.mark.parametrize("max_depth", [0, 1, 2, 3])
    def test_count_symbols_by_depth_result_covers_levels_up_to_max_depth(self, max_depth: int) -> None:
        """
        Scenario: counting symbols up to a maximum depth
        Expected: the result has one entry for each depth level from 0 to the maximum depth
        """
        counts = LanguageServerSymbol(_OUTER_CLASS).count_symbols_by_depth(max_depth)

        assert len(counts.counts_by_depth) == max_depth + 1


def _symbols(*symbol_roots: dict) -> list[LanguageServerSymbol]:
    return [LanguageServerSymbol(symbol_root) for symbol_root in symbol_roots]


class TestSymbolCountEntry:
    def test_from_symbols_by_file_directory_has_subtree_totals_and_direct_children(self) -> None:
        """
        Scenario: symbols of files in a directory tree, counted for the root of the tree
        Expected: the totals cover the whole tree; the direct subdirectories (first, with their subtree totals and without
            children) and the direct files are reported, each sorted by path ignoring case
        """
        symbols_by_file = {
            "src/Zed/e.py": _symbols(_symbol("e", SymbolKind.Function)),
            "src/a.py": _symbols(_symbol("a", SymbolKind.Class, _symbol("a_method", SymbolKind.Method))),
            "src/sub/deep/d.py": _symbols(
                _symbol("d", SymbolKind.Class, _symbol("d_method", SymbolKind.Method), _symbol("d_variable", SymbolKind.Variable))
            ),
            "src/sub/b.py": _symbols(_symbol("b", SymbolKind.Class), _symbol("c", SymbolKind.Class)),
        }

        entry = SymbolCountEntry.from_symbols_by_file("src", symbols_by_file, max_depth=1, child_inclusion_predicate=_not_low_level)

        assert entry == SymbolCountEntry(
            relative_path="src",
            is_directory=True,
            file_count=4,
            counts=SymbolCounts((5, 7)),
            children=(
                SymbolCountEntry("src/sub", True, 2, SymbolCounts((3, 4)), ()),
                SymbolCountEntry("src/Zed", True, 1, SymbolCounts((1, 1)), ()),
                SymbolCountEntry("src/a.py", False, 1, SymbolCounts((1, 2)), ()),
            ),
        )

    @pytest.mark.parametrize("root_path", ["", "."], ids=["empty", "dot"])
    def test_from_symbols_by_file_root_path_is_dot_with_top_level_children(self, root_path: str) -> None:
        """
        Scenario: counting the symbols of the project root, given as empty path or as "."
        Expected: the entry's path is "." and the top-level directories and files are the direct children
        """
        symbols_by_file = {
            "main.py": _symbols(_symbol("main", SymbolKind.Function)),
            "pkg/mod.py": _symbols(_symbol("mod", SymbolKind.Class)),
        }

        entry = SymbolCountEntry.from_symbols_by_file(root_path, symbols_by_file, max_depth=1, child_inclusion_predicate=_not_low_level)

        assert entry == SymbolCountEntry(
            relative_path=".",
            is_directory=True,
            file_count=2,
            counts=SymbolCounts((2, 2)),
            children=(
                SymbolCountEntry("pkg", True, 1, SymbolCounts((1, 1)), ()),
                SymbolCountEntry("main.py", False, 1, SymbolCounts((1, 1)), ()),
            ),
        )

    def test_from_symbols_by_file_file_is_single_entry_without_children(self) -> None:
        """
        Scenario: the requested path is one of the files
        Expected: a single file entry without children
        """
        symbols_by_file = {"src/a.py": _symbols(_symbol("a", SymbolKind.Class, _symbol("a_method", SymbolKind.Method)))}

        entry = SymbolCountEntry.from_symbols_by_file("./src/a.py", symbols_by_file, max_depth=1, child_inclusion_predicate=_not_low_level)

        assert entry == SymbolCountEntry("src/a.py", False, 1, SymbolCounts((1, 2)), ())

    def test_from_symbols_by_file_without_files_has_zero_counts(self) -> None:
        """
        Scenario: no symbols were found for the requested directory
        Expected: no files, zero counts and no children
        """
        entry = SymbolCountEntry.from_symbols_by_file("src/empty", {}, max_depth=1, child_inclusion_predicate=_not_low_level)

        assert entry == SymbolCountEntry("src/empty", True, 0, SymbolCounts((0, 0)), ())

    def test_from_symbols_by_file_normalizes_os_specific_paths(self) -> None:
        """
        Scenario: the requested directory and the file paths use the operating system's path separators
        Expected: all paths in the result use "/" as separator and have no trailing separator
        """
        os_path = lambda *components: str(Path(*components))
        symbols_by_file = {
            os_path("src", "a.py"): _symbols(_symbol("a", SymbolKind.Function)),
            os_path("src", "sub", "b.py"): _symbols(_symbol("b", SymbolKind.Function)),
        }

        entry = SymbolCountEntry.from_symbols_by_file(
            os_path("src"), symbols_by_file, max_depth=0, child_inclusion_predicate=_not_low_level
        )

        assert entry.relative_path == "src"
        assert [child.relative_path for child in entry.children] == ["src/sub", "src/a.py"]

    def test_from_symbols_by_file_file_not_below_requested_path_is_direct_file_child(self) -> None:
        """
        Scenario: a file is reported with a path that is not below the requested directory (as happens for a symlinked
            directory, which language servers report by its target)
        Expected: the file is a direct file child at its reported path and is included in the totals
        """
        symbols_by_file = {"target/source.py": _symbols(_symbol("source_function", SymbolKind.Function))}

        entry = SymbolCountEntry.from_symbols_by_file("alias", symbols_by_file, max_depth=0, child_inclusion_predicate=_not_low_level)

        assert entry == SymbolCountEntry(
            relative_path="alias",
            is_directory=True,
            file_count=1,
            counts=SymbolCounts((1,)),
            children=(SymbolCountEntry("target/source.py", False, 1, SymbolCounts((1,)), ()),),
        )

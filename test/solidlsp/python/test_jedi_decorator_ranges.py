"""
Tests for the extension of symbol ranges to decorators in the Jedi language server.
"""

from copy import deepcopy
from pathlib import Path

import pytest

from solidlsp import SolidLanguageServer, ls_types
from solidlsp.ls_config import LanguageServerId
from test.conftest import get_pytest_markers, start_ls_context

SOURCE = """\
@dec
class C: key = 123


@(
    dec
)
def target():
    pass


class Outer:
    @first
    # comment
    @second(
        1
    )
    async def method(self):
        pass

    def plain(self):
        pass
"""


def _start(symbol: ls_types.UnifiedSymbolInformation) -> tuple[int, int]:
    start = symbol["location"]["range"]["start"]
    return start["line"], start["character"]


@pytest.mark.parametrize("ls_id", [pytest.param(LanguageServerId.PYTHON_JEDI, marks=get_pytest_markers(LanguageServerId.PYTHON_JEDI))])
class TestJediDecoratorRanges:
    @pytest.fixture
    def jedi_ls(self, ls_id: LanguageServerId, tmp_path: Path):
        (tmp_path / "sample.py").write_text(SOURCE, encoding="utf-8")
        with start_ls_context(ls_id, repo_path=str(tmp_path), solidlsp_dir=tmp_path / ".solidlsp") as ls:
            yield ls

    def test_ranges_start_at_first_decorator(self, jedi_ls: SolidLanguageServer) -> None:
        symbols = {s["name"]: s for s in jedi_ls.request_document_symbols("sample.py").iter_symbols()}

        assert _start(symbols["C"]) == (0, 0)
        assert _start(symbols["target"]) == (4, 0)  # the `@`, not the decorator expression on the next line
        assert _start(symbols["method"]) == (12, 4)

        # symbols which are not decorated themselves are unaffected, even on the line of a decorated definition
        assert _start(symbols["key"]) == (1, 9)
        assert _start(symbols["Outer"]) == (11, 0)
        assert _start(symbols["plain"]) == (20, 4)

        assert symbols["target"]["body"].get_text() == "@(\n    dec\n)\ndef target():\n    pass"
        for symbol in symbols.values():
            assert symbol["range"] == symbol["location"]["range"]

    def test_raw_symbols_are_not_modified(self, jedi_ls: SolidLanguageServer) -> None:
        with jedi_ls.open_file("sample.py") as file_buffer:
            raw_symbols = jedi_ls._get_raw_document_symbols("sample.py", file_data=file_buffer)
            assert raw_symbols is not None
            raw_ranges = [deepcopy(s["range"]) for s in raw_symbols]
            jedi_ls.request_document_symbols("sample.py", file_buffer=file_buffer)
            assert [s["range"] for s in raw_symbols] == raw_ranges
            assert raw_ranges[0]["start"]["line"] == 1  # as returned by the language server

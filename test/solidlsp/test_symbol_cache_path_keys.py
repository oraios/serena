"""Keep transport document identity separate from caller-spelled symbol locations."""

import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from solidlsp.ls import SolidLanguageServer
from solidlsp.ls_process import LanguageServerInterface

FORWARD = "matlab/src/+aa/db.m"
BACKWARD = "matlab\\src\\+aa\\db.m"
RANGE = {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}


class _BareServer(SolidLanguageServer):
    def _create_base_initialize_params(self):
        raise NotImplementedError

    def _start_server(self) -> None:
        raise NotImplementedError


def _server(tmp_path: Path, fixtures: dict, windows_paths: bool = False):
    ls = object.__new__(_BareServer)
    ls.repository_root_path = str(tmp_path)
    ls._encoding = "utf-8"
    ls.language_id = "matlab"
    ls.server_started = True
    ls.open_file_buffers = {}
    ls._raw_document_symbols_cache = {}
    ls._raw_document_symbols_cache_is_modified = False
    ls._document_symbols_cache = {}
    ls._document_symbols_cache_is_modified = False
    events = []
    responses = []

    def record_event(kind, params):
        uri = params["textDocument"]["uri"]
        events.append((kind, uri))
        if kind == "symbols":
            response = deepcopy(fixtures[uri])
            responses.append(response)
            return response
        return None

    ls.server = cast(
        LanguageServerInterface,
        SimpleNamespace(
            notify=SimpleNamespace(
                did_open_text_document=lambda params: record_event("open", params),
                did_close_text_document=lambda params: record_event("close", params),
            ),
            send=SimpleNamespace(document_symbol=lambda params: record_event("symbols", params)),
        ),
    )

    if windows_paths and os.name != "nt":
        # emulate Windows separator aliases at the filesystem boundary on POSIX runners
        open_file = ls.open_file
        resolve_uri = ls._resolve_file_uri
        ls.open_file = lambda path, open_in_ls=True: open_file(path.replace("\\", "/"), open_in_ls)
        ls._resolve_file_uri = lambda path: resolve_uri(path.replace("\\", "/"))

    return ls, events, responses


@pytest.mark.parametrize("first,second", [(FORWARD, BACKWARD), (BACKWARD, FORWARD)])
@pytest.mark.parametrize("hierarchical", [False, True])
def test_symbol_queries_reuse_the_transport_but_preserve_each_relative_path(
    tmp_path: Path, first: str, second: str, hierarchical: bool
) -> None:
    source = tmp_path / FORWARD
    source.parent.mkdir(parents=True)
    source.write_text("function x()\n", encoding="utf-8")
    uri = source.as_uri()
    if hierarchical:
        root = {
            "name": "root",
            "kind": 12,
            "range": RANGE,
            "selectionRange": RANGE,
            "children": [{"name": "child", "kind": 13, "range": RANGE, "selectionRange": RANGE}],
        }
    else:
        root = {"name": "root", "kind": 12, "location": {"uri": uri, "range": RANGE}}

    raw_response = [root]
    ls, events, responses = _server(tmp_path, {uri: raw_response}, windows_paths=True)
    a = ls.request_document_symbols(first)
    b = ls.request_document_symbols(second)

    assert [s["location"]["relativePath"] for s in a.iter_symbols()] == [first] * (2 if hierarchical else 1)
    assert [s["location"]["relativePath"] for s in b.iter_symbols()] == [second] * (2 if hierarchical else 1)
    assert ls.request_document_symbols(first) is a
    assert ls.request_document_symbols(second) is b
    assert events == [("open", uri), ("symbols", uri), ("close", uri)]
    assert responses == [raw_response]


@pytest.mark.skipif(os.name == "nt", reason="backslash is a path separator on Windows")
def test_backslash_in_a_posix_filename_does_not_alias_another_file(tmp_path: Path) -> None:
    nested = tmp_path / FORWARD
    literal = tmp_path / BACKWARD
    nested.parent.mkdir(parents=True)
    for source in (nested, literal):
        source.write_text("function x()\n", encoding="utf-8")
    ls, events, _ = _server(
        tmp_path,
        {
            nested.as_uri(): [{"name": "nested", "kind": 12, "range": RANGE, "selectionRange": RANGE}],
            literal.as_uri(): [{"name": "literal", "kind": 12, "range": RANGE, "selectionRange": RANGE}],
        },
    )

    assert ls.request_document_symbols(FORWARD).root_symbols[0]["name"] == "nested"
    assert ls.request_document_symbols(BACKWARD).root_symbols[0]["name"] == "literal"
    assert [uri for kind, uri in events if kind == "symbols"] == [nested.as_uri(), literal.as_uri()]

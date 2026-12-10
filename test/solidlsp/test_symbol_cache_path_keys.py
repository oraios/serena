r"""Document-symbol caches must key by the normalized relative path.

On Windows the same file can be queried as `matlab/src/+aa/db.m` and as
`matlab\\src\\+aa\\db.m`; keying the caches by the verbatim string stores two
entries for one file and re-sends didOpen/documentSymbol/didClose per lookup.
"""

from contextlib import contextmanager
from types import SimpleNamespace

from solidlsp.ls import DocumentSymbols, SolidLanguageServer

FORWARD = "matlab/src/+aa/db.m"
BACKWARD = "matlab\\src\\+aa\\db.m"


class _BareServer(SolidLanguageServer):
    def _create_base_initialize_params(self):
        raise NotImplementedError

    def _start_server(self) -> None:
        raise NotImplementedError


def _bare_server() -> _BareServer:
    server = object.__new__(_BareServer)
    server._raw_document_symbols_cache = {}
    server._raw_document_symbols_cache_is_modified = False
    server._document_symbols_cache = {}
    server._document_symbols_cache_is_modified = False
    fake_fd = SimpleNamespace(content_hash="abc123")

    @contextmanager
    def fake_open_context(relative_file_path, file_buffer=None, open_in_ls=True):
        yield fake_fd

    server._open_file_context = fake_open_context  # type: ignore[method-assign]
    return server


def test_raw_document_symbols_cache_unifies_path_separators() -> None:
    server = _bare_server()
    calls: list[str] = []

    def fake_request(relative_file_path, file_data=None):
        calls.append(relative_file_path)
        return ["symbol"]

    server._request_raw_document_symbols = fake_request  # type: ignore[method-assign]

    first = server._get_raw_document_symbols(FORWARD, None)
    second = server._get_raw_document_symbols(BACKWARD, None)

    assert first == ["symbol"]
    assert second == first
    assert len(calls) == 1


def test_document_symbols_cache_unifies_path_separators() -> None:
    server = _bare_server()
    calls: list[str] = []

    def fake_build(relative_file_path, file_buffer=None):
        calls.append(relative_file_path)
        return DocumentSymbols(root_symbols=[object()])  # type: ignore[list-item]

    server._build_document_symbols_from_raw_symbols = fake_build  # type: ignore[method-assign]

    first = server.request_document_symbols(FORWARD)
    second = server.request_document_symbols(BACKWARD)

    assert second is first
    assert len(calls) == 1

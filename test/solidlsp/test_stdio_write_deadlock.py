# SPDX-License-Identifier: MIT

import logging
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import StdioLanguageServer
from solidlsp.lsp_protocol_handler.server import ProcessLaunchInfo

_FAKE_SERVER = textwrap.dedent(
    """
    import json, sys, time

    def send(obj):
        body = json.dumps(obj).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
        sys.stdout.buffer.flush()

    time.sleep(1.0)
    send({"jsonrpc": "2.0", "id": 1, "method": "window/workDoneProgress/create", "params": {"token": "x"}})
    for _ in range(2000):
        send({"jsonrpc": "2.0", "method": "$/progress", "params": {"token": "x", "value": {"message": "y" * 4096}}})
    while sys.stdin.buffer.read(65536):
        pass
    """
)


@pytest.fixture()
def server(tmp_path: Path) -> Iterator[StdioLanguageServer]:
    """A started server that, before reading its stdin, sends a request the client does not handle and then fills its stdout pipe."""
    script = tmp_path / "fake_ls.py"
    script.write_text(_FAKE_SERVER)
    server = StdioLanguageServer(
        ProcessLaunchInfo(cmd=[sys.executable, "-u", str(script)]),
        ls_id=LanguageServerId.RUST,
        determine_log_level=lambda _line: logging.DEBUG,
    )
    server.start()
    process = server._process
    yield server
    # killing first unblocks a write stuck in the deadlock, which would otherwise hang stop()
    if process is not None:
        process._popen.kill()
    server.stop(timeout=1.0)


def test_large_notification_does_not_deadlock_with_server_request(server: StdioLanguageServer) -> None:
    """#2329: a write larger than the pipe buffer must complete while the server sends a request and fills its stdout."""
    params = {"textDocument": {"uri": "file:///x/app.rs", "languageId": "rust", "version": 0, "text": "x" * 3_000_000}}
    sender = threading.Thread(target=server.notify.did_open_text_document, args=(params,), daemon=True)

    sender.start()
    sender.join(timeout=15)

    assert not sender.is_alive()

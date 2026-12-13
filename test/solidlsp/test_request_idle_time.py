"""Unit tests: ``LanguageServerInterface.get_request_idle_time`` reports request activity, including requests in progress.

No language markers: these use a local test double and run in catch-all.
"""

import logging
import threading
import time

from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_process import LanguageServerInterface


class _ManuallyAnsweredServer(LanguageServerInterface):
    """Test double that leaves each request pending until the test answers it."""

    def __init__(self, request_timeout: float | None = None) -> None:
        super().__init__(LanguageServerId.PYTHON, lambda _line: logging.INFO, request_timeout=request_timeout)
        self.request_sent = threading.Event()
        self._request_ids: list[int] = []

    def is_running(self) -> bool:
        return True

    def _start(self) -> None:
        pass

    def _stop(self, timeout: float) -> None:
        pass

    def _send_payload(self, payload: dict) -> None:
        self._request_ids.append(payload["id"])
        self.request_sent.set()

    def answer_pending_request(self) -> None:
        self._pending_requests.pop(self._request_ids.pop(0)).on_result({})


def _send_request_in_thread(server: _ManuallyAnsweredServer) -> threading.Thread:
    def send_request() -> None:
        try:
            server.send_request("textDocument/hover")
        except TimeoutError:
            pass

    thread = threading.Thread(target=send_request, daemon=True)
    thread.start()
    assert server.request_sent.wait(timeout=5)
    return thread


def test_request_idle_time_is_unset_before_any_request() -> None:
    assert _ManuallyAnsweredServer().get_request_idle_time() is None


def test_request_idle_time_is_zero_while_a_request_is_in_progress_and_counts_from_its_completion() -> None:
    server = _ManuallyAnsweredServer()
    thread = _send_request_in_thread(server)
    time.sleep(0.2)

    assert server.get_request_idle_time() == 0

    server.answer_pending_request()
    thread.join(timeout=5)
    time.sleep(0.2)
    idle_time = server.get_request_idle_time()

    assert idle_time is not None and 0.2 <= idle_time < 2


def test_timed_out_request_is_no_longer_in_progress() -> None:
    server = _ManuallyAnsweredServer(request_timeout=0.1)
    thread = _send_request_in_thread(server)
    thread.join(timeout=5)

    idle_time = server.get_request_idle_time()

    assert idle_time is not None and idle_time > 0

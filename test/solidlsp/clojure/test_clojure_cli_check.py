import subprocess

import pytest

from solidlsp.language_servers import clojure_lsp


@pytest.mark.clojure
def test_failing_spath_is_reported_as_unusable_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def run_command(cmd: list, capture_output: bool = True) -> subprocess.CompletedProcess:
        if "-Spath" in cmd:
            raise subprocess.CalledProcessError(99, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="-Aaliases")

    monkeypatch.setattr(clojure_lsp.shutil, "which", lambda _: "clojure")
    monkeypatch.setattr(clojure_lsp, "run_command", run_command)

    with pytest.raises(RuntimeError, match="-Spath"):
        clojure_lsp.verify_clojure_cli()

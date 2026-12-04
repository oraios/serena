import subprocess

import pytest

from solidlsp.language_servers import clojure_lsp


@pytest.mark.clojure
@pytest.mark.parametrize("failing_arg", ["--help", "-Spath"])
def test_non_zero_exit_is_reported_as_unusable_cli(monkeypatch: pytest.MonkeyPatch, failing_arg: str) -> None:
    def subprocess_run(cmd: list, check: bool = False, **_: object) -> subprocess.CompletedProcess:
        if failing_arg not in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="-Aaliases")
        if check:
            raise subprocess.CalledProcessError(99, cmd)
        return subprocess.CompletedProcess(cmd, 99, stdout="")

    monkeypatch.setattr(clojure_lsp.shutil, "which", lambda _: "clojure")
    monkeypatch.setattr(clojure_lsp, "subprocess_run", subprocess_run)

    with pytest.raises(RuntimeError):
        clojure_lsp.verify_clojure_cli()

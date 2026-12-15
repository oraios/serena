# SPDX-License-Identifier: MIT

import os
from pathlib import Path

import pytest

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.settings import SolidLSPSettings


def test_launch_chooses_newest_complete_vscode_matlab_extension(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("MATLAB_EXTENSION_PATH", raising=False)
    monkeypatch.setattr("shutil.which", lambda _: "node")
    extensions = tmp_path / ".vscode" / "extensions"
    for version in ("1.3.9", "1.3.16", "1.4", "1.12.0", "1.3.99-invalid"):
        script = extensions / f"mathworks.language-matlab-{version}" / "server" / "out" / "index.js"
        script.parent.mkdir(parents=True)
        script.touch()
    (extensions / "mathworks.language-matlab-99.0.0").mkdir()
    listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path: sorted(listdir(path), reverse=True) if Path(path) == extensions else listdir(path))
    provider = MatlabLanguageServer.DependencyProvider(SolidLSPSettings.CustomLSSettings({}), str(tmp_path / "resources"))

    command = provider.create_launch_command()

    assert command[0] == "node"
    assert Path(command[1]) == extensions / "mathworks.language-matlab-1.12.0" / "server" / "out" / "index.js"
    assert command[2] == "--stdio"

    configured = MatlabLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"matlab_extension_version": "1.3.9"}), str(tmp_path / "resources")
    )
    assert Path(configured.create_launch_command()[1]) == extensions / "mathworks.language-matlab-1.3.9" / "server" / "out" / "index.js"

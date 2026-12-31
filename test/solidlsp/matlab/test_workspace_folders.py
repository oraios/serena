# SPDX-License-Identifier: MIT

from pathlib import Path
from unittest.mock import Mock, patch

from solidlsp.language_servers.matlab_language_server import MatlabLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerId
from solidlsp.settings import SolidLSPSettings


def test_matlab_workspace_request_includes_additional_folders(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    source = root / "shared code"
    source.mkdir(parents=True)
    config = LanguageServerConfig(ls_id=LanguageServerId.MATLAB, additional_workspace_folders=[".", "shared code"])
    settings = SolidLSPSettings(
        solidlsp_dir=str(tmp_path / "global"),
        project_data_path=str(tmp_path / "project"),
        ls_specific_settings={LanguageServerId.MATLAB: {"matlab_path": str(tmp_path)}},
    )

    # capture both sides of the workspace handshake without launching MATLAB
    with patch.object(MatlabLanguageServer.DependencyProvider, "create_launch_command", return_value=["node"]):
        server = MatlabLanguageServer(config, str(root), settings)
    transport = Mock()
    transport.send.initialize.return_value = {"capabilities": {"textDocumentSync": 1}}
    handlers = {}
    transport.on_request.side_effect = handlers.__setitem__
    server.server = transport
    server.server_ready.set()
    server._start_server()

    expected = [{"uri": path.resolve().as_uri(), "name": path.name} for path in (root, source)]
    assert transport.send.initialize.call_args.args[0]["workspaceFolders"] == expected
    assert handlers["workspace/workspaceFolders"](None) == expected

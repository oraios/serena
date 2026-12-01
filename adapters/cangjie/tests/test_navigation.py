# SPDX-License-Identifier: MIT
from pathlib import Path

from solidlsp import SolidLanguageServer
from solidlsp.ls_config import LanguageServerConfig, LanguageServerRegistry
from solidlsp.settings import SolidLSPSettings


def test_cross_file_navigation(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    declaration = project / "answer.cj"
    declaration.write_text("package sample\nfunc answer(): Int64 { 42 }\n", encoding="utf-8")
    caller = project / "caller.cj"
    caller.write_text("package sample\nfunc caller(): Int64 { answer() }\n", encoding="utf-8")

    server_id = LanguageServerRegistry.get_instance().resolve("cangjie")
    server = SolidLanguageServer.create(
        LanguageServerConfig(server_id, is_project_trusted=False),
        str(project),
        timeout=15,
        solidlsp_settings=SolidLSPSettings(solidlsp_dir=str(tmp_path / "settings"), project_data_path=str(tmp_path / "data")),
    )
    with server.start_server_context():
        symbols = server.request_document_symbols(caller.name)
        assert any(symbol["name"] == "caller" for symbol in symbols.iter_symbols())
        definitions = server.request_definition(caller.name, 1, 23)
        assert any(location["uri"] == declaration.as_uri() for location in definitions)
        references = server.request_references(declaration.name, 1, 5)
        assert any(location["uri"] == caller.as_uri() for location in references)

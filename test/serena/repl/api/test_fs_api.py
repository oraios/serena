"""
Tests for the file system facade API.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from serena.agent import SerenaAgent
from serena.analytics import ReplFacadeMethodUsageStats
from serena.config.serena_config import LineEnding, SerenaConfig
from serena.project import Project
from serena.repl.api.fs_api import FsApi
from serena.repl.facade import ApiScope, Facade


@pytest.fixture
def project(tmp_path: Path) -> Project:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = foo(1)\ny = foo(2)\nz = 3\n", encoding="utf-8")
    (tmp_path / "src" / "b.txt").write_text("foo in text\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# readme\n", encoding="utf-8")
    return Project.load(str(tmp_path), serena_config=SerenaConfig(gui_log_window=False, web_dashboard=False))


@pytest.fixture
def api(project: Project) -> Iterator[FsApi]:
    agent = SerenaAgent(serena_config=project.serena_config)
    try:
        with agent.active_project_context(project):
            yield FsApi(agent)
    finally:
        agent.on_shutdown()


def test_facade_exposes_file_operations(api: FsApi) -> None:
    facade = Facade.from_api(api, ApiScope(), stats=ReplFacadeMethodUsageStats())
    assert facade.name == "fs"
    assert set(facade.enabled_method_names) == {"read_file", "create_text_file", "list_dir", "find_file", "search_for_pattern"}
    assert {name for name in facade.enabled_method_names if facade.get_method(name).info.can_edit} == {"create_text_file"}


def test_read_file(api: FsApi) -> None:
    content = api.read_file("src/a.py")
    assert content.lines == ["x = foo(1)", "y = foo(2)", "z = 3", ""]
    assert content.represent() == content.text

    assert api.read_file("src/a.py", start_line=1, end_line=1).text == "y = foo(2)"
    assert api.read_file("src/a.py", start_line=-2).lines == ["z = 3", ""]


def test_read_file_of_undecodable_file_does_not_fail(api: FsApi, project: Project) -> None:
    # a project file whose bytes are not valid in the project's encoding is still readable, as
    # documented for Serena's file reading, instead of failing with a decoding error
    (Path(project.project_root) / "src" / "cp1252.py").write_bytes(b"# \xe9\nx = 2\n")

    lines = api.read_file("src/cp1252.py").lines
    assert len(lines) == 3 and lines[1:] == ["x = 2", ""]


def test_read_file_of_utf16_file_uses_detected_encoding(api: FsApi, project: Project) -> None:
    (Path(project.project_root) / "src" / "utf16.py").write_bytes("# utf-16 file\nx = 3\n".encode("utf-16"))

    assert api.read_file("src/utf16.py").text == "# utf-16 file\nx = 3\n"


def test_create_text_file(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    api = FsApi(file_editing_agent)
    result = api.create_text_file("sub/new.txt", "hello\n")
    assert "new.txt" in result
    assert (tmp_path / "sub" / "new.txt").read_text(encoding="utf-8") == "hello\n"

    result = api.create_text_file("sub/new.txt", "changed\n")
    assert "Overwrote" in result
    assert (tmp_path / "sub" / "new.txt").read_text(encoding="utf-8") == "changed\n"

    with pytest.raises(ValueError, match="outside the project root"):
        api.create_text_file("../outside.txt", "nope")


def test_create_text_file_preserves_existing_content_on_encode_error(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    api = FsApi(file_editing_agent)
    target = tmp_path / "existing.txt"
    target.write_text("original content\n", encoding="latin-1")
    file_editing_agent.get_active_project_or_raise().project_config.encoding = "latin-1"

    with pytest.raises(UnicodeEncodeError):
        api.create_text_file("existing.txt", "hello \u2014 world\n")

    assert target.read_text(encoding="latin-1") == "original content\n"


def test_create_text_file_crlf_does_not_double_cr(file_editing_agent: SerenaAgent, tmp_path: Path) -> None:
    api = FsApi(file_editing_agent)
    file_editing_agent.get_active_project_or_raise().line_ending = LineEnding.CRLF
    api.create_text_file("crlf.txt", "a\r\nb\r\n")

    target = tmp_path / "crlf.txt"
    assert target.read_bytes() == b"a\r\nb\r\n"
    assert api.read_file("crlf.txt").text == "a\nb\n"


def test_list_dir_and_find_file(api: FsApi) -> None:
    listing = api.list_dir(".", recursive=True)
    assert "src" in listing.dirs
    assert {"src/a.py", "src/b.txt", "README.md"} <= {f.replace("\\", "/") for f in listing.files}
    assert '"dirs"' in listing.represent() and '"files"' in listing.represent()

    with pytest.raises(FileNotFoundError):
        api.list_dir("missing", recursive=False)

    assert [f.replace("\\", "/") for f in api.find_file("*.py", ".")] == ["src/a.py"]


@pytest.mark.parametrize("relative_path, error", [("missing", FileNotFoundError), ("src/a.py", NotADirectoryError)])
def test_list_dir_and_find_file_require_directory(api: FsApi, relative_path: str, error: type[OSError]) -> None:
    with pytest.raises(error, match=relative_path):
        api.list_dir(relative_path, recursive=True)
    with pytest.raises(error, match=relative_path):
        api.find_file("*.py", relative_path)


def test_search_for_pattern(api: FsApi) -> None:
    matches = api.search_for_pattern("foo", relative_path="src")
    assert len(matches) == 3
    assert {m.source_file_path.replace("\\", "/") for m in matches.matches} == {"src/a.py", "src/b.txt"}  # type: ignore

    # restricting to code files excludes the text file; the rendering maps files to matched lines
    code_matches = api.search_for_pattern("foo", restrict_search_to_code_files=True)
    assert all(m.source_file_path.endswith("a.py") for m in code_matches.matches)  # type: ignore
    assert "foo(1)" in code_matches.represent()

import json
import pickle
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from serena.hooks import (
    HookClient,
    PostToolUseResetSymbolicToolCounterHook,
    PreToolUseAutoApproveSerenaHook,
    PreToolUseHook,
    PreToolUseRemindAboutSymbolicToolsHook,
    SessionEndCleanupHook,
    hook_commands,
)

ToolUseCounter = PreToolUseRemindAboutSymbolicToolsHook.ToolUseCounter


def _make_stdin(data: dict) -> StringIO:
    return StringIO(json.dumps(data))


def _base_input(
    tool_name: str = "grep_search",
    session_id: str = "test-session-123",
    tool_input: dict | None = None,
) -> dict:
    return {
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_input": tool_input if tool_input is not None else {"query": "foo"},
    }


def _post_tool_use_input(
    tool_name: str,
    session_id: str = "test-session-123",
    tool_response: dict | None = None,
) -> dict:
    """Build a Codex-shaped PostToolUse payload, with ``tool_response`` carrying the MCP
    ``tools/call`` result shape (``isError`` per the MCP spec).
    """
    return {
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_response": tool_response if tool_response is not None else {"content": [], "isError": False},
    }


def _grok_input(
    tool_name: str,
    tool_input: dict | None = None,
    session_id: str = "grok-session-123",
) -> dict:
    """Build a Grok PreToolUse payload using its real camelCase envelope."""
    return {
        "hookEventName": "pre_tool_use",
        "sessionId": session_id,
        "toolName": tool_name,
        "toolInput": tool_input if tool_input is not None else {},
        "toolInputTruncated": False,
        "permissionMode": "bypassPermissions",
    }


def _read_input(tool_name: str = "read", session_id: str = "test-session-123", file_path: str = "src/foo.py") -> dict:
    """Build a hook payload for a read-style tool call against a file."""
    return {
        "session_id": session_id,
        "tool_name": tool_name,
        "tool_input": {"file_path": file_path},
    }


def _codex_prompt_input(permission_mode: str | None, permission_mode_key: str = "permission_mode") -> dict:
    data = {
        "session_id": "codex-plan-context",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "Plan this change",
    }
    if permission_mode is not None:
        data[permission_mode_key] = permission_mode
    return data


def _codex_tool_input(
    tool_name: str,
    permission_mode: str | None,
    session_id: str = "codex-plan-guard",
) -> dict:
    data = {
        "session_id": session_id,
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {},
    }
    if permission_mode is not None:
        data["permission_mode"] = permission_mode
    return data


def _execute_remind_hook(client: HookClient, payload: dict, tmp_path: Path) -> None:
    with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
        PreToolUseRemindAboutSymbolicToolsHook(client).execute()


def _make_remind_hook(client: HookClient = HookClient.CLAUDE_CODE) -> PreToolUseRemindAboutSymbolicToolsHook:
    """Build a remind hook instance so its output-data builders can be exercised directly."""
    with patch("sys.stdin", _make_stdin(_base_input())):
        return PreToolUseRemindAboutSymbolicToolsHook(client)


def _assert_grok_native_allow(output: str, reason_fragment: str) -> dict:
    result = json.loads(output)
    assert result["decision"] == "allow"
    assert reason_fragment in result["reason"].lower()
    assert "hookSpecificOutput" not in result
    return result


class TestHookClientDetection:
    """Tests for the --client option propagation."""

    def test_claude_code_client(self, tmp_path: Path):
        stdin_data = _base_input()
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)
        assert hook._client == HookClient.CLAUDE_CODE

    def test_vscode_client(self, tmp_path: Path):
        stdin_data = _base_input()
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.VSCODE)
        assert hook._client == HookClient.VSCODE

    def test_grok_client(self, tmp_path: Path):
        stdin_data = _grok_input("grep", {"pattern": "foo", "path": "."})
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
        assert hook._client == HookClient.GROK

    def test_zcode_client(self, tmp_path: Path):
        stdin_data = _base_input()
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.ZCODE)
        assert hook._client == HookClient.ZCODE


class TestPreToolUseRemindAboutSerenaHook:
    """Tests for the PreToolUse hook that nudges the agent toward symbolic tools."""

    def test_missing_tool_name_raises(self, tmp_path: Path):
        stdin_data = {"session_id": "s1"}
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            with pytest.raises(ValueError, match="Tool name is required"):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)

    def test_missing_session_id_raises(self, tmp_path: Path):
        stdin_data = {"tool_name": "grep"}
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            with pytest.raises(ValueError, match="Session ID is required"):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)

    def test_grep_tool_detection_claude_code(self, tmp_path: Path):
        """Claude Code uses the exact tool name ``Grep`` (lowercased to ``grep``)."""
        for name, expected in [("grep", True), ("grep_search", False), ("mcp_grep", False), ("read", False)]:
            with patch("sys.stdin", _make_stdin(_base_input(tool_name=name))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)
            assert hook.is_grep_call() == expected, f"is_grep_tool() wrong for {name} (claude-code)"

    def test_grep_tool_detection_zcode(self, tmp_path: Path):
        """ZCode is grouped with Claude Code / CodeBuddy: exact tool name ``grep``."""
        for name, expected in [("grep", True), ("grep_search", False), ("mcp_grep", False), ("read", False)]:
            with patch("sys.stdin", _make_stdin(_base_input(tool_name=name))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.ZCODE)
            assert hook.is_grep_call() == expected, f"is_grep_tool() wrong for {name} (zcode)"

    def test_grep_tool_detection_non_claude_code(self, tmp_path: Path):
        """Non-Claude-Code clients fall back to substring matching to cover verbose tool names."""
        for name, expected in [("grep_search", True), ("mcp_grep", True), ("read_file", False), ("serena_find", False)]:
            with patch("sys.stdin", _make_stdin(_base_input(tool_name=name))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.VSCODE)
            assert hook.is_grep_call() == expected, f"is_grep_tool() wrong for {name} (vscode)"

    def test_grep_tool_detection_codex_shell_commands(self, tmp_path: Path):
        """Codex shell-command tools are classified by the command embedded in their payload."""
        cases = [
            ("exec_command", {"cmd": "rg -n foo README.md"}, True),
            ("functions.shell_command", {"command": "rg -n foo README.md"}, True),
            ("functions.shell_command", {"command": "Get-Content README.md"}, False),
        ]
        for tool_name, tool_input, expected in cases:
            with (
                patch("sys.stdin", _make_stdin(_base_input(tool_name=tool_name, tool_input=tool_input))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX)
            assert hook.is_grep_call() == expected, f"is_grep_tool() wrong for {tool_name} / {tool_input}"

    def test_grep_tool_detection_grok(self, tmp_path: Path):
        """Grok uses ``grep`` for its search tool and ``run_terminal_command`` for shell commands."""
        cases = [
            ("grep", {"pattern": "foo", "path": "."}, True),
            ("grep_search", {"pattern": "foo", "path": "."}, False),
            ("run_terminal_command", {"command": "rg -n foo README.md"}, True),
            ("run_terminal_command", {"command": "cat README.md"}, False),
        ]
        for tool_name, tool_input, expected in cases:
            with (
                patch("sys.stdin", _make_stdin(_grok_input(tool_name=tool_name, tool_input=tool_input))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
            assert hook.is_grep_call() == expected, f"is_grep_tool() wrong for {tool_name} / {tool_input}"

    def test_grok_camel_case_payload_detection(self, tmp_path: Path):
        """Grok emits camelCase ``toolName`` / ``toolInput`` payload keys."""
        grep_payload = _grok_input("grep", {"pattern": "foo", "path": "."})
        with patch("sys.stdin", _make_stdin(grep_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            grep_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
        assert grep_hook.is_grep_call() is True
        assert grep_hook.is_read_file_call() is False

        read_payload = _grok_input("read_file", {"target_file": "src/foo.py"})
        with patch("sys.stdin", _make_stdin(read_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            read_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
        assert read_hook.is_read_file_call() is True
        assert read_hook.is_read_code_file_call() is True
        assert read_hook.is_grep_call() is False

    def test_read_file_tool_detection_claude_code(self, tmp_path: Path):
        """Claude Code uses the exact tool name ``Read`` (lowercased to ``read``)."""
        for name, expected in [("read", True), ("mcp__serena__read_file", True), ("grep", False), ("serena_search_for_pattern", False)]:
            with (
                patch("sys.stdin", _make_stdin(_read_input(tool_name=name))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)
            assert hook.is_read_file_call() == expected, f"is_read_file_tool() wrong for {name} (claude-code)"

    def test_read_file_tool_detection_zcode(self, tmp_path: Path):
        """ZCode is grouped with Claude Code / CodeBuddy: exact tool name ``read``."""
        for name, expected in [("read", True), ("mcp__serena__read_file", True), ("grep", False), ("serena_search_for_pattern", False)]:
            with (
                patch("sys.stdin", _make_stdin(_read_input(tool_name=name))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.ZCODE)
            assert hook.is_read_file_call() == expected, f"is_read_file_tool() wrong for {name} (zcode)"

    def test_read_file_tool_detection_non_claude_code(self, tmp_path: Path):
        """Non-Claude-Code clients accept any read-style verb (``read``/``view``/``open``/``show``)
        combined with ``file``.
        """
        cases = [
            # canonical names
            ("read_file", True),
            ("readFile", True),
            # alternative read verbs used by other agents/editors
            ("view_file", True),
            ("open_file", True),
            ("show_file", True),
            # negatives: no "file", or "file" without a read verb, or modifying verbs
            ("grep_search", False),
            ("file_writer", False),
            ("write_file", False),
            ("edit_file", False),
        ]
        for name, expected in cases:
            with (
                patch("sys.stdin", _make_stdin(_read_input(tool_name=name))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.VSCODE)
            assert hook.is_read_file_call() == expected, f"is_read_file_tool() wrong for {name} (vscode)"

    def test_read_non_code_file_counts_as_file_read(self, tmp_path: Path):
        """A ``Read`` call against a non-source file still counts as a file read."""
        payload = _read_input(tool_name="read", file_path="notes/todo.txt")
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)
        assert hook.is_read_call() is True
        assert hook.is_read_file_call() is True
        assert hook.is_read_code_file_call() is False

    def test_read_code_file_detection(self, tmp_path: Path):
        """Only source-like read targets count for the code-read reminder."""
        cases = [
            (HookClient.CLAUDE_CODE, _read_input(tool_name="read", file_path="README.md"), False),
            (HookClient.CLAUDE_CODE, _read_input(tool_name="read", file_path="src/foo.py"), True),
            (HookClient.CODEX, _base_input("functions.shell_command", tool_input={"command": "Get-Content README.md"}), False),
            (HookClient.CODEX, _base_input("functions.shell_command", tool_input={"command": "Get-Content src/foo.py"}), True),
        ]
        for client, payload, expected in cases:
            with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                hook = PreToolUseRemindAboutSymbolicToolsHook(client)
            assert hook.is_read_code_file_call() == expected, f"is_read_code_file_call() wrong for {client} / {payload}"

    def test_read_file_tool_detection_codex_shell_commands(self, tmp_path: Path):
        """Codex shell-command tools count PowerShell file reads, including non-code files."""
        cases = [
            ("exec_command", {"cmd": "cat README.md"}, True),
            ("functions.shell_command", {"command": "Get-Content README.md"}, True),
            ("functions.shell_command", {"command": "rg -n foo README.md"}, False),
        ]
        for tool_name, tool_input, expected in cases:
            with (
                patch("sys.stdin", _make_stdin(_base_input(tool_name=tool_name, tool_input=tool_input))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX)
            assert hook.is_read_file_call() == expected, f"is_read_file_tool() wrong for {tool_name} / {tool_input}"

    def test_read_file_tool_detection_grok(self, tmp_path: Path):
        """Grok uses ``target_file`` for direct file reads and ``command`` for shell reads."""
        cases = [
            ("read_file", {"target_file": "src/foo.py"}, True, True),
            ("read_file", {"target_file": "README.md"}, True, False),
            ("run_terminal_command", {"command": "cat src/foo.py"}, True, True),
            ("run_terminal_command", {"command": "cat README.md"}, True, False),
            ("run_terminal_command", {"command": "rg -n foo README.md"}, False, False),
        ]
        for tool_name, tool_input, expected_read, expected_code_read in cases:
            with (
                patch("sys.stdin", _make_stdin(_grok_input(tool_name=tool_name, tool_input=tool_input))),
                patch("serena.hooks.serena_home_dir", str(tmp_path)),
            ):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
            assert hook.is_read_file_call() == expected_read, f"is_read_file_tool() wrong for {tool_name} / {tool_input}"
            assert hook.is_read_code_file_call() == expected_code_read, f"is_read_code_file_call() wrong for {tool_name} / {tool_input}"

    def test_grok_edit_and_list_payloads_do_not_count_as_search_or_read(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Grok edit/list tools carry path fields but must not trigger the search/read reminder."""
        payloads = [
            _grok_input(
                "search_replace",
                {"file_path": "src/foo.py", "old_string": "old", "new_string": "new"},
                session_id="grok-edit-list",
            ),
            _grok_input("list_dir", {"target_directory": "."}, session_id="grok-edit-list"),
        ]
        for payload in payloads:
            with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
            assert hook.is_grep_call() is False
            assert hook.is_read_call() is False
            assert hook.is_read_code_file_call() is False

        for _ in range(ToolUseCounter._NON_SYMBOLIC_USES_THRESHOLD):
            for payload in payloads:
                with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                    PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK).execute()
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        ("payload", "expected_grep", "expected_read_file", "expected_read_code_file"),
        [
            (
                {
                    **_grok_input("run_terminal_command", session_id="grok-robust-string-input"),
                    "toolInput": "cat src/foo.py",
                },
                False,
                False,
                False,
            ),
            (
                {
                    key: value
                    for key, value in _grok_input("run_terminal_command", session_id="grok-robust-missing-input").items()
                    if key != "toolInput"
                },
                False,
                False,
                False,
            ),
            (_grok_input("run_terminal_command", {}, session_id="grok-robust-empty-input"), False, False, False),
            (
                {
                    **_grok_input("grep", {"pattern": "foo", "path": "."}, session_id="grok-robust-truncated-input"),
                    "toolInputTruncated": True,
                },
                True,
                False,
                False,
            ),
            (_grok_input("run_terminal_command", {"command": 123}, session_id="grok-robust-numeric-command"), False, False, False),
            (
                _grok_input("run_terminal_command", {"command": f"cat {'a' * 10000}.py"}, session_id="grok-robust-long-command"),
                False,
                True,
                True,
            ),
        ],
        ids=[
            "string-tool-input",
            "missing-tool-input",
            "empty-tool-input",
            "truncated-tool-input",
            "numeric-command",
            "long-command",
        ],
    )
    def test_grok_payload_robustness(
        self,
        payload: dict,
        expected_grep: bool,
        expected_read_file: bool,
        expected_read_code_file: bool,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        """Malformed or unusual Grok envelopes must not crash the hook."""
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
            assert hook.is_grep_call() is expected_grep
            assert hook.is_read_file_call() is expected_read_file
            assert hook.is_read_code_file_call() is expected_read_code_file
            hook.execute()

        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("client", [HookClient.CLAUDE_CODE, HookClient.CODEBUDDY, HookClient.DSH, HookClient.ZCODE])
    @pytest.mark.parametrize(
        ("command", "expected_grep", "expected_read", "expected_code_read"),
        [
            ("rg -n foo src/main.py", True, False, False),
            ("cd project && rg -n foo src/main.py", True, False, False),
            ("cd project&&ugrep foo src", True, False, False),
            ("rg 'unterminated", True, False, False),
            ("find . -name '*.py'", False, False, False),
            ("env FOO=bar cat 'src/file with spaces.py'", False, True, True),
            ("FOO=bar head -n 50 src/main.py", False, True, True),
            ("sed -n '1,200p' src/main.py", False, True, True),
            ("cat src/main.py 2>/dev/null | grep -n foo", True, True, True),
            ("cd src && cat README.md", False, True, False),
            ("ls | head -5", False, True, False),
            ("sed -i 's/foo/bar/' src/main.py", False, False, False),
        ],
        ids=[
            "rg",
            "compound-rg",
            "compound-ugrep-without-spaces",
            "malformed-quoting",
            "find",
            "env-cat-quoted-path",
            "assignment-head",
            "sed-print",
            "cat-piped-into-grep",
            "markdown-cat-in-code-dir",
            "head-on-stdin",
            "sed-in-place-edit",
        ],
    )
    def test_native_shell_tool_commands_are_classified(
        self,
        client: HookClient,
        command: str,
        expected_grep: bool,
        expected_read: bool,
        expected_code_read: bool,
        tmp_path: Path,
    ):
        """Searches and reads which clients route through their native ``Bash`` tool are classified like the dedicated tools."""
        payload = _base_input("Bash", tool_input={"command": command})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(client)

        assert hook.is_grep_call() is expected_grep
        assert hook.is_read_file_call() is expected_read
        assert hook.is_read_code_file_call() is expected_code_read

    @pytest.mark.parametrize("client", [HookClient.CLAUDE_CODE, HookClient.CODEBUDDY, HookClient.DSH, HookClient.ZCODE])
    @pytest.mark.parametrize("command", ["cat src/main.py", "rg -n foo src/main.py"], ids=["read-like", "grep-like"])
    def test_non_shell_tool_with_command_parameter_is_not_classified(self, client: HookClient, command: str, tmp_path: Path):
        """A tool which merely has a ``command`` parameter is not a shell read/search for clients with a native shell tool."""
        payload = _base_input("mcp__deploy__run_task", tool_input={"command": command, "task_name": "deploy"})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(client)

        assert hook.is_grep_call() is False
        assert hook.is_read_file_call() is False

    def test_codex_compound_shell_command_is_classified(self, tmp_path: Path):
        payload = _base_input("exec_command", tool_input={"cmd": "cd repo && rg -n foo src/main.py"})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX)

        assert hook.is_grep_call() is True

    def test_deny_output_after_threshold_bash_searches_claude_code(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Searches via Claude Code's native ``Bash`` tool trigger the same non-blocking reminder as ``Grep`` calls."""
        payload = _base_input("Bash", tool_input={"command": "cd project && rg -n foo src/main.py"})
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            _execute_remind_hook(HookClient.CLAUDE_CODE, payload, tmp_path)

        result = json.loads(capsys.readouterr().out.strip())
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "grep" in hook_output["additionalContext"].lower()

    def test_serena_tool_detection(self, tmp_path: Path):
        for name, expected in [("mcp_serena_find_symbol", True), ("serena_overview", True), ("grep_search", False)]:
            with patch("sys.stdin", _make_stdin(_base_input(tool_name=name))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE)
            assert hook.is_serena_symbolic_tool() == expected, f"is_serena_tool() wrong for {name}"

    def test_serena_tool_detection_grok_namespace(self, tmp_path: Path):
        payload = _grok_input("serena__find_symbol")
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK)
        assert hook.is_serena_symbolic_tool() is True

    def test_no_output_below_threshold(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Below the threshold, the hook should produce no output (tool is allowed)."""
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD - 1):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""

    def test_deny_output_after_threshold_greps_claude_code(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """After reaching the grep threshold, the hook should output a non-blocking reminder."""
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "grep" in hook_output["additionalContext"].lower()

    def test_deny_output_after_threshold_greps_vscode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """After reaching the grep threshold, the hook should output a non-blocking reminder for VS Code."""
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep_search"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.VSCODE).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "grep" in hook_output["additionalContext"].lower()

    def test_deny_output_after_threshold_greps_codex_shell_command(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """After reaching the grep threshold, Codex ``functions.shell_command`` emits a non-blocking reminder."""
        payload = _base_input("functions.shell_command", tool_input={"command": "rg -n foo README.md"})
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "additionalContext" not in hook_output
        assert "grep" in hook_output["permissionDecisionReason"].lower()

    def test_deny_output_after_threshold_greps_grok(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Grok expects native non-blocking ``decision`` / ``reason`` JSON, not Claude-style hookSpecificOutput."""
        payload = _grok_input("grep", {"pattern": "foo", "path": "."})
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        assert result["decision"] == "allow"
        assert "grep" in result["reason"].lower()
        assert "hookSpecificOutput" not in result

    @pytest.mark.parametrize(
        ("tool_name", "tool_input"),
        [
            ("run_terminal_command", {"command": "cat src/foo.py"}),
            ("read_file", {"target_file": "src/foo.py"}),
        ],
        ids=["shell-cat", "direct-read-file"],
    )
    def test_deny_output_after_threshold_reads_grok(
        self,
        tool_name: str,
        tool_input: dict,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        """Grok code-read reminders are emitted as native non-blocking ``decision`` / ``reason`` JSON."""
        payload = _grok_input(tool_name, tool_input, session_id=f"grok-read-{tool_name}")
        for _ in range(ToolUseCounter._READ_FILE_USES_THRESHOLD):
            _execute_remind_hook(HookClient.GROK, payload, tmp_path)

        _assert_grok_native_allow(capsys.readouterr().out.strip(), "read")

        _execute_remind_hook(HookClient.GROK, payload, tmp_path)
        assert capsys.readouterr().out == ""

    def test_non_symbolic_deny_mixed_burst_grok(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Alternating Grok grep/read calls trip the combined non-symbolic threshold only."""
        session_id = "grok-mixed-non-symbolic"
        payloads = [
            _grok_input("grep", {"pattern": "foo", "path": "."}, session_id=session_id),
            _grok_input("run_terminal_command", {"command": "cat src/foo.py"}, session_id=session_id),
            _grok_input("grep", {"pattern": "bar", "path": "."}, session_id=session_id),
            _grok_input("run_terminal_command", {"command": "cat src/bar.py"}, session_id=session_id),
        ]

        for payload in payloads:
            _execute_remind_hook(HookClient.GROK, payload, tmp_path)

        _assert_grok_native_allow(capsys.readouterr().out.strip(), "non-symbolic")

        _execute_remind_hook(HookClient.GROK, payloads[-1], tmp_path)
        assert capsys.readouterr().out == ""

    def test_grok_native_allow_and_deny_output_json(self):
        allow_output = PreToolUseHook.OutputData(permission_decision="allow", permission_decision_reason="allowed").to_json_string(
            HookClient.GROK
        )
        assert json.loads(allow_output) == {"decision": "allow"}

        deny_output = PreToolUseHook.OutputData(permission_decision="deny", permission_decision_reason="blocked").to_json_string(
            HookClient.GROK
        )
        assert json.loads(deny_output) == {"decision": "deny", "reason": "blocked"}
        assert "hookSpecificOutput" not in json.loads(deny_output)

    def test_grok_serena_tool_resets_counters(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Grok MCP tool names use ``serena__`` and must reset non-symbolic counters."""
        session_id = "grok-reset"
        grep_payload = _grok_input("grep", {"pattern": "foo", "path": "."}, session_id=session_id)
        serena_payload = _grok_input("serena__find_symbol", {"name_path": "Foo"}, session_id=session_id)

        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD - 1):
            with patch("sys.stdin", _make_stdin(grep_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK).execute()

        with patch("sys.stdin", _make_stdin(serena_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK).execute()

        with patch("sys.stdin", _make_stdin(grep_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.GROK).execute()

        assert capsys.readouterr().out == ""

    def test_deny_output_after_threshold_reads(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """After reaching the read file threshold, the hook should output a non-blocking reminder.

        ``_read_input`` supplies the direct ``file_path`` field emitted by file-read tools.
        """
        for _ in range(ToolUseCounter._READ_FILE_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_read_input("read"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "read" in hook_output["additionalContext"].lower()
        assert "files" in hook_output["additionalContext"].lower()

    def test_no_deny_after_threshold_get_content_markdown_codex(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """PowerShell ``Get-Content`` calls on markdown files do not count for the code-read reminder."""
        payload = _base_input("functions.shell_command", tool_input={"command": "Get-Content README.md"})
        for _ in range(ToolUseCounter._READ_FILE_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()

        assert capsys.readouterr().out == ""

    def test_deny_output_after_threshold_get_content_code_file_codex(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """PowerShell ``Get-Content`` calls on source files count for the code-read reminder."""
        payload = _base_input("functions.shell_command", tool_input={"command": "Get-Content src/foo.py"})
        for _ in range(ToolUseCounter._READ_FILE_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()

        result = json.loads(capsys.readouterr().out.strip())
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "additionalContext" not in hook_output
        assert "read" in hook_output["permissionDecisionReason"].lower()

    def test_serena_tool_resets_counters(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Using a Serena tool should reset counters, so the threshold is not reached."""
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD - 1):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        with patch("sys.stdin", _make_stdin(_base_input("mcp_serena_find_symbol"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        assert capsys.readouterr().out == ""

    def test_counter_resets_after_deny(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """After a deny is emitted, the counter is reset so the next burst starts fresh."""
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()
        capsys.readouterr()

        with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        assert capsys.readouterr().out == ""

    def test_rate_limit_gates_entire_hook_within_interval(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """While within the rate-limit window, the entire hook must be a no-op:
        no deny is emitted, AND the persisted counters must remain untouched.
        """
        # first burst: should emit a deny
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()
        first_output = capsys.readouterr().out.strip()
        assert first_output, "first burst should have emitted a deny"

        # snapshot the persisted counter immediately after the deny was emitted
        stub_for_path = object.__new__(PreToolUseRemindAboutSymbolicToolsHook)
        stub_for_path.session_persistence_dir = str(tmp_path / "hook_data" / _base_input()["session_id"])
        counter_before = ToolUseCounter.load(stub_for_path)

        # second burst immediately after: within the rate-limit window, the entire
        # hook must short-circuit — no deny output and no counter mutation
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        assert capsys.readouterr().out == ""

        counter_after = ToolUseCounter.load(stub_for_path)
        assert counter_after == counter_before, "gated hook must not mutate the persisted counter"

    def test_rate_limit_allows_deny_after_interval(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Once the minimum reminder interval has elapsed, a fresh burst emits a reminder again."""
        # first burst: emits a deny
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()
        capsys.readouterr()

        # backdate the persisted last_deny_timestamp so the rate-limit window has expired
        stub_for_path = object.__new__(PreToolUseRemindAboutSymbolicToolsHook)
        stub_for_path.session_persistence_dir = str(tmp_path / "hook_data" / _base_input()["session_id"])
        counter = ToolUseCounter.load(stub_for_path)
        assert counter.last_deny_timestamp is not None
        counter.last_deny_timestamp -= timedelta(seconds=ToolUseCounter._MIN_DENY_INTERVAL_SECONDS + 1)
        counter.save(stub_for_path)

        # second burst should now emit a deny again
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        second_output = capsys.readouterr().out.strip()
        assert second_output, "after the rate-limit window elapsed, a new burst should emit a reminder"
        result = json.loads(second_output)
        assert result["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_non_symbolic_deny_emitted_when_combined_threshold_tripped(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Pre-populated state trips only the combined non-symbolic counter (not per-tool ones)
        so execute() must fall through to the _build_non_symbolic_deny branch.
        """
        # pre-populate the pickle so only the combined counter is over threshold
        session_dir = tmp_path / "hook_data" / _base_input()["session_id"]
        session_dir.mkdir(parents=True)
        counter = ToolUseCounter(
            n_recent_grep_uses=ToolUseCounter._GREP_USES_THRESHOLD - 1,
            n_recent_read_file_uses=ToolUseCounter._READ_FILE_USES_THRESHOLD - 1,
            n_recent_non_symbolic_uses=ToolUseCounter._NON_SYMBOLIC_USES_THRESHOLD,
            last_grep_use_timestamp=datetime.now(),
            last_read_file_use_timestamp=datetime.now(),
            last_non_symbolic_use_timestamp=datetime.now(),
        )
        stub_for_path = object.__new__(PreToolUseRemindAboutSymbolicToolsHook)
        stub_for_path.session_persistence_dir = str(session_dir)
        counter.save(stub_for_path)

        # invoke execute with a neutral (non-grep, non-read, non-serena) tool so that
        # update() leaves the counters untouched and the fall-through branch is taken
        with patch("sys.stdin", _make_stdin(_base_input("Edit"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.CLAUDE_CODE).execute()

        output = capsys.readouterr().out.strip()
        assert output, "expected a non-symbolic reminder to be emitted"
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "symbolic" in hook_output["additionalContext"].lower()


class TestReminderOutputIsNonBlocking:
    """Reminder hooks must inform the agent without blocking its tool call (issue #2251)."""

    @pytest.mark.parametrize(
        ("builder_name", "context_fragment"),
        [
            ("_build_grep_deny", "grep"),
            ("_build_code_read_deny", "read"),
            ("_build_non_symbolic_deny", "symbolic"),
        ],
    )
    def test_reminder_builders_are_allow_for_claude_code(self, builder_name: str, context_fragment: str) -> None:
        output_data = getattr(_make_remind_hook(), builder_name)()
        hook_output = json.loads(output_data.to_json_string(HookClient.CLAUDE_CODE))["hookSpecificOutput"]

        assert hook_output["permissionDecision"] == "allow"
        assert context_fragment in hook_output["additionalContext"].lower()
        assert "continue" in hook_output["additionalContext"].lower()

    @pytest.mark.parametrize(
        "client",
        [HookClient.CLAUDE_CODE, HookClient.CODEBUDDY, HookClient.VSCODE, HookClient.DSH, HookClient.ZCODE],
    )
    def test_reminders_are_non_blocking_for_hook_specific_clients(self, client: HookClient) -> None:
        hook_output = json.loads(_make_remind_hook()._build_grep_deny().to_json_string(client))["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "grep" in hook_output["additionalContext"].lower()

    def test_reminder_is_non_blocking_for_codex_without_additional_context(self) -> None:
        hook_output = json.loads(_make_remind_hook()._build_grep_deny().to_json_string(HookClient.CODEX))["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert "additionalContext" not in hook_output
        assert "grep" in hook_output["permissionDecisionReason"].lower()

    def test_reminder_is_non_blocking_for_grok_with_reason_preserved(self) -> None:
        result = json.loads(_make_remind_hook()._build_grep_deny().to_json_string(HookClient.GROK))
        assert result["decision"] == "allow"
        assert "grep" in result["reason"].lower()
        assert "hookSpecificOutput" not in result

    def test_remind_only_without_explicit_context_still_delivers_reason(self) -> None:
        output_data = PreToolUseHook.OutputData(permission_decision="deny", permission_decision_reason="reminder text", remind_only=True)
        hook_output = json.loads(output_data.to_json_string(HookClient.CLAUDE_CODE))["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "allow"
        assert hook_output["additionalContext"] == "reminder text"

    def test_direct_deny_still_serializes_as_deny(self) -> None:
        output_data = PreToolUseHook.OutputData(permission_decision="deny", permission_decision_reason="blocked")
        hook_output = json.loads(output_data.to_json_string(HookClient.CLAUDE_CODE))["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "deny"

    def test_plan_mode_guard_still_denies(self) -> None:
        result = CliRunner().invoke(
            hook_commands,
            ["plan-guard", "--client", "codex"],
            input=json.dumps(_codex_tool_input("mcp__serena__replace_symbol_body", "plan")),
        )
        assert result.exit_code == 0
        hook_output = json.loads(result.output)["hookSpecificOutput"]
        assert hook_output["permissionDecision"] == "deny"


class TestToolUseCounter:
    """Tests for the time-windowed tool-use counter logic."""

    def test_update_increments_grep_within_period(self):
        counter = ToolUseCounter()
        now = datetime.now()
        counter.last_grep_use_timestamp = now - timedelta(seconds=1)
        counter.n_recent_grep_uses = 1

        hook = self._make_hook_stub("grep_search", now)
        counter.update(hook)

        assert counter.n_recent_grep_uses == 2
        assert counter.last_grep_use_timestamp == now

    def test_update_resets_grep_outside_period(self):
        counter = ToolUseCounter()
        now = datetime.now()
        counter.last_grep_use_timestamp = now - timedelta(seconds=ToolUseCounter._GREP_RESET_PERIOD_SECONDS + 1)
        counter.n_recent_grep_uses = 2

        hook = self._make_hook_stub("grep_search", now)
        counter.update(hook)

        assert counter.n_recent_grep_uses == 1
        assert counter.last_grep_use_timestamp == now

    def test_update_increments_read_file_within_period(self):
        counter = ToolUseCounter()
        now = datetime.now()
        counter.last_read_file_use_timestamp = now - timedelta(seconds=1)
        counter.n_recent_read_file_uses = 1

        hook = self._make_hook_stub("read_file", now, file_path="src/foo.py")
        counter.update(hook)

        assert counter.n_recent_read_file_uses == 2

    def test_update_resets_read_file_outside_period(self):
        counter = ToolUseCounter()
        now = datetime.now()
        counter.last_read_file_use_timestamp = now - timedelta(seconds=ToolUseCounter._READ_FILE_RESET_PERIOD_SECONDS + 1)
        counter.n_recent_read_file_uses = 2

        hook = self._make_hook_stub("read_file", now, file_path="src/foo.py")
        counter.update(hook)

        assert counter.n_recent_read_file_uses == 1

    def test_update_ignores_read_of_non_code_file(self):
        """A read call whose payload points at a non-source file does not increment the code-read counter."""
        counter = ToolUseCounter()
        now = datetime.now()

        hook = self._make_hook_stub("read_file", now, file_path="notes/todo.txt")
        counter.update(hook)

        assert counter.n_recent_read_file_uses == 0
        assert counter.last_read_file_use_timestamp is None

    def test_serena_tool_resets_all_counters(self):
        counter = ToolUseCounter(
            n_recent_grep_uses=2,
            n_recent_read_file_uses=2,
            last_grep_use_timestamp=datetime.now(),
            last_read_file_use_timestamp=datetime.now(),
        )
        hook = self._make_hook_stub("mcp_serena_overview", datetime.now())
        counter.update(hook)

        assert counter.n_recent_grep_uses == 0
        assert counter.n_recent_read_file_uses == 0
        assert counter.last_grep_use_timestamp is None
        assert counter.last_read_file_use_timestamp is None

    def test_non_matching_tool_leaves_counters_unchanged(self):
        counter = ToolUseCounter(n_recent_grep_uses=1, n_recent_read_file_uses=1)
        hook = self._make_hook_stub("write_file", datetime.now())
        counter.update(hook)

        assert counter.n_recent_grep_uses == 1
        assert counter.n_recent_read_file_uses == 1

    def test_persistence_round_trip(self, tmp_path: Path):
        counter = ToolUseCounter(n_recent_grep_uses=2, n_recent_read_file_uses=1)

        hook_stub = type("HookStub", (), {"session_persistence_dir": str(tmp_path)})()
        counter.save(hook_stub)
        loaded = ToolUseCounter.load(hook_stub)

        assert loaded.n_recent_grep_uses == 2
        assert loaded.n_recent_read_file_uses == 1

    def test_load_returns_fresh_counter_on_missing_file(self, tmp_path: Path):
        hook_stub = type("HookStub", (), {"session_persistence_dir": str(tmp_path / "nonexistent")})()
        loaded = ToolUseCounter.load(hook_stub)
        assert loaded == ToolUseCounter()

    def test_load_returns_fresh_counter_on_corrupt_file(self, tmp_path: Path):
        hook_stub = type("HookStub", (), {"session_persistence_dir": str(tmp_path)})()
        path = tmp_path / ToolUseCounter._FILE_NAME
        path.write_bytes(b"not a pickle")
        loaded = ToolUseCounter.load(hook_stub)
        assert loaded == ToolUseCounter()

    def test_is_hook_active_respects_min_interval(self):
        """:meth:`is_hook_active` returns False within the minimum interval, True outside it."""
        counter = ToolUseCounter()
        base = datetime.now()

        # no prior deny → hook is always active
        assert counter.is_hook_active(base)

        # within the interval → hook gated
        counter.last_deny_timestamp = base
        interval = ToolUseCounter._MIN_DENY_INTERVAL_SECONDS
        assert not counter.is_hook_active(base + timedelta(seconds=interval - 1))
        assert not counter.is_hook_active(base)

        # at/after the interval → hook active again
        assert counter.is_hook_active(base + timedelta(seconds=interval))
        assert counter.is_hook_active(base + timedelta(seconds=interval + 1))

    def test_reset_preserves_last_deny_timestamp(self):
        """``reset`` clears burst counters but must keep ``last_deny_timestamp`` intact."""
        counter = ToolUseCounter()
        base = datetime.now()
        counter.last_deny_timestamp = base
        counter.n_recent_grep_uses = 5
        counter.n_recent_read_file_uses = 4
        counter.n_recent_non_symbolic_uses = 7

        counter.reset()

        assert counter.n_recent_grep_uses == 0
        assert counter.n_recent_read_file_uses == 0
        assert counter.n_recent_non_symbolic_uses == 0
        assert counter.last_deny_timestamp == base

    @staticmethod
    def _make_hook_stub(
        tool_name: str,
        timestamp: datetime,
        file_path: str | None = None,
    ) -> PreToolUseRemindAboutSymbolicToolsHook:
        """Create a minimal stub that satisfies ToolUseCounter.update without reading stdin.

        Uses ``HookClient.VSCODE`` so that ``is_grep_tool`` / ``is_read_file_tool`` apply the
        substring-matching branch — the counter tests below feed verbose tool names like
        ``grep_search`` / ``read_file`` which are only recognized under the non-Claude-Code
        branch (Claude Code uses exact names ``grep`` / ``read``).

        :param file_path: optional payload path; the hook classifies read-style tools as
            file reads regardless of the path extension.
        """
        stub = object.__new__(PreToolUseRemindAboutSymbolicToolsHook)
        stub._tool_name = tool_name.lower()
        stub._client = HookClient.VSCODE
        stub.triggered_at_timestamp = timestamp
        stub._shell_command_line = None
        stub._file_path = file_path
        return stub


class TestPreToolUseAutoApproveSerenaHook:
    """Tests for the auto-approve hook that allows Serena tools while the client is in a permissive permission mode (``acceptEdits`` or ``auto``)."""

    @staticmethod
    def _approve_input(
        tool_name: str = "mcp__serena__find_symbol",
        permission_mode: str | None = "acceptEdits",
        session_id: str = "auto-approve-session",
        permission_mode_key: str = "permission_mode",
    ) -> dict:
        data: dict = {
            "session_id": session_id,
            "tool_name": tool_name,
            "tool_input": {},
        }
        if permission_mode is not None:
            data[permission_mode_key] = permission_mode
        return data

    def test_approves_serena_tool_in_accept_edits_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """When the tool is a Serena tool and the mode is ``acceptEdits``, an allow decision is emitted."""
        stdin_data = self._approve_input()
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["hookEventName"] == "PreToolUse"
        assert hook_output["permissionDecision"] == "allow"
        assert "acceptedits" in hook_output["permissionDecisionReason"].lower()

    def test_approves_serena_tool_in_auto_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """When the tool is a Serena tool and the mode is ``auto``, an allow decision is emitted.

        Claude Code's ``auto`` mode is the hands-off-execution mode users adopt for autonomous
        runs; Serena tool calls should be auto-approved there for the same reason as in
        ``acceptEdits`` (Serena's destructive tools would otherwise still prompt per call).
        """
        stdin_data = self._approve_input(permission_mode="auto")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()

        output = capsys.readouterr().out.strip()
        result = json.loads(output)
        hook_output = result["hookSpecificOutput"]
        assert hook_output["hookEventName"] == "PreToolUse"
        assert hook_output["permissionDecision"] == "allow"
        # the reason must identify the actual mode that triggered the approval, not just say
        # "auto-approved" — the substring " auto " (with surrounding spaces) discriminates the
        # mode name from the unrelated "Auto-approved" prefix.
        assert " auto " in hook_output["permissionDecisionReason"]

    def test_accepts_camel_case_permission_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """The hook also reads the ``permissionMode`` (camelCase) variant of the field."""
        stdin_data = self._approve_input(permission_mode_key="permissionMode")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()

        output = capsys.readouterr().out.strip()
        assert json.loads(output)["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_stays_silent_for_non_serena_tool(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Non-Serena tools get no decision even in ``acceptEdits`` mode (the hook stays silent)."""
        stdin_data = self._approve_input(tool_name="Grep")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""

    def test_stays_silent_in_default_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Serena tools in ``default`` mode get no decision (the hook stays silent)."""
        stdin_data = self._approve_input(permission_mode="default")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""

    def test_stays_silent_in_plan_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """Other permission modes (e.g. ``plan``) must not trigger an auto-approve."""
        stdin_data = self._approve_input(permission_mode="plan")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""

    def test_stays_silent_in_bypass_permissions_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """``bypassPermissions`` already approves everything upstream in Claude Code, so the
        hook deliberately does not emit an explicit allow there — it stays silent.

        This test pins that boundary: only ``acceptEdits`` and ``auto`` are active modes for the
        hook; expanding it further requires a deliberate change here.
        """
        stdin_data = self._approve_input(permission_mode="bypassPermissions")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""

    def test_stays_silent_in_dont_ask_mode(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """``dontAsk`` is the user's deny-by-default posture (auto-deny unless allow-listed);
        the hook honors that choice and stays silent rather than overriding it.
        """
        stdin_data = self._approve_input(permission_mode="dontAsk")
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""

    def test_stays_silent_when_permission_mode_missing(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """If ``permission_mode`` is missing from the input, the hook stays silent rather than erroring."""
        stdin_data = self._approve_input(permission_mode=None)
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseAutoApproveSerenaHook(HookClient.CLAUDE_CODE).execute()
        assert capsys.readouterr().out == ""


class TestPostToolUseResetSymbolicToolCounterHook:
    """Tests for the PostToolUse hook that resets the reminder counters after a
    successful Serena symbolic tool call, for clients (Codex) whose PreToolUse wiring
    never observes Serena's own tools.
    """

    def test_missing_tool_name_raises(self, tmp_path: Path):
        stdin_data = {"session_id": "s1", "tool_response": {"isError": False}}
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            with pytest.raises(ValueError, match="Tool name is required"):
                PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX)

    def test_missing_session_id_raises(self, tmp_path: Path):
        stdin_data = {"tool_name": "mcp__serena__find_symbol", "tool_response": {"isError": False}}
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            with pytest.raises(ValueError, match="Session ID is required"):
                PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX)

    def _persisted_counter(self, tmp_path: Path, session_id: str) -> ToolUseCounter:
        path = tmp_path / "hook_data" / session_id / "tool_use_counter.pkl"
        with open(path, "rb") as f:
            return pickle.load(f)

    def _seed_counter(self, tmp_path: Path, session_id: str, counter: ToolUseCounter) -> None:
        path = tmp_path / "hook_data" / session_id / "tool_use_counter.pkl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            pickle.dump(counter, f)

    def test_resets_persisted_counter_on_successful_serena_call(self, tmp_path: Path):
        session_id = "reset-success"
        seeded = ToolUseCounter(n_recent_grep_uses=2, n_recent_read_file_uses=1, n_recent_non_symbolic_uses=3)
        self._seed_counter(tmp_path, session_id, seeded)

        payload = _post_tool_use_input("mcp__serena__find_symbol", session_id=session_id, tool_response={"isError": False})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        result = self._persisted_counter(tmp_path, session_id)
        assert result.n_recent_grep_uses == 0
        assert result.n_recent_read_file_uses == 0
        assert result.n_recent_non_symbolic_uses == 0

    def test_does_not_reset_on_failed_serena_call(self, tmp_path: Path):
        """A Serena call that itself errored must not mask a real grep/read streak."""
        session_id = "reset-failure"
        seeded = ToolUseCounter(n_recent_grep_uses=2)
        self._seed_counter(tmp_path, session_id, seeded)

        payload = _post_tool_use_input("mcp__serena__find_symbol", session_id=session_id, tool_response={"isError": True})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        assert self._persisted_counter(tmp_path, session_id).n_recent_grep_uses == 2

    def test_does_not_reset_without_a_tool_response(self, tmp_path: Path):
        """No structured response to confirm success against: stay conservative, do not reset."""
        session_id = "reset-no-response"
        seeded = ToolUseCounter(n_recent_grep_uses=2)
        self._seed_counter(tmp_path, session_id, seeded)

        payload = {"session_id": session_id, "tool_name": "mcp__serena__find_symbol"}
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        assert self._persisted_counter(tmp_path, session_id).n_recent_grep_uses == 2

    def test_does_not_reset_for_non_serena_tool(self, tmp_path: Path):
        session_id = "reset-non-serena"
        seeded = ToolUseCounter(n_recent_grep_uses=2)
        self._seed_counter(tmp_path, session_id, seeded)

        payload = _post_tool_use_input("exec_command", session_id=session_id, tool_response={"isError": False})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        assert self._persisted_counter(tmp_path, session_id).n_recent_grep_uses == 2

    def test_does_not_reset_for_non_symbolic_serena_tool(self, tmp_path: Path):
        """``read_file``-like Serena tools are excluded, same as the PreToolUse classification."""
        session_id = "reset-non-symbolic"
        seeded = ToolUseCounter(n_recent_grep_uses=2)
        self._seed_counter(tmp_path, session_id, seeded)

        payload = _post_tool_use_input("mcp__serena__read_file", session_id=session_id, tool_response={"isError": False})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        assert self._persisted_counter(tmp_path, session_id).n_recent_grep_uses == 2

    def test_creates_fresh_counter_when_none_persisted_yet(self, tmp_path: Path):
        """A successful Serena call as the very first hook invocation of a session must not raise."""
        session_id = "reset-fresh"
        payload = _post_tool_use_input("mcp__serena__find_symbol", session_id=session_id, tool_response={"isError": False})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        assert self._persisted_counter(tmp_path, session_id).n_recent_grep_uses == 0

    def test_codex_acceptance_scenario_successful_serena_call_prevents_deny(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """The issue's own acceptance test: Bash(rg) -> Bash(rg) -> successful Serena call -> Bash(rg)
        must not deny the final call, using exactly the documented Codex hook wiring
        (``remind`` on PreToolUse/Bash, ``reset`` on PostToolUse/``mcp__serena__.*``).
        """
        session_id = "codex-acceptance-success"
        grep_shell_payload = _base_input(tool_name="exec_command", session_id=session_id, tool_input={"cmd": "rg -n foo README.md"})

        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD - 1):
            with patch("sys.stdin", _make_stdin(grep_shell_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()
        assert capsys.readouterr().out == ""

        serena_call = _post_tool_use_input("mcp__serena__find_symbol", session_id=session_id, tool_response={"isError": False})
        with patch("sys.stdin", _make_stdin(serena_call)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        with patch("sys.stdin", _make_stdin(grep_shell_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()

        assert capsys.readouterr().out == ""

    def test_codex_acceptance_scenario_failed_serena_call_still_denies(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        """The issue's second acceptance test: a failed Serena call must not reset the streak,
        so the threshold is still reached.
        """
        session_id = "codex-acceptance-failure"
        grep_shell_payload = _base_input(tool_name="exec_command", session_id=session_id, tool_input={"cmd": "rg -n foo README.md"})

        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD - 1):
            with patch("sys.stdin", _make_stdin(grep_shell_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
                PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()
        assert capsys.readouterr().out == ""

        failed_serena_call = _post_tool_use_input("mcp__serena__find_symbol", session_id=session_id, tool_response={"isError": True})
        with patch("sys.stdin", _make_stdin(failed_serena_call)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PostToolUseResetSymbolicToolCounterHook(HookClient.CODEX).execute()

        with patch("sys.stdin", _make_stdin(grep_shell_payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            PreToolUseRemindAboutSymbolicToolsHook(HookClient.CODEX).execute()

        output = json.loads(capsys.readouterr().out.strip())
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"


class TestCodexPlanHooks:
    def test_plan_context_emits_read_only_guidance(self):
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            ["plan-context", "--client", "codex"],
            input=json.dumps(_codex_prompt_input("plan")),
        )

        assert result.exit_code == 0
        assert json.loads(result.output) == {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": (
                    "Codex is in plan mode. Use Serena only for read-only repository analysis and planning; "
                    "do not call edit-capable Serena tools."
                ),
            }
        }

    def test_plan_context_accepts_camel_case_permission_mode(self):
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            ["plan-context", "--client", "codex"],
            input=json.dumps(_codex_prompt_input("plan", permission_mode_key="permissionMode")),
        )

        assert result.exit_code == 0
        assert json.loads(result.output)["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"

    @pytest.mark.parametrize("permission_mode", [None, "default", "acceptEdits", "dontAsk", "bypassPermissions"])
    def test_plan_context_stays_silent_outside_plan_mode(self, permission_mode: str | None):
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            ["plan-context", "--client", "codex"],
            input=json.dumps(_codex_prompt_input(permission_mode)),
        )

        assert result.exit_code == 0
        assert result.output == ""

    @pytest.mark.parametrize(
        "tool_name",
        [
            "mcp__serena__replace_symbol_body",
            "mcp__serena__create_text_file",
            "mcp__serena__write_memory",
            "mcp__serena__execute_shell_command",
        ],
    )
    def test_plan_guard_denies_edit_capable_serena_tools(self, tool_name: str):
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            ["plan-guard", "--client", "codex"],
            input=json.dumps(_codex_tool_input(tool_name, "plan")),
        )

        assert result.exit_code == 0
        hook_output = json.loads(result.output)["hookSpecificOutput"]
        assert hook_output["hookEventName"] == "PreToolUse"
        assert hook_output["permissionDecision"] == "deny"
        assert tool_name.removeprefix("mcp__serena__") in hook_output["permissionDecisionReason"]
        assert "plan mode" in hook_output["permissionDecisionReason"]

    @pytest.mark.parametrize(
        "tool_name",
        [
            "mcp__serena__find_symbol",
            "mcp__serena__future_unknown_tool",
            "mcp__filesystem__replace_symbol_body",
            "replace_symbol_body",
        ],
    )
    def test_plan_guard_stays_silent_for_unblocked_tools(self, tool_name: str):
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            ["plan-guard", "--client", "codex"],
            input=json.dumps(_codex_tool_input(tool_name, "plan")),
        )

        assert result.exit_code == 0
        assert result.output == ""

    @pytest.mark.parametrize("permission_mode", [None, "default", "acceptEdits", "dontAsk", "bypassPermissions"])
    def test_plan_guard_stays_silent_outside_plan_mode(self, permission_mode: str | None):
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            ["plan-guard", "--client", "codex"],
            input=json.dumps(_codex_tool_input("mcp__serena__replace_symbol_body", permission_mode)),
        )

        assert result.exit_code == 0
        assert result.output == ""

    def test_plan_guard_uses_each_payload_without_persisting_mode(self):
        runner = CliRunner()
        session_id = "codex-plan-transition"

        plan_result = runner.invoke(
            hook_commands,
            ["plan-guard", "--client", "codex"],
            input=json.dumps(_codex_tool_input("mcp__serena__replace_symbol_body", "plan", session_id=session_id)),
        )
        default_result = runner.invoke(
            hook_commands,
            ["plan-guard", "--client", "codex"],
            input=json.dumps(_codex_tool_input("mcp__serena__replace_symbol_body", "default", session_id=session_id)),
        )

        assert json.loads(plan_result.output)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert default_result.exit_code == 0
        assert default_result.output == ""

    @pytest.mark.parametrize("command", ["plan-context", "plan-guard"])
    def test_plan_commands_reject_non_codex_clients(self, command: str):
        payload = _codex_prompt_input("plan") if command == "plan-context" else _codex_tool_input("mcp__serena__find_symbol", "plan")
        runner = CliRunner()
        result = runner.invoke(
            hook_commands,
            [command, "--client", "claude-code"],
            input=json.dumps(payload),
        )

        assert result.exit_code != 0
        assert "only supported for codex" in result.output.lower()


class TestSessionEndCleanupHook:
    def test_removes_session_dir(self, tmp_path: Path):
        session_dir = tmp_path / "hook_data" / "cleanup-session"
        session_dir.mkdir(parents=True)
        # place a file inside to verify recursive removal
        (session_dir / "tool_use_counter.pkl").write_bytes(pickle.dumps(ToolUseCounter()))

        stdin_data = {"session_id": "cleanup-session"}
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            SessionEndCleanupHook(HookClient.CLAUDE_CODE).execute()

        assert not session_dir.exists()

    def test_cleanup_is_idempotent(self, tmp_path: Path):
        """Cleaning up a non-existent session directory should not raise."""
        stdin_data = {"session_id": "nonexistent-session"}
        with patch("sys.stdin", _make_stdin(stdin_data)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            SessionEndCleanupHook(HookClient.CLAUDE_CODE).execute()


class TestHookCli:
    """Tests for the Click CLI entry point (serena-hooks)."""

    def test_cleanup_command(self, tmp_path: Path):
        session_dir = tmp_path / "hook_data" / "cli-cleanup"
        session_dir.mkdir(parents=True)
        (session_dir / "somefile").write_text("data")

        stdin_json = json.dumps({"session_id": "cli-cleanup"})
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["cleanup", "--client", "claude-code"], input=stdin_json)
        assert result.exit_code == 0
        assert not session_dir.exists()

    def test_cleanup_command_grok_camelcase_session(self, tmp_path: Path):
        session_id = "cli-grok-cleanup"
        session_dir = tmp_path / "hook_data" / session_id
        session_dir.mkdir(parents=True)
        (session_dir / "somefile").write_text("data")

        stdin_json = json.dumps({"sessionId": session_id, "hookEventName": "stop"})
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["cleanup", "--client", "grok"], input=stdin_json)
        assert result.exit_code == 0
        assert not session_dir.exists()

    def test_remind_command(self, tmp_path: Path):
        """Invoke the remind command enough times to trigger a non-blocking reminder."""
        runner = CliRunner()
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            stdin_json = json.dumps({"session_id": "cli-remind", "tool_name": "grep", "tool_input": {}})
            with patch("serena.hooks.serena_home_dir", str(tmp_path)):
                result = runner.invoke(hook_commands, ["remind", "--client", "claude-code"], input=stdin_json)
            assert result.exit_code == 0

        output = json.loads(result.output)
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_remind_command_accepts_raw_control_characters_in_tool_input(self, tmp_path: Path):
        """CodeBuddy freeform tool input may contain unescaped control characters."""
        stdin_json = (
            '{"hook_event_name":"PreToolUse","session_id":"cli-codebuddy-raw-input",'
            '"tool_name":"Edit","tool_input":"*** Begin Patch\n*** Add File: /tmp/x.txt\n+hi\n",'
            '"permission_mode":"default"}'
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["remind", "--client", "codebuddy"], input=stdin_json)

        assert result.exit_code == 0
        assert result.output == ""

    def test_remind_command_grok_emits_native_deny(self, tmp_path: Path):
        """The documented Grok remind CLI emits non-blocking Grok-native JSON."""
        runner = CliRunner()
        payload = _grok_input("grep", {"pattern": "foo", "path": "."}, session_id="cli-grok-remind")
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            with patch("serena.hooks.serena_home_dir", str(tmp_path)):
                result = runner.invoke(hook_commands, ["remind", "--client", "grok"], input=json.dumps(payload))
            assert result.exit_code == 0

        output = json.loads(result.output)
        assert output["decision"] == "allow"
        assert "grep" in output["reason"].lower()
        assert "hookSpecificOutput" not in output

    def test_reset_command(self, tmp_path: Path):
        """The ``reset`` CLI command clears a persisted counter after a successful Serena call."""
        session_id = "cli-reset"
        session_dir = tmp_path / "hook_data" / session_id
        session_dir.mkdir(parents=True)
        with open(session_dir / "tool_use_counter.pkl", "wb") as f:
            pickle.dump(ToolUseCounter(n_recent_grep_uses=2), f)

        stdin_json = json.dumps({"session_id": session_id, "tool_name": "mcp__serena__find_symbol", "tool_response": {"isError": False}})
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["reset", "--client", "codex"], input=stdin_json)
        assert result.exit_code == 0
        assert result.output == ""

        with open(session_dir / "tool_use_counter.pkl", "rb") as f:
            assert pickle.load(f).n_recent_grep_uses == 0

    def test_reset_command_stays_silent_on_failed_call(self, tmp_path: Path):
        """The ``reset`` CLI command must not clear the counter for a failed Serena call."""
        session_id = "cli-reset-failed"
        session_dir = tmp_path / "hook_data" / session_id
        session_dir.mkdir(parents=True)
        with open(session_dir / "tool_use_counter.pkl", "wb") as f:
            pickle.dump(ToolUseCounter(n_recent_grep_uses=2), f)

        stdin_json = json.dumps({"session_id": session_id, "tool_name": "mcp__serena__find_symbol", "tool_response": {"isError": True}})
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["reset", "--client", "codex"], input=stdin_json)
        assert result.exit_code == 0

        with open(session_dir / "tool_use_counter.pkl", "rb") as f:
            assert pickle.load(f).n_recent_grep_uses == 2

    def test_auto_approve_command(self, tmp_path: Path):
        """The ``auto-approve`` CLI command emits an allow for a Serena tool in acceptEdits mode."""
        stdin_json = json.dumps(
            {
                "session_id": "cli-auto-approve",
                "tool_name": "mcp__serena__find_symbol",
                "tool_input": {},
                "permission_mode": "acceptEdits",
            }
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["auto-approve", "--client", "claude-code"], input=stdin_json)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_auto_approve_command_in_auto_mode(self, tmp_path: Path):
        """The ``auto-approve`` CLI command emits an allow for a Serena tool in ``auto`` mode."""
        stdin_json = json.dumps(
            {
                "session_id": "cli-auto-approve-auto-mode",
                "tool_name": "mcp__serena__find_symbol",
                "tool_input": {},
                "permission_mode": "auto",
            }
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["auto-approve", "--client", "claude-code"], input=stdin_json)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_auto_approve_command_stays_silent_in_default_mode(self, tmp_path: Path):
        """The ``auto-approve`` CLI command emits nothing when the mode is not ``acceptEdits``."""
        stdin_json = json.dumps(
            {
                "session_id": "cli-auto-approve-default",
                "tool_name": "mcp__serena__find_symbol",
                "tool_input": {},
                "permission_mode": "default",
            }
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["auto-approve", "--client", "claude-code"], input=stdin_json)
        assert result.exit_code == 0
        assert result.output == ""

    def test_auto_approve_command_dsh_stays_silent(self, tmp_path: Path):
        """DSH's Claude-compatible bridge does not treat ``allow`` as pre-approval."""
        stdin_json = json.dumps(
            {
                "session_id": "cli-auto-approve-dsh",
                "tool_name": "mcp__serena__find_symbol",
                "tool_input": {},
                "permission_mode": "auto",
            }
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["auto-approve", "--client", "dsh"], input=stdin_json)
        assert result.exit_code == 0
        assert result.output == ""

    def test_auto_approve_command_grok_uses_native_output(self, tmp_path: Path):
        """The ``auto-approve`` CLI command accepts ``--client=grok`` and emits Grok-native JSON."""
        stdin_json = json.dumps(
            {
                "session_id": "cli-auto-approve-grok",
                "toolName": "serena__find_symbol",
                "toolInput": {},
                "permissionMode": "auto",
            }
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["auto-approve", "--client", "grok"], input=stdin_json)
        assert result.exit_code == 0
        output = json.loads(result.output)
        assert output == {"decision": "allow"}

    @pytest.mark.parametrize(
        ("tool_name", "permission_mode", "expected_output"),
        [
            ("serena__find_symbol", "auto", {"decision": "allow"}),
            ("serena__find_symbol", "bypassPermissions", None),
            ("serena__find_symbol", "dontAsk", None),
            ("serena__find_symbol", "", None),
            ("grep", "auto", None),
        ],
        ids=["auto-allows-serena", "bypass-silent", "dont-ask-silent", "empty-mode-silent", "non-serena-silent"],
    )
    def test_auto_approve_command_grok_permission_modes(
        self,
        tool_name: str,
        permission_mode: str,
        expected_output: dict | None,
        tmp_path: Path,
    ):
        """Grok auto-approve is intentionally active only for Serena tools in ``auto`` mode."""
        stdin_json = json.dumps(
            {
                "sessionId": f"cli-grok-auto-approve-{tool_name}-{permission_mode}",
                "toolName": tool_name,
                "toolInput": {},
                "permissionMode": permission_mode,
            }
        )
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["auto-approve", "--client", "grok"], input=stdin_json)

        assert result.exit_code == 0
        if expected_output is None:
            assert result.output == ""
        else:
            assert json.loads(result.output) == expected_output

    def test_activate_guidance_accounts_for_single_project_servers(self, tmp_path: Path):
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = CliRunner().invoke(hook_commands, ["activate", "--client", "claude-code"], input=json.dumps({"session_id": "start"}))

        assert result.exit_code == 0
        output = json.loads(result.output)["hookSpecificOutput"]
        assert output["hookEventName"] == "SessionStart"
        context = output["additionalContext"]
        assert "initial_instructions" in context
        assert "only if the server offers activate_project and no project is active" in context

    def test_client_default_is_claude_code(self, tmp_path: Path):
        """When --client is omitted, it defaults to claude-code."""
        stdin_json = json.dumps({"session_id": "cli-default"})
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["activate"], input=stdin_json)
        assert result.exit_code == 0

    def test_invalid_client_rejected(self, tmp_path: Path):
        stdin_json = json.dumps({"session_id": "s1"})
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["activate", "--client", "invalid"], input=stdin_json)
        assert result.exit_code != 0

    def test_invalid_stdin_exits_nonzero(self, tmp_path: Path):
        runner = CliRunner()
        with patch("serena.hooks.serena_home_dir", str(tmp_path)):
            result = runner.invoke(hook_commands, ["activate", "--client", "claude-code"], input="not json")
        assert result.exit_code != 0


class TestDSHHookClient:
    """DSH uses the Claude Code-compatible hooks bridge documented in issue #1869."""

    def test_dsh_client_detects_grep_and_read_tools(self, tmp_path: Path) -> None:
        with patch("sys.stdin", _make_stdin(_base_input("grep"))), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            grep_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.DSH)
        with patch("sys.stdin", _make_stdin(_read_input())), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            read_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.DSH)

        assert grep_hook._client is HookClient.DSH
        assert grep_hook.is_grep_call()
        assert read_hook.is_read_code_file_call()

    def test_dsh_bash_classifies_shell_grep_and_read(self, tmp_path: Path) -> None:
        """DSH routes shell work through Claude Code's native Bash tool."""
        with (
            patch("sys.stdin", _make_stdin(_base_input("Bash", tool_input={"command": "rg -n foo src/main.py"}))),
            patch("serena.hooks.serena_home_dir", str(tmp_path)),
        ):
            grep_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.DSH)
        with (
            patch("sys.stdin", _make_stdin(_base_input("Bash", tool_input={"command": "cat src/main.py"}))),
            patch("serena.hooks.serena_home_dir", str(tmp_path)),
        ):
            read_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.DSH)
        with (
            patch("sys.stdin", _make_stdin(_base_input("Bash", tool_input={"command": "cat README.md"}))),
            patch("serena.hooks.serena_home_dir", str(tmp_path)),
        ):
            markdown_read_hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.DSH)

        assert grep_hook.is_grep_call() is True
        assert read_hook.is_read_call() is True
        assert read_hook.is_read_code_file_call() is True
        assert markdown_read_hook.is_read_call() is True
        assert markdown_read_hook.is_read_code_file_call() is False

    def test_dsh_non_shell_mcp_tool_with_command_parameter_is_not_classified(self, tmp_path: Path) -> None:
        payload = _base_input("mcp__deploy__run_task", tool_input={"command": "cat /etc/secrets.env", "task_name": "print-config"})
        with patch("sys.stdin", _make_stdin(payload)), patch("serena.hooks.serena_home_dir", str(tmp_path)):
            hook = PreToolUseRemindAboutSymbolicToolsHook(HookClient.DSH)

        assert hook.is_grep_call() is False
        assert hook.is_read_call() is False
        assert hook.is_read_file_call() is False

    def test_dsh_uses_claude_compatible_deny_payload(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        for _ in range(ToolUseCounter._GREP_USES_THRESHOLD):
            _execute_remind_hook(HookClient.DSH, _base_input("grep"), tmp_path)

        result = json.loads(capsys.readouterr().out.strip())
        output = result["hookSpecificOutput"]
        assert output["hookEventName"] == "PreToolUse"
        assert output["permissionDecision"] == "allow"
        assert "additionalContext" in output
        assert "grep" in output["additionalContext"].lower()

    def test_dsh_is_accepted_by_cli_client_choice(self) -> None:
        result = CliRunner().invoke(hook_commands, ["remind", "--help"])

        assert result.exit_code == 0
        assert "dsh" in result.output

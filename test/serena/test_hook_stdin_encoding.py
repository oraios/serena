import json
import os
import subprocess
import sys
from pathlib import Path


class TestHookStdinEncoding:
    def test_utf8_payload_is_accepted_under_legacy_stdin_locale(self, tmp_path: Path) -> None:
        """A valid UTF-8 hook payload is accepted although the stdin locale cannot decode it."""
        payload = {
            "session_id": "utf8-stdin-locale",
            "hook_event_name": "PreToolUse",
            "tool_name": "mcp_serena_replace_content",
            "tool_input": {"needle": 'Assert.Equal("警告", result);', "repl": 'Assert.Equal("破損", actual);'},
        }
        env = {**os.environ, "PYTHONIOENCODING": "cp932", "SERENA_HOME": str(tmp_path)}
        result = subprocess.run(
            [sys.executable, "-c", "from serena.hooks import hook_commands; hook_commands()", "remind", "--client=vscode"],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            env=env,
            check=False,
        )

        assert result.returncode == 0, result.stderr.decode(errors="replace")

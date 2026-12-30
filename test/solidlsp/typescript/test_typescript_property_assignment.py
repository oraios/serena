# SPDX-License-Identifier: MIT

"""References to a function assigned to a property (``menu.item = () => ...``)."""

from pathlib import Path

import pytest

from solidlsp.ls_config import LanguageServerId
from test.conftest import TYPESCRIPT_LANGUAGE_BACKENDS, start_ls_context

REPO_PATH = Path(__file__).parent.parent.parent / "resources" / "repos" / "typescript" / "property_assignment"


@pytest.mark.typescript
class TestTypeScriptPropertyAssignmentReferences:
    @pytest.mark.parametrize("ls_id", TYPESCRIPT_LANGUAGE_BACKENDS)
    def test_selection_range_of_assigned_function_is_the_name(self, ls_id: LanguageServerId) -> None:
        """
        Tsserver reports ``menu.item = () => ...`` as a function whose range starts at the
        function, not at ``item``. Serena must still request references from the assigned name,
        otherwise ``find_referencing_symbols`` is empty and ``safe_delete_symbol`` deletes it
        although it is used. GH #2372.
        """
        with start_ls_context(ls_id, repo_path=str(REPO_PATH)) as ls:
            item = next(
                (symbol for symbol in ls.request_document_symbols("menu.ts").iter_symbols() if symbol.get("name") == "item"),
                None,
            )
            assert item is not None, "Could not find symbol 'item' in menu.ts"
            sel_start = item["selectionRange"]["start"]
            line = (REPO_PATH / "menu.ts").read_text(encoding="utf-8").splitlines()[sel_start["line"]]
            assert line[sel_start["character"] : sel_start["character"] + len("item")] == "item"

            refs = ls.request_references("menu.ts", sel_start["line"], sel_start["character"])
            ref_locations = {(Path(ref["relativePath"]).as_posix(), ref["range"]["start"]["line"]) for ref in refs}
            assert ("main.ts", 3) in ref_locations, f"Expected a reference at main.ts:3, got {ref_locations}"

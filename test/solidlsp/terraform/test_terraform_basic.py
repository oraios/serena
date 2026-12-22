"""
Basic integration tests for the Terraform language server functionality.

These tests validate the functionality of the language server APIs
like request_references using the test repository.
"""

from unittest.mock import patch

import pytest

from solidlsp import SolidLanguageServer
from solidlsp.language_servers.terraform_ls import TerraformLS
from solidlsp.ls_config import LanguageServerId
from solidlsp.ls_types import SymbolKind
from test.conftest import language_server_tests_enabled
from test.solidlsp.conftest import format_symbol_for_assert, has_malformed_name, request_all_symbols


def test_cli_detection_accepts_opentofu() -> None:
    with patch(
        "solidlsp.language_servers.terraform_ls.shutil.which",
        side_effect=lambda executable: "/usr/bin/tofu" if executable == "tofu" else None,
    ):
        assert TerraformLS._ensure_tf_command_available() == "/usr/bin/tofu"


@pytest.mark.parametrize(("preferred_binary", "expected"), [("terraform", "/usr/bin/terraform"), ("tofu", "/usr/bin/tofu")])
def test_cli_detection_prefers_requested_binary(preferred_binary: str, expected: str) -> None:
    with patch(
        "solidlsp.language_servers.terraform_ls.shutil.which",
        side_effect=lambda executable: f"/usr/bin/{executable}",
    ):
        assert TerraformLS._ensure_tf_command_available(preferred_binary) == expected


def test_opentofu_cli_path_is_sent_to_terraform_ls() -> None:
    language_server = object.__new__(TerraformLS)
    language_server._terraform_cli_path = "/usr/bin/tofu"

    params = language_server._create_base_initialize_params()

    assert params["initializationOptions"]["terraform"]["path"] == "/usr/bin/tofu"


def test_opentofu_is_not_auto_enabled() -> None:
    """OpenTofu shares the .tf extension with Terraform, so it must be chosen explicitly."""
    auto_enabled = list(LanguageServerId.iter_all(include_experimental=False, include_secondary=False))
    assert LanguageServerId.TERRAFORM in auto_enabled
    assert LanguageServerId.OPENTOFU not in auto_enabled


@pytest.mark.skipif(
    not language_server_tests_enabled(LanguageServerId.OPENTOFU),
    reason="OpenTofu tests are disabled (neither tofu nor terraform CLI available)",
)
@pytest.mark.terraform
@pytest.mark.parametrize("language_server", [LanguageServerId.OPENTOFU], indirect=True)
def test_opentofu_state_encryption_symbols(language_server: SolidLanguageServer) -> None:
    """Test that the OpenTofu-specific state encryption block is represented in the document symbols."""
    symbols = language_server.request_document_symbols("encryption.tf").get_all_symbols_and_roots()
    symbol_names = {s["name"] for s in symbols[0]}
    assert {"encryption", 'key_provider "pbkdf2" "state_key"', 'method "aes_gcm" "state_method"', "state"} <= symbol_names


@pytest.mark.skipif(
    not language_server_tests_enabled(LanguageServerId.TERRAFORM), reason="Terraform tests are disabled (terraform CLI not available)"
)
@pytest.mark.terraform
class TestLanguageServerBasics:
    """Test basic functionality of the Terraform language server."""

    @pytest.mark.parametrize("language_server", [LanguageServerId.TERRAFORM], indirect=True)
    def test_basic_definition(self, language_server: SolidLanguageServer) -> None:
        """Test basic definition lookup functionality."""
        # Simple test to verify the language server is working
        file_path = "main.tf"
        # Just try to get document symbols - this should work without hanging
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()
        assert len(symbols) > 0, "Should find at least some symbols in main.tf"

    @pytest.mark.parametrize("language_server", [LanguageServerId.TERRAFORM], indirect=True)
    def test_request_references_aws_instance(self, language_server: SolidLanguageServer) -> None:
        """Test request_references on an aws_instance resource."""
        # Get references to an aws_instance resource in main.tf
        file_path = "main.tf"
        # Find aws_instance resources
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()
        aws_instance_symbol = next((s for s in symbols[0] if s.get("name") == 'resource "aws_instance" "web_server"'), None)
        if not aws_instance_symbol or "selectionRange" not in aws_instance_symbol:
            raise AssertionError("aws_instance symbol or its selectionRange not found")
        sel_start = aws_instance_symbol["selectionRange"]["start"]
        references = language_server.request_references(file_path, sel_start["line"], sel_start["character"])
        assert len(references) >= 1, "aws_instance should be referenced at least once"

    @pytest.mark.parametrize("language_server", [LanguageServerId.TERRAFORM], indirect=True)
    def test_request_references_variable(self, language_server: SolidLanguageServer) -> None:
        """Test request_references on a variable."""
        # Get references to a variable in variables.tf
        file_path = "variables.tf"
        # Find variable definitions
        symbols = language_server.request_document_symbols(file_path).get_all_symbols_and_roots()
        var_symbol = next((s for s in symbols[0] if s.get("name") == 'variable "instance_type"'), None)
        if not var_symbol or "selectionRange" not in var_symbol:
            raise AssertionError("variable symbol or its selectionRange not found")
        sel_start = var_symbol["selectionRange"]["start"]
        references = language_server.request_references(file_path, sel_start["line"], sel_start["character"])
        assert len(references) >= 1, "variable should be referenced at least once"

    @pytest.mark.parametrize("language_server", [LanguageServerId.TERRAFORM], indirect=True)
    def test_bare_symbol_names(self, language_server) -> None:
        all_symbols = request_all_symbols(language_server)
        malformed_symbols = []
        for s in all_symbols:
            if s["kind"] == SymbolKind.Class:
                continue
            if has_malformed_name(s):
                malformed_symbols.append(s)
        if malformed_symbols:
            pytest.fail(
                f"Found malformed symbols: {[format_symbol_for_assert(sym) for sym in malformed_symbols]}",
                pytrace=False,
            )

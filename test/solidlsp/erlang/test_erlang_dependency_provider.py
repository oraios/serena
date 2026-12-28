"""Tests for Erlang Language Server dependency resolution and installation."""

from pathlib import Path
from unittest.mock import patch

import pytest

from solidlsp.language_servers.erlang_language_server import (
    ELP_ASSET_PLATFORM_BY_ID,
    ELP_EXECUTABLE_NAME_BY_PLATFORM_ID,
    ELP_OTP_BUILD,
    ELP_VERSION,
    ErlangLanguageServer,
)
from solidlsp.ls_utils import PlatformId
from solidlsp.settings import SolidLSPSettings

ELP_ALLOWED_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")

# SHA256 of the pinned release assets, kept in src/solidlsp/resources/downloaded_dependency_hashes.json
ELP_ASSET_SHA256_BY_PLATFORM_ID: dict[PlatformId, str] = {
    PlatformId.LINUX_x64: "aa6c2116e7d12960ea41f6166f2a5fbcaab328914ab01c52be3f1826030d01aa",
    PlatformId.LINUX_arm64: "fd6e6aa58421e0eb45a595826de18b45e156ccc6b3cd6645e7c1d683c4385365",
    PlatformId.OSX_x64: "b8423734ffd81100ee3b823aacd23a9289b0b2909796c1b3f2d19b2c19ca726e",
    PlatformId.OSX_arm64: "f3540d21d093b7f9d9bf5f1bfaacb460ea816e8d38153df674645fc30e5e2064",
    PlatformId.WIN_x64: "180d72a68f3389a6d626e7a70bd9ac1db91ca0b7a81aa575cdccbc2f779a326e",
}


@pytest.fixture
def provider(tmp_path: Path) -> ErlangLanguageServer.DependencyProvider:
    return ErlangLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({}),
        str(tmp_path / "language-server-resources"),
    )


def test_launch_command_uses_elp_server(provider: ErlangLanguageServer.DependencyProvider) -> None:
    assert provider._create_launch_command("/tmp/elp") == ["/tmp/elp", "server"]


def test_ls_path_override_bypasses_download(tmp_path: Path) -> None:
    custom_provider = ErlangLanguageServer.DependencyProvider(
        SolidLSPSettings.CustomLSSettings({"ls_path": "/opt/elp"}),
        str(tmp_path / "language-server-resources"),
    )

    assert custom_provider.create_launch_command() == ["/opt/elp", "server"]


@pytest.mark.parametrize(
    ("platform_id", "asset_platform", "executable_name"),
    [
        (PlatformId.LINUX_x64, "linux-x86_64-unknown-linux-gnu", "elp"),
        (PlatformId.LINUX_arm64, "linux-aarch64-unknown-linux-gnu", "elp"),
        (PlatformId.OSX_x64, "macos-x86_64-apple-darwin", "elp"),
        (PlatformId.OSX_arm64, "macos-aarch64-apple-darwin", "elp"),
        (PlatformId.WIN_x64, "windows-x86_64-pc-windows-msvc", "elp.exe"),
    ],
)
def test_managed_download_uses_pinned_verified_release_asset(
    tmp_path: Path, platform_id: PlatformId, asset_platform: str, executable_name: str
) -> None:
    dependency = ErlangLanguageServer.DependencyProvider._create_dep_elp(platform_id)
    asset_name = f"elp-{asset_platform}-otp-{ELP_OTP_BUILD}.tar.gz"
    url = f"https://github.com/WhatsApp/erlang-language-platform/releases/download/{ELP_VERSION}/{asset_name}"

    with patch("solidlsp.dependency_provider.FileUtils.download_and_extract_archive_verified") as download:
        dependency.download_to(tmp_path)

    download.assert_called_once_with(
        url,
        str(tmp_path),
        archive_type="gztar",
        expected_sha256=ELP_ASSET_SHA256_BY_PLATFORM_ID[platform_id],
        allowed_hosts=ELP_ALLOWED_HOSTS,
    )
    assert ELP_ASSET_PLATFORM_BY_ID[platform_id] == asset_platform
    assert ELP_EXECUTABLE_NAME_BY_PLATFORM_ID[platform_id] == executable_name

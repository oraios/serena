"""Shared fixtures for tests of Serena's file editing operations."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from serena.agent import SerenaAgent
from serena.config.serena_config import ProjectConfig, SerenaConfig
from serena.jetbrains.jetbrains_plugin_client import JetBrainsPluginClient, ServerNotFoundError
from serena.language_backend import BuiltinLanguageBackend
from serena.project import Project


@pytest.fixture(scope="module")
def _headless_agent() -> Iterator[SerenaAgent]:
    config = SerenaConfig(language_backend=BuiltinLanguageBackend.JETBRAINS.get_instance()).with_headless_mode_overrides()
    agent = SerenaAgent(serena_config=config)
    try:
        yield agent
    finally:
        agent.on_shutdown()


@pytest.fixture
def file_editing_agent(tmp_path: Path, _headless_agent: SerenaAgent) -> Iterator[SerenaAgent]:
    """A real editor and fresh project with IDE discovery disabled."""
    project = Project(
        project_root=str(tmp_path.resolve()),
        project_config=ProjectConfig(project_name="editing", language_servers=[]),
        serena_config=_headless_agent.serena_config,
    )
    with (
        patch.object(JetBrainsPluginClient, "from_project", side_effect=ServerNotFoundError),
        _headless_agent.active_project_context(project),
    ):
        yield _headless_agent

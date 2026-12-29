import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from api.projects.deploy import deploy_project
from ayon_server.exceptions import ConflictException


def test_deploy_project_reports_duplicate_name() -> None:
    payload = SimpleNamespace(name="test", code="Tes", skeleton=False)
    existing_project = SimpleNamespace(name="Test", code="Tes", skeleton=False)
    user = SimpleNamespace(check_permissions=Mock())

    with patch(
        "api.projects.deploy.get_project_info",
        new=AsyncMock(return_value=existing_project),
    ) as get_project_info:
        with pytest.raises(ConflictException) as exc_info:
            asyncio.run(deploy_project(payload, user))

    # Lookup is by name only: a shared code is not a conflict
    get_project_info.assert_awaited_once_with("test", with_skeleton=True)
    assert str(exc_info.value) == "Project Test already exists"

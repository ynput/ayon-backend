"""Protect project management grants during access-group changes."""

from ayon_server.access.permissions import Permissions
from ayon_server.exceptions import ForbiddenException, NotFoundException
from ayon_server.lib.postgres import Postgres


async def lock_management_grants(project_names: list[str]) -> None:
    """Keep grant checks and writes consistent within the caller's transaction.

    Global writes take the studio lock exclusively; project operations share it
    and take their project locks in a consistent order.
    """
    await Postgres.advisory_xact_lock(
        "project-management:studio", shared="_" not in project_names
    )
    for project_name in sorted(set(project_names)):
        if project_name != "_":
            await Postgres.advisory_xact_lock(
                f"project-management:project:{project_name}"
            )


async def _management_grants(
    project_name: str,
) -> tuple[dict[str, bool], dict[str, bool]]:
    # Read the database rather than the asynchronously refreshed access-group cache.
    project = await Postgres.fetchrow(
        "SELECT data->>'isSkeleton' AS skeleton FROM public.projects WHERE name = $1",
        project_name,
    )
    if project is None:
        raise NotFoundException(f"Project {project_name} not found")

    async def read_grants(schema: str) -> dict[str, bool]:
        rows = await Postgres.fetch(f"SELECT name, data FROM {schema}.access_groups")
        return {
            row["name"]: Permissions.from_record(row["data"]).project.manage
            for row in rows
        }

    global_grants = await read_grants("public")
    project_overrides = {}
    if project["skeleton"] != "true":
        project_overrides = await read_grants(f"project_{project_name}")
    return global_grants, project_overrides


async def ensure_management_group_unchanged(
    project_name: str, group_name: str, permissions: Permissions | None
) -> None:
    """Reject changes to a group's management grant or its inheritance.

    None represents deleting a project override and restoring the global grant.
    """
    _, overrides = await _management_grants(project_name)
    has_override = group_name in overrides
    changes_override = (permissions is not None) != has_override
    changes_grant = (
        permissions is not None
        and has_override
        and permissions.project.manage != overrides[group_name]
    )
    if changes_override or changes_grant:
        raise ForbiddenException(
            "Only global managers can change project management grants or inheritance"
        )


async def ensure_management_membership_unchanged(
    project_name: str, previous_groups: list[str], new_groups: list[str]
) -> None:
    """Reject membership changes that grant or revoke project management."""
    global_grants, overrides = await _management_grants(project_name)
    effective = global_grants | overrides
    before = any(effective.get(name, False) for name in previous_groups)
    after = any(effective.get(name, False) for name in new_groups)
    if before != after:
        raise ForbiddenException(
            "Only global managers can grant or revoke project management rights"
        )

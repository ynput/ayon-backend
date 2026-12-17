"""Protect project management grants during access-group changes."""

from ayon_server.access.permissions import Permissions
from ayon_server.exceptions import ForbiddenException, NotFoundException
from ayon_server.lib.postgres import Postgres


async def lock_project_management(project_names: list[str]) -> None:
    """Keep grant checks and writes consistent within the caller's transaction."""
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

    schemas = ["public"]
    if project["skeleton"] != "true":
        schemas.append(f"project_{project_name}")
    grants = []
    for schema in schemas:
        rows = await Postgres.fetch(f"SELECT name, data FROM {schema}.access_groups")
        grants.append(
            {
                row["name"]: Permissions.from_record(row["data"]).project.manage
                for row in rows
            }
        )
    return grants[0], grants[1] if len(grants) > 1 else {}


async def ensure_management_group_unchanged(
    project_name: str, group_name: str, permissions: Permissions | None
) -> None:
    """Reject changes to a group's management grant or its inheritance.

    None represents deleting a project override and restoring the global grant.
    """
    global_grants, overrides = await _management_grants(project_name)
    inherited = global_grants.get(group_name, False)
    before = overrides.get(group_name, inherited)
    after = inherited if permissions is None else permissions.project.manage
    has_override = group_name in overrides
    creates_or_deletes_override = (permissions is not None) != has_override
    if before != after or creates_or_deletes_override:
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

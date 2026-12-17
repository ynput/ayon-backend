from typing import Any

from ayon_server.access.utils import ensure_entity_access
from ayon_server.entities import ProjectEntity, UserEntity
from ayon_server.entities.core.projectlevel import ProjectLevelEntity
from ayon_server.exceptions import ForbiddenException
from ayon_server.lib.postgres import Postgres
from ayon_server.types import AccessType, OPModel


class ShareOption(OPModel):
    share_type: str
    value: str
    name: str
    label: str
    attribute: str | None = None


class EntityAccessHelper:
    NO_ACCESS = 0
    READ = 10
    UPDATE = 20
    MANAGE = 30

    @classmethod
    async def check(
        cls,
        user: UserEntity,
        *,
        access: dict[str, Any] | None = None,
        level: int = 0,
        owner: str | None = None,
        project: ProjectEntity | None = None,
        default_open: bool = True,
        ignore_manager: bool = False,
        studio_scope: bool = False,
    ) -> None:
        """Raise ForbiddenException when the user lacks the access level.

        `ignore_manager` checks the entity's sharing settings only, without the
        access managers and admins get from their role.

        `studio_scope` marks a studio-wide entity (no project), such as a studio
        view: the user's access groups in any project count.
        """
        _ = access, user, level, owner, ignore_manager, studio_scope

        if owner and user.name == owner:
            return

        if default_open:
            return

        raise ForbiddenException()

    @classmethod
    async def sql_condition(
        cls,
        user: UserEntity,
        *,
        level: int = 0,
        project: ProjectEntity | None = None,
        default_open: bool = True,
    ) -> str | None:
        """Return an SQL condition on the `access` and `owner` columns.

        It matches at least every row `check` allows, so resolvers can filter
        in the query instead of dropping rows from a page. `check` still runs
        on every row returned. None when there is nothing to filter.
        """
        _ = user, level, project, default_open
        return None

    @classmethod
    async def get_share_options(
        cls,
        user: UserEntity,
        project_name: str | None = None,
    ) -> list[ShareOption]:
        query = """
            SELECT share_type, name, label, value
            FROM public.share_options
            WHERE user_name = $1 AND project_name = $2
        """
        try:
            res = await Postgres.fetch(
                query,
                user.name,
                project_name,
            )
        except Postgres.UndefinedTableError:
            raise NotImplementedError("Sharing module is not installed.")

        if not res:
            return []
        return [
            ShareOption(
                share_type=row["share_type"],
                name=row["value"],
                label=row["label"],
                value=row["value"],
            )
            for row in res
        ]

    @classmethod
    async def ensure_entity_access(
        cls,
        user: UserEntity,
        entity: ProjectLevelEntity,
        level: int = READ,
    ) -> None:
        """Ensure that the user has the required access level to the entity."""

        _level: AccessType

        if level >= cls.MANAGE:
            _level = "delete"
        elif level >= cls.UPDATE:
            _level = "update"
        elif level >= cls.READ:
            _level = "read"
        else:
            return

        await ensure_entity_access(
            user,
            entity.project_name,
            entity.entity_type,
            entity.id,
            _level,
        )

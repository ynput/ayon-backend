from datetime import datetime
from typing import Annotated, Any

import strawberry
from strawberry.scalars import JSON

from ayon_server.activities.activity_categories import ActivityCategories
from ayon_server.activities.guest_access import get_guest_activity_category
from ayon_server.entities.core.attrib import resolve_attrib
from ayon_server.entities.project import ProjectEntity
from ayon_server.entities.user import UserEntity
from ayon_server.exceptions import AyonException, ForbiddenException
from ayon_server.graphql.nodes.common import AttribNamesArgument, BaseNode
from ayon_server.graphql.plain_resolvers import register_plain_resolver
from ayon_server.graphql.resolvers.common import argdesc
from ayon_server.graphql.resolvers.field_stats import MetricTargetInput
from ayon_server.graphql.resolvers.pagination import encode_row_cursor
from ayon_server.graphql.types import BaseConnection, BaseEdge, ColumnStats, Info
from ayon_server.graphql.utils import attrib_to_json, process_attrib_data
from ayon_server.helpers.entity_access import EntityAccessHelper
from ayon_server.logging import logger
from ayon_server.utils import json_dumps

#
# Entity list item
#


@strawberry.type
class EntityListItemEdge(BaseEdge):
    id: str = strawberry.field()
    project_name: str = strawberry.field()

    entity_type: str = strawberry.field()
    entity_id: str = strawberry.field()
    position: int = strawberry.field(default=0)

    folder_path: str = strawberry.field(default="")

    tags: list[str] = strawberry.field(default_factory=list)

    created_by: str | None = strawberry.field(default=None)
    updated_by: str | None = strawberry.field(default=None)
    created_at: datetime = strawberry.field(default=None)
    updated_at: datetime = strawberry.field(default=None)

    cursor: str | None = strawberry.field(default=None)

    _entity: BaseNode | BaseNode | None = strawberry.field(default=None)
    _forbidden: bool = strawberry.field(default=False)
    _data: strawberry.Private[dict[str, Any]]
    _attrib: strawberry.Private[dict[str, Any]]  # actual attrib data
    _list_attributes: strawberry.Private[dict[str, str]]  # list attribute types
    _user: strawberry.Private[UserEntity]
    _processed_attrib: strawberry.Private[dict[str, Any] | None] = None

    def _entity_values(self, with_item_values: bool) -> dict[str, Any]:
        """Attributes of the listed entity, with the item's values over them or not."""
        if (entity := self._entity) is None or self._forbidden:
            return {}

        item = (self._attrib or {}) if with_item_values else {}
        item = {k: v for k, v in item.items() if v is not None}
        list_attributes = self._list_attributes if with_item_values else {}
        # Attributes of the list item override the entity's own ones
        # (empty values don't, the entity's value is used).
        # List attributes (list_attributes) are not entity attributes.
        own = {**(getattr(entity, "_attrib", None) or {}), **item}
        resolved = resolve_attrib(
            self.entity_type,
            {k: v for k, v in own.items() if k not in list_attributes},
            inherited=getattr(entity, "_inherited_attrib", None),
            project=getattr(entity, "_project_attrib", None),
        )
        values = {
            **resolved.values,
            **{k: v for k, v in own.items() if k in list_attributes},
        }
        return process_attrib_data(
            values,
            user=self._user,
            project_name=self.project_name,
            list_attribute_config=list_attributes,
        )

    def processed_attrib(self) -> dict[str, Any]:
        if self._processed_attrib is None:
            self._processed_attrib = self._entity_values(with_item_values=True)
        return self._processed_attrib

    def own_attrib_names(self) -> list[str]:
        values = self.processed_attrib()
        return [
            key
            for key, value in (self._attrib or {}).items()
            if value is not None and key in values
        ]

    # attrib, itemAttrib and entityAttrib are resolved by the plain resolvers
    # below (see plain_resolvers), these methods keep them declared in the schema.

    @strawberry.field()
    def attrib(self, names: AttribNamesArgument = None) -> JSON:
        """Attributes of the entity with the list item's values over them."""
        return JSON(_resolve_item_attrib(self, None, names))

    @strawberry.field()
    def item_attrib(self, names: AttribNamesArgument = None) -> JSON:
        """Values set on the list item itself (the ones named in `ownAttrib`).

        The list's own attributes and the entity's attributes the list
        overrides, without the entity's other values.
        """
        return JSON(_resolve_item_own_attrib(self, None, names))

    @strawberry.field()
    def all_attrib(self) -> str:
        """Legacy: attrib as a JSON string."""
        return json_dumps(self.processed_attrib())

    @strawberry.field()
    def own_attrib(self) -> list[str]:
        """Names of the attributes set on the list item itself.

        The list's own attributes and the entity's attributes the list overrides.
        Only the ones returned in `attrib`: not the empty values, attributes
        no longer configured or defined, or ones the user can't read.
        """
        return self.own_attrib_names()

    @strawberry.field()
    def entity_attrib(self, names: AttribNamesArgument = None) -> JSON:
        """Attributes of the entity, without the list item's values."""
        return JSON(_resolve_item_entity_attrib(self, None, names))

    @strawberry.field()
    def data(self) -> str:
        """Data field is a JSON string."""
        return json_dumps(self._data or {})

    @strawberry.field(description="Item node")
    async def node(self, info: Info) -> "BaseNode | BaseNode | None":
        if self._forbidden:
            return None
        if self._entity:
            return self._entity
        if self.entity_type == "folder":
            loader = info.context["folder_loader"]
            parser = info.context["folder_from_record"]
        elif self.entity_type == "version":
            loader = info.context["version_loader"]
            parser = info.context["version_from_record"]
        elif self.entity_type == "product":
            loader = info.context["product_loader"]
            parser = info.context["product_from_record"]
        elif self.entity_type == "task":
            loader = info.context["task_loader"]
            parser = info.context["task_from_record"]
        elif self.entity_type == "representation":
            loader = info.context["representation_loader"]
            parser = info.context["representation_from_record"]
        else:
            raise AyonException("Unknown entity type in entity list item.")
        record = await loader.load((self.project_name, self.entity_id))
        return await parser(self.project_name, record, info.context)

    @classmethod
    async def from_record(
        cls,
        project_name: str,
        record: dict[str, Any],
        context: dict[str, Any],
    ) -> "EntityListItemEdge":
        entity: BaseNode | BaseNode | None = None
        vdict = {}
        for k, v in record.items():
            if k.startswith("_entity_"):
                k = k.removeprefix("_entity_")
                vdict[k] = v

        if vdict:
            getter_name = f"{context['entity_type']}_from_record"
            if getter := context.get(getter_name):
                # logger.trace(f"Using {getter_name} to get entity")
                entity = await getter(project_name, vdict, context)

        folder_path = record.get("folder_path", "")
        node_access_forbidden = False
        cursor = record["cursor"]
        if access_checker := (context or {}).get("access_checker"):
            if folder_path and not access_checker[folder_path]:
                logger.trace(f"Access denied for {folder_path}")
                node_access_forbidden = True
                # Its sort values would leak the hidden entity's data:
                # the cursor refers to the item by ID instead
                cursor = encode_row_cursor(record["id"])

        return cls(
            project_name=project_name,
            id=record["id"],
            entity_type=context["entity_type"],
            entity_id=record["entity_id"],
            position=record["position"],
            folder_path=folder_path,
            tags=record["tags"] or [],
            created_by=record["created_by"],
            updated_by=record["updated_by"],
            created_at=record["created_at"],
            updated_at=record["updated_at"],
            cursor=cursor,
            _data=record["data"],
            _attrib=record["attrib"],
            _list_attributes=context.get("list_attributes", {}).get(
                record["entity_list_id"], {}
            ),
            _entity=entity,
            _forbidden=node_access_forbidden,
            _user=context["user"],
        )


def _resolve_item_attrib(
    source: EntityListItemEdge, info: Any, names: list[str] | None = None
) -> dict[str, Any]:
    return attrib_to_json(source.entity_type, source.processed_attrib(), names=names)


def _resolve_item_own_attrib(
    source: EntityListItemEdge, info: Any, names: list[str] | None = None
) -> dict[str, Any]:
    values = source.processed_attrib()
    own = source.own_attrib_names()
    if names is not None:
        requested = set(names)
        own = [key for key in own if key in requested]
    # only the values set on the item: unlike `names` elsewhere,
    # the requested names the item doesn't set are left out
    return attrib_to_json(source.entity_type, {key: values[key] for key in own})


def _resolve_item_entity_attrib(
    source: EntityListItemEdge, info: Any, names: list[str] | None = None
) -> dict[str, Any]:
    values = source._entity_values(with_item_values=False)
    return attrib_to_json(source.entity_type, values, names=names)


register_plain_resolver(EntityListItemEdge, "attrib", _resolve_item_attrib)
register_plain_resolver(EntityListItemEdge, "itemAttrib", _resolve_item_own_attrib)
register_plain_resolver(EntityListItemEdge, "entityAttrib", _resolve_item_entity_attrib)


@strawberry.type
class EntityListItemsConnection(BaseConnection):
    edges: list[EntityListItemEdge] = strawberry.field(default_factory=list)
    field_stats: list[ColumnStats] = strawberry.field(default_factory=list)


#
# Entity list
#


@strawberry.type
class EntityListNode:
    project_name: str = strawberry.field()

    id: str = strawberry.field()
    entity_type: str = strawberry.field()
    entity_list_type: str = strawberry.field()
    entity_list_folder_id: str | None = strawberry.field(default=None)
    label: str = strawberry.field()

    access: str = strawberry.field(default="{}")  # JSON string of access dict
    all_attrib: str = strawberry.field(default="{}")  # JSON string of all attrib keys

    tags: list[str] = strawberry.field(default_factory=list)

    activity_categories: list[str] = strawberry.field(default_factory=list)

    owner: str | None = strawberry.field(default=None)
    active: bool = strawberry.field()

    created_at: datetime = strawberry.field()
    updated_at: datetime = strawberry.field()

    created_by: str | None = strawberry.field(default=None)
    updated_by: str | None = strawberry.field(default=None)

    _data: strawberry.Private[dict[str, Any]]
    _access: strawberry.Private[dict[str, Any]]  # access data

    @strawberry.field()
    def count(self) -> int:
        """Count of items in the list."""
        return self._data.get("count", 0)

    @strawberry.field()
    def data(self) -> str:
        """Data field is a JSON string."""
        return json_dumps(self._data or {})

    @strawberry.field()
    def attributes(self) -> str:
        attrs = self._data.get("attributes", [])
        return json_dumps(attrs)

    @strawberry.field
    async def items(
        self,
        info: Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        sort_by: list[str] | None = None,
        accessible_only: bool = False,
        filter: str | None = None,
        search: Annotated[str | None, argdesc("Fuzzy text search filter")] = None,
        featured_only: Annotated[
            list[str] | None,
            argdesc(
                "Version lists only. Keep the items that are the featured version "
                "of their product, based on the order of flags, that can be "
                "'hero', 'latestDone' and 'latest'. Same as featuredOnly of versions."
            ),
        ] = None,
        calculate_statistics: Annotated[
            bool, argdesc("Whether to calculate column statistics")
        ] = False,
        calculate_specific_statistics: Annotated[
            list[MetricTargetInput] | None,
            argdesc(
                "Map of attribute names to lists of desired statistical aggregations"
            ),
        ] = None,
    ) -> EntityListItemsConnection:
        if first is None and last is None:
            first = 200

        resolver = info.context["entity_list_items_resolver"]
        return await resolver(
            root=self,
            info=info,
            first=first,
            after=after,
            last=last,
            before=before,
            sort_by=sort_by,
            filter=filter,
            search=search,
            featured_only=featured_only,
            accessible_only=accessible_only,
            calculate_statistics=calculate_statistics,
            calculate_specific_statistics=calculate_specific_statistics,
        )

    @strawberry.field
    async def access_level(
        self,
        info: Info,
    ) -> int:
        user = info.context["user"]
        access_level = EntityAccessHelper.MANAGE
        try:
            await EntityAccessHelper.check(
                user,
                access=self._access,
                level=EntityAccessHelper.MANAGE,
                owner=self.owner,
                project=info.context.get("project"),
                default_open=True,
            )
        except ForbiddenException as e:
            access_level = e.extra.get("access_level", 10)
        return access_level


async def get_activity_categories(
    project: ProjectEntity,
    user: UserEntity,
    record: dict[str, Any],
    context: dict[str, Any],
) -> list[str]:
    # The same for every list of the project: once per request
    writable = context.setdefault("writable_activity_categories", {})
    if project.name not in writable:
        writable[project.name] = await ActivityCategories.get_accessible_categories(
            user,
            project=project,
            level=EntityAccessHelper.UPDATE,
        )
    writable_categories = writable[project.name]

    if user.is_guest:
        # Guests comment in the category set for them on the list
        # (the same rules as when they comment, see post_project_activity)
        category = await get_guest_activity_category(
            user, project, record.get("id"), entity_list=record
        )
        if category not in writable_categories:
            return []
        return [category]

    return writable_categories


async def entity_list_from_record(
    project_name: str,
    record: dict[str, Any],
    context: dict[str, Any],
) -> EntityListNode:
    data = dict(record.get("data") or {})
    user = context.get("user")
    project = context.get("project")

    if not (user and project):
        raise AyonException(
            "User and project must be provided in context. This should not happen"
        )

    data.pop("publicLinks", None)  # Do not expose public links in GraphQL API

    entity_list_folder_id = record.get("entity_list_folder_id")

    if user:
        if ga := user.get_guest_access(
            project_name=project_name,
            type="entityList",
            id=record.get("id"),
        ):
            activity_category = ga.get("activityCategory")
            activity_categories = [activity_category] if activity_category else []

        else:
            await EntityAccessHelper.check(
                user,
                access=record.get("access"),
                level=EntityAccessHelper.READ,
                owner=record.get("owner"),
                project=context.get("project"),
                default_open=True,
            )

            activity_categories = await get_activity_categories(
                project, user, record, context
            )

    else:
        activity_categories = []

    if user.is_guest:
        data = {}

    return EntityListNode(
        project_name=project_name,
        id=record["id"],
        entity_list_type=record["entity_list_type"],
        entity_list_folder_id=entity_list_folder_id,
        entity_type=record["entity_type"],
        label=record["label"],
        access=json_dumps(record.get("access") or {}),
        all_attrib=json_dumps(record.get("attrib") or {}),
        tags=record["tags"] or [],
        owner=record["owner"],
        active=record["active"],
        activity_categories=activity_categories,
        created_at=record["created_at"],
        updated_at=record["updated_at"],
        created_by=record["created_by"],
        updated_by=record["updated_by"],
        _data=data,
        _access=record.get("access") or {},
    )


EntityListNode.from_record = entity_list_from_record  # type: ignore

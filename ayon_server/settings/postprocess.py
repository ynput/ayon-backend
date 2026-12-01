import collections
import functools
import inspect
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ValidationError

from ayon_server.enum.enum_item import EnumItem
from ayon_server.exceptions import AyonException
from ayon_server.logging import logger
from ayon_server.models.field_info import (
    get_field_extra,
    get_inner_type,
    iter_annotation_types,
)
from ayon_server.settings.common import BaseSettingsModel
from ayon_server.types import camelize
from ayon_server.utils import maybe_run_async


def parse_enum_items(enum: Any) -> list[EnumItem]:
    """Normalize enum items from settings to EnumItem.

    Items can be EnumItem, dicts with value and label, or strings.
    """
    result: list[EnumItem] = []
    if not isinstance(enum, list):
        return result
    for item in enum:
        if isinstance(item, EnumItem):
            result.append(item)
        elif isinstance(item, str):
            result.append(EnumItem(value=item, label=item))
        elif isinstance(item, dict):
            value = item.get("value")
            label = item.get("label")
            if value is None or label is None:
                logger.warning(f"Invalid enumerator item: {item}")
                continue
            try:
                result.append(EnumItem(**item))
                continue
            except ValidationError as e:
                logger.warning(f"Invalid enumerator item {item}: {e}")
            # Keep the item usable when only its extra fields are invalid
            try:
                result.append(EnumItem(value=value, label=label))
            except ValidationError:
                pass
    return result


def apply_enum_items(prop: dict[str, Any], enum_items: list[EnumItem]) -> None:
    """Set enum values and items on a schema property."""
    values = [item.value for item in enum_items]
    if "items" in prop:
        # props.items.enum is for multiselect
        prop["items"] = {"type": "string", "enum": values}
        prop.pop("enum", None)
        prop["uniqueItems"] = True
    else:
        # while props.enum is for single-select
        prop["enum"] = values

    # enum item data is our own, shared by items.enum and enum,
    # so we put it to the schema top level
    if enum_items:
        prop["enumItems"] = [
            item.model_dump(
                mode="json",
                by_alias=True,
                exclude_none=True,
                exclude_defaults=True,
                # settings widgets do not search by it
                exclude={"fulltext"},
            )
            for item in enum_items
        ]

    # Kept for clients that don't read enumItems yet. A label equal to
    # the value is the default, so plain string enums send none.
    labels = {item.value: item.label for item in enum_items if item.label != item.value}
    if labels:
        prop["enumLabels"] = labels


async def process_functional_enum(
    enum_resolver: Callable[..., Any],
    context: dict[str, Any] | None = None,
) -> list[EnumItem]:
    if context is None:
        context = {}

    # enum_resolver could use partial for passing arguments in
    partial_kwargs = {}
    if isinstance(enum_resolver, functools.partial):
        partial_kwargs = enum_resolver.keywords
        enum_resolver = enum_resolver.func

    resolver_args = inspect.getfullargspec(enum_resolver).args

    ctx_data = {}
    for key in resolver_args:
        if key in context:
            ctx_data[key] = context[key]
        elif key in partial_kwargs:
            ctx_data[key] = partial_kwargs[key]
        else:
            ctx_data[key] = None

    enum = await maybe_run_async(enum_resolver, **ctx_data)
    return parse_enum_items(enum)


async def postprocess_settings_schema(  # noqa
    schema: dict[str, Any],
    model: type[BaseModel],
    is_top_level: bool = True,
    context: dict[str, Any] | None = None,
) -> None:
    """Post-process exported JSON schema.

    Apply custom attributes to the settings schema.
    That includes layout, custom widgets, enumerators and
    grouping.

    We use this instead of pydantic schema_extra classmethod,
    because we need to support async functions passed to
    enum_resolver argument.

    It is called (and only used) in .../schema requests for
    addon settings and anatomy presets.
    """

    if context is None:
        context = {}

    # Plain models (e.g. the project attributes) are not groups
    is_group = getattr(model.__private_attributes__.get("_isGroup"), "default", False)
    schema["isgroup"] = is_group
    if "title" in schema:
        del schema["title"]

    for attr in ("title", "layout", "dependencies"):
        if pattr := model.__private_attributes__.get(f"_{attr}"):
            if pattr.default is not None:
                schema[attr] = pattr.default

    for name, prop in schema.get("properties", {}).items():
        for key in tuple(prop.keys()):
            if key in ("enum_resolver", "required_items"):
                del prop[key]

        if field := model.model_fields.get(name):
            field_extra = get_field_extra(field)
            enum_items: list[EnumItem] = []
            is_enum = False
            if enum := field_extra.get("enum"):
                is_enum = True
                enum_items = parse_enum_items(enum)

            elif enum_resolver := field_extra.get("enum_resolver"):
                is_enum = True

                if isinstance(enum_resolver, str):
                    prop["x-enum-resolver"] = enum_resolver
                    prop["x-enum-resolver-settings"] = field_extra.get(
                        "enum_resolver_settings"
                    )

                else:
                    try:
                        enum_items = await process_functional_enum(
                            enum_resolver, context
                        )
                    except AyonException as e:
                        prop["placeholder"] = e.detail
                        prop["disabled"] = True

            if is_enum:
                apply_enum_items(prop, enum_items)

            scope = field_extra.get("scope")
            if scope is None or (not isinstance(scope, list)):
                prop["scope"] = ["project", "studio"]
            else:
                # TODO assert scope is valid ('project', 'studio' and/or 'site')
                prop["scope"] = scope

            for extra_field_name in (
                "section",
                "widget",
                "layout",
                "tags",
                "placeholder",
                "required_items",
                "conditional_enum",
            ):
                if extra_field := field_extra.get(extra_field_name):
                    if camelize(extra_field_name) not in prop:
                        prop[camelize(extra_field_name)] = extra_field

            # Support for VERY CUSTOM widgets, which would be otherwise
            # redered as arrays or objects.
            field_type = get_inner_type(field.annotation)
            if inspect.isclass(field_type):
                match field_type.__name__:
                    case "ColorRGB_hex":
                        prop["type"] = "string"
                        prop["widget"] = "color"
                        prop["colorFormat"] = "hex"
                        prop["colorAlpha"] = False
                    case "ColorRGBA_hex":
                        prop["type"] = "string"
                        prop["widget"] = "color"
                        prop["colorFormat"] = "hex"
                        prop["colorAlpha"] = True
                    case "ColorRGB_float":
                        prop["type"] = "string"
                        prop["widget"] = "color"
                        prop["colorFormat"] = "float"
                        prop["colorAlpha"] = False
                    case "ColorRGBA_float":
                        prop["type"] = "string"
                        prop["widget"] = "color"
                        prop["colorFormat"] = "float"
                        prop["colorAlpha"] = True
                    case "ColorRGB_uint8":
                        prop["type"] = "string"
                        prop["widget"] = "color"
                        prop["colorFormat"] = "uint8"
                        prop["colorAlpha"] = False
                    case "ColorRGBA_uint8":
                        prop["type"] = "string"
                        prop["widget"] = "color"
                        prop["colorFormat"] = "uint8"
                        prop["colorAlpha"] = True

    if not is_top_level:
        return

    submodels: dict[str, type[BaseSettingsModel]] = {}
    submodels_deque: collections.deque[Any] = collections.deque()
    submodels_deque.append(model)
    while submodels_deque:
        parent = submodels_deque.popleft()

        if not inspect.isclass(parent):
            continue

        if parent.__name__ in submodels:
            continue

        try:
            if not issubclass(parent, BaseSettingsModel):
                continue
        except TypeError:
            # This happens when parent is not a class
            # but a weird field such as Tuple[...]
            continue

        submodels[parent.__name__] = parent

        for field in parent.model_fields.values():
            submodels_deque.extend(iter_annotation_types(field.annotation))

    for definition_name, definition in schema.get("definitions", {}).items():
        if definition_name not in submodels:
            continue
        await postprocess_settings_schema(
            definition,
            submodels[definition_name],
            is_top_level=False,
            context=context,
        )

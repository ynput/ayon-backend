import collections
import functools
import inspect
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from ayon_server.enum.enum_item import EnumItem
from ayon_server.exceptions import AyonException
from ayon_server.logging import logger
from ayon_server.models.field_info import (
    get_field_extra,
    get_inner_type,
    iter_annotation_types,
)
from ayon_server.settings.common import BaseSettingsModel
from ayon_server.types import SimpleValue, camelize
from ayon_server.utils import maybe_run_async


class EnumData:
    """Enum values and per-item metadata, as sent in the settings schema.

    Labels, icons and colors are maps keyed by value, shared by
    `enum` (single-select) and `items.enum` (multiselect).
    """

    def __init__(self) -> None:
        self.values: list[SimpleValue] = []
        self.labels: dict[SimpleValue, str] = {}
        self.icons: dict[SimpleValue, Any] = {}
        self.colors: dict[SimpleValue, str] = {}

    def add(self, item: Any) -> None:
        if isinstance(item, str):
            self.values.append(item)
            return

        if isinstance(item, EnumItem):
            item_data = {
                "value": item.value,
                "label": item.label,
                "icon": item.icon,
                "color": item.color,
            }
        elif isinstance(item, dict):
            if "value" not in item or "label" not in item:
                logger.warning(f"Invalid enumerator item: {item}")
                return
            item_data = item
        else:
            return

        value = item_data["value"]
        self.values.append(value)
        self.labels[value] = item_data["label"]
        if icon := item_data.get("icon"):
            if isinstance(icon, BaseModel):
                icon = icon.model_dump(exclude_none=True, by_alias=True)
            self.icons[value] = icon
        if color := item_data.get("color"):
            self.colors[value] = color

    def apply_to(self, prop: dict[str, Any]) -> None:
        # enum metadata is our own, shared by items.enum and enum,
        # so we put it to the schema top level
        if self.labels:
            prop["enumLabels"] = self.labels
        if self.icons:
            prop["enumIcons"] = self.icons
        if self.colors:
            prop["enumColors"] = self.colors


async def process_functional_enum(
    enum_resolver: Callable[..., Any],
    context: dict[str, Any] | None = None,
) -> EnumData:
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

    enum_data = EnumData()
    if not isinstance(enum, list):
        return enum_data
    for item in enum:
        enum_data.add(item)
    return enum_data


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
            enum_data = EnumData()
            is_enum = False
            if enum := field_extra.get("enum"):
                is_enum = True

                for item in enum:
                    enum_data.add(item)

            elif enum_resolver := field_extra.get("enum_resolver"):
                is_enum = True

                if isinstance(enum_resolver, str):
                    prop["x-enum-resolver"] = enum_resolver
                    prop["x-enum-resolver-settings"] = field_extra.get(
                        "enum_resolver_settings"
                    )

                else:
                    try:
                        enum_data = await process_functional_enum(
                            enum_resolver, context
                        )
                    except AyonException as e:
                        prop["placeholder"] = e.detail
                        prop["disabled"] = True

            if is_enum:
                if "items" in prop:
                    # props.items.enum is for multiselect
                    prop["items"] = {"type": "string"}
                    prop["items"]["enum"] = enum_data.values
                    prop.pop("enum", None)
                    prop["uniqueItems"] = True
                else:
                    # while props.enum is for single-select
                    prop["enum"] = enum_data.values

                enum_data.apply_to(prop)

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

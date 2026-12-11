"""Settings schemas include the defaults of nested models (default_factory)."""

import copy
from typing import Any

from ayon_server.settings import BaseSettingsModel, SettingsField
from ayon_server.settings.postprocess import populate_schema_defaults


class Inner(BaseSettingsModel):
    a: int = SettingsField(3)
    tags: list[str] = SettingsField(default_factory=lambda: ["x"])
    global_: int = SettingsField(1, alias="global")


class Item(BaseSettingsModel):
    name: str = SettingsField("n")


class Outer(BaseSettingsModel):
    inner: Inner = SettingsField(default_factory=Inner)
    items: list[Item] = SettingsField(default_factory=lambda: [Item(name="z")])
    optional: str | None = SettingsField(None)
    class_: Item = SettingsField(default_factory=Item, alias="class")


def get_schema(model: type[BaseSettingsModel]) -> dict[str, Any]:
    schema = copy.deepcopy(model.model_json_schema())
    populate_schema_defaults(schema, model)
    return schema


def test_nested_model_defaults() -> None:
    schema = get_schema(Outer)
    props = schema["properties"]
    assert props["inner"]["default"] == {"a": 3, "tags": ["x"], "global": 1}
    assert props["items"]["default"] == [{"name": "z"}]
    assert "default" not in props["optional"]
    assert props["class"]["default"] == {"name": "n"}

    definitions = schema["definitions"]
    assert definitions["Inner"]["properties"]["tags"]["default"] == ["x"]
    assert definitions["Item"]["properties"]["name"]["default"] == "n"


def test_cached_schema_is_not_modified() -> None:
    get_schema(Outer)
    assert "default" not in Outer.model_json_schema()["properties"]["inner"]


DICT_DEFAULTS = {"enabled": True}


class BadFactory(BaseSettingsModel):
    # released addons pass a dict instead of a callable
    plugins: dict = SettingsField(default_factory=DICT_DEFAULTS)  # type: ignore[arg-type]
    name: str = SettingsField("n")


def test_non_callable_default_factory_is_skipped() -> None:
    props = get_schema(BadFactory)["properties"]
    assert "default" not in props["plugins"]
    assert props["name"]["default"] == "n"


class Node(BaseSettingsModel):
    name: str = SettingsField("leaf")
    children: list["Node"] = SettingsField(default_factory=list)


class Tree(BaseSettingsModel):
    root: Node = SettingsField(default_factory=Node)


def test_self_referencing_model() -> None:
    schema = get_schema(Tree)
    assert schema["properties"]["root"]["default"] == {"name": "leaf", "children": []}
    assert schema["definitions"]["Node"]["properties"]["children"]["default"] == []

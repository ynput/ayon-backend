"""Plain graphql-core resolvers for fields resolved once per node.

Strawberry wraps every resolver. On every call it converts each declared
argument (a name conversion per argument, even when it is not given) and runs
its own resolver machinery. For a field resolved for every node of a large
connection, such as the attributes of thousands of tasks, that costs more than
the field itself: `attrib(names: [...])` took ~22 µs per node, `allAttrib`
(no arguments) ~8 µs, and the same logic as a plain function ~6 µs.

The fields stay declared with strawberry, so the schema, the arguments and the
descriptions don't change. After the schema is built, `install_plain_resolvers`
gives graphql-core a plain function for each registered field. graphql-core
calls it with the source object, `info` and the arguments under their GraphQL
names (camelCase), as given in the query or their defaults.

Only register fields without strawberry permissions or field extensions,
whose arguments are scalars or lists of scalars (no input types to convert).
"""

from collections.abc import Callable
from typing import Any

from graphql import GraphQLObjectType, GraphQLSchema

from ayon_server.logging import logger

PlainResolver = Callable[..., Any]

# (class, GraphQL field name) -> resolver
_resolvers: dict[tuple[type, str], PlainResolver] = {}

# strawberry links a GraphQL type to its definition under this key
# (GraphQLCoreConverter.DEFINITION_BACKREF)
_DEFINITION_KEY = "strawberry-definition"


def register_plain_resolver(cls: type, field_name: str, resolver: PlainResolver):
    """Resolve `field_name` of `cls` and its subclasses with `resolver`."""
    _resolvers[(cls, field_name)] = resolver


def _origin(graphql_type: GraphQLObjectType) -> type | None:
    definition = (graphql_type.extensions or {}).get(_DEFINITION_KEY)
    return getattr(definition, "origin", None)


def install_plain_resolvers(schema: GraphQLSchema) -> int:
    """Install the registered resolvers in a built schema.

    Returns the number of fields whose resolver was replaced.
    """
    count = 0
    for graphql_type in schema.type_map.values():
        if not isinstance(graphql_type, GraphQLObjectType):
            continue
        if (origin := _origin(graphql_type)) is None:
            continue
        for (cls, field_name), resolver in _resolvers.items():
            if not issubclass(origin, cls):
                continue
            if (field := graphql_type.fields.get(field_name)) is None:
                logger.warning(
                    f"Plain resolver for missing field {graphql_type.name}.{field_name}"
                )
                continue
            field.resolve = resolver
            count += 1
    return count

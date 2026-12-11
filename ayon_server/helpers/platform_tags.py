"""Platform tags of desktop installers and dependency packages.

Installers and dependency packages may exist in multiple variants per
platform: Linux distributions (rocky9, ubuntu22...) and CPU architectures
(x86_64, arm64). A variant is identified by a platform tag:

    {platform}[-{distro}][-{arch}]

e.g. `windows`, `windows-arm64`, `darwin-x86_64`, `linux-rocky9`,
`linux-rocky9-x86_64`. Plain platform names (`windows`, `linux`, `darwin`)
are valid tags as well and they are generic fallbacks for all variants
of the platform.

Bundles map platform tags to dependency packages. A client walks
its fallback chain (see `get_platform_tag_fallbacks`) and uses the first
tag which has a package assigned.
"""

import re
from typing import Annotated, NamedTuple

from pydantic import AfterValidator, StringConstraints

from ayon_server.types import PLATFORM_TAG_REGEX

PLATFORMS = ("windows", "linux", "darwin")
ARCHS = ("x86_64", "arm64")

# Values reported by `platform.machine()` on various systems
ARCH_ALIASES = {
    "amd64": "x86_64",
    "x64": "x86_64",
    "aarch64": "arm64",
}


class PlatformTagInfo(NamedTuple):
    platform: str
    distro: str | None = None
    arch: str | None = None


def normalize_distro(value: str | None) -> str | None:
    """Normalize Linux distribution name (e.g. `Rocky 9` -> `rocky9`).

    Only lowercase alphanumeric characters are kept.
    Returns None for empty values.
    """
    if value is None:
        return None
    return re.sub(r"[^a-z0-9]", "", str(value).lower()) or None


def normalize_arch(value: str | None) -> str | None:
    """Normalize CPU architecture name (e.g. `AMD64` -> `x86_64`).

    Unknown values are returned lowercased (and fail the validation
    of the `Arch` type).
    """
    if value is None:
        return None
    value = str(value).strip().lower()
    if not value:
        return None
    if value.startswith("armv8"):
        return "arm64"
    return ARCH_ALIASES.get(value, value)


def build_platform_tag(
    platform: str,
    distro: str | None = None,
    arch: str | None = None,
) -> str:
    """Build a platform tag. Distro is used only for linux."""
    parts = [platform]
    if distro and platform == "linux":
        parts.append(distro)
    if arch:
        parts.append(arch)
    return "-".join(parts)


def parse_platform_tag(tag: str) -> PlatformTagInfo:
    """Parse a platform tag to (platform, distro, arch).

    Raises ValueError if the tag is not valid.
    """
    if not isinstance(tag, str) or not re.match(PLATFORM_TAG_REGEX, tag):
        raise ValueError(f"Invalid platform tag '{tag}'")

    platform, *rest = tag.split("-")
    arch: str | None = None
    if rest and rest[-1] in ARCHS:
        arch = rest.pop()

    distro = rest[0] if rest else None
    if distro is not None:
        if distro in ARCHS:
            raise ValueError(
                f"Invalid platform tag '{tag}': '{distro}' is not a distribution"
            )
        if platform != "linux":
            raise ValueError(
                f"Invalid platform tag '{tag}': distribution is allowed only for linux"
            )
    return PlatformTagInfo(platform, distro, arch)


def validate_platform_tag(tag: str) -> str:
    """Validate a platform tag. Raises ValueError if it is not valid."""
    parse_platform_tag(tag)
    return tag


def get_platform_tag_fallbacks(
    platform: str,
    distro: str | None = None,
    arch: str | None = None,
) -> list[str]:
    """Return tags a client looks up, the most specific first."""
    if platform != "linux":
        distro = None
    candidates = []
    if distro and arch:
        candidates.append(build_platform_tag(platform, distro, arch))
    if distro:
        candidates.append(build_platform_tag(platform, distro))
    if arch:
        candidates.append(build_platform_tag(platform, arch=arch))
    candidates.append(platform)
    return list(dict.fromkeys(candidates))


def is_compatible_with_platform_tag(
    tag: str,
    platform: str,
    distro: str | None = None,
    arch: str | None = None,
) -> bool:
    """Check whether a package (or an installer) may be used for a tag.

    The platform must be the same. Distro and arch must not conflict:
    they must be the same, or not specified by either the tag (the tag is
    a fallback for all variants) or the package (a generic package).
    """
    try:
        info = parse_platform_tag(tag)
    except ValueError:
        return False
    if info.platform != platform:
        return False
    if platform != "linux":
        distro = None
    if info.distro and distro and info.distro != distro:
        return False
    if info.arch and arch and info.arch != arch:
        return False
    return True


PlatformTag = Annotated[
    str,
    StringConstraints(pattern=PLATFORM_TAG_REGEX),
    AfterValidator(validate_platform_tag),
]

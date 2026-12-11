from typing import Annotated, Any, Literal, Self

from pydantic import AliasChoices, field_validator, model_validator
from pydantic import Field as PydanticField

from ayon_server.helpers.platform_tags import (
    ARCHS,
    build_platform_tag,
    normalize_arch,
    normalize_distro,
)
from ayon_server.types import Arch, Field, OPModel, Platform

# For type=server, we do not use absolute url, because base server url can
# be different for different users. Instead, we provide just the information
# the source is availabe and the client can construct the url from the
# filename attribute of BasePackageModel
# e.g. http://server/api/desktop/{installers|dependency_packages}/{filename}
# type = url is deprecated!


class SourceModel(OPModel):
    type: Annotated[
        Literal["server", "http"],
        Field(
            title="Source type",
            description="If set to server, the file is stored on the server. "
            "If set to http, the file is downloaded from the specified URL.",
            example="http",
        ),
    ]
    url: Annotated[
        str | None,
        Field(
            title="Download URL",
            description="URL to download the file from. Only used if type is http",
            example="https://example.com/file.zip",
        ),
    ] = None

    @field_validator("type", mode="before")
    @classmethod
    def validate_type(cls, value: Any):
        # if type is "url", change it to "http" (legacy)
        if value == "url":
            return "http"
        return value


SOURCES_META = Field(
    default_factory=list,
    title="Sources",
    description="List of sources to download the file from. "
    "Server source is added automatically by the server if the file is uploaded.",
)


class BasePackageModel(OPModel):
    filename: Annotated[
        str,
        Field(
            title="Filename",
            regex=r"^[\w\-+._]+$",
            description="Name of the package file",
            example="ayon_installer_1.2.3_windows.exe",
        ),
    ]
    platform: Platform
    size: int | None = None
    checksum: str | None = None
    checksum_algorithm: Literal["md5", "sha1", "sha256"] | None = None
    sources: list[SourceModel] = SOURCES_META
    python_version: Annotated[
        str | None,
        Field(
            title="Python version",
            description="Used Python version",
            example="3.11",
        ),
    ] = None
    distro: Annotated[
        str | None,
        Field(
            title="Linux distribution",
            description=(
                "Linux distribution the package is built for "
                "({distro id}{major version}). Used only for linux."
            ),
            example="rocky9",
        ),
        # distroShort (distro_short) was used by server 1.15.10
        PydanticField(
            validation_alias=AliasChoices("distro", "distroShort", "distro_short")
        ),
    ] = None
    arch: Annotated[
        Arch | None,
        Field(
            title="CPU architecture",
            description="CPU architecture the package is built for",
            example="x86_64",
        ),
    ] = None
    # A regular field (not computed_field) to be included in the API schema,
    # which is generated from the validation models
    platform_tag: Annotated[
        str,
        Field(
            title="Platform tag",
            description=(
                "{platform}[-{distro}][-{arch}]. "
                "Read-only, computed by the server (ignored on input)"
            ),
            example="linux-rocky9-x86_64",
        ),
    ] = ""

    @field_validator("distro", mode="before")
    @classmethod
    def validate_distro(cls, value: Any) -> str | None:
        distro = normalize_distro(value)
        if distro in ARCHS:
            raise ValueError(f"'{distro}' is not a valid distribution name")
        return distro

    @field_validator("arch", mode="before")
    @classmethod
    def validate_arch(cls, value: Any) -> str | None:
        return normalize_arch(value)

    @model_validator(mode="after")
    def validate_platform_tag(self) -> Self:
        if self.platform != "linux":
            self.distro = None
        self.platform_tag = build_platform_tag(self.platform, self.distro, self.arch)
        return self

    def manifest_json(self) -> str:
        """Serialize the manifest to be stored on the disk."""
        return self.model_dump_json(exclude_none=True, exclude={"platform_tag"})


class SourcesPatchModel(OPModel):
    sources: list[SourceModel] = SOURCES_META


class DependencyPackageManifest(BasePackageModel):
    installer_version: Annotated[
        str,
        Field(
            title="Installer version",
            description="Version of the Ayon installer this package is created with",
            example="1.2.3",
        ),
    ]
    source_addons: Annotated[
        dict[str, str | None],
        Field(
            default_factory=dict,
            title="Source addons",
            description="mapping of addon_name:version used to create the package",
            example={"ftrack": "1.2.3", "maya": "2.4"},
        ),
    ]
    python_modules: Annotated[
        dict[str, str | dict[str, str]],
        Field(
            default_factory=dict,
            title="Python modules",
            description="mapping of module_name:version used to create the package",
            example={"requests": "2.25.1", "pydantic": "1.8.2"},
        ),
    ]


class InstallerManifest(BasePackageModel):
    version: Annotated[
        str,
        Field(
            title="Version",
            description="Version of the installer",
            example="1.2.3",
        ),
    ]
    python_modules: Annotated[
        dict[str, str | dict[str, str]],
        Field(
            default_factory=dict,
            title="Python modules",
            description="mapping of module name:version used to create the installer",
            example={"requests": "2.25.1", "pydantic": "1.8.2"},
        ),
    ]
    runtime_python_modules: Annotated[
        dict[str, str],
        Field(
            default_factory=dict,
            title="Runtime Python modules",
            description="mapping of module_name:version used to run the installer",
            example={"requests": "2.25.1", "pydantic": "1.8.2"},
        ),
    ]

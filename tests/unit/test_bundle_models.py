"""Bundle models.

The `data` column of the bundles table is validated by `BundleDataModel`,
`BundleModel` is its flat REST representation (data + row columns)
and `BundlePatchModel` is used to update a bundle.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError

from api.bundles import check_bundle as check_bundle_module
from api.bundles.models import (
    AddonDevelopmentItem,
    BundleDataModel,
    BundleModel,
    BundlePatchModel,
    DependencyPackagesModel,
)
from api.desktop import installers as desktop_installers
from ayon_server.bundles import project_bundles
from ayon_server.entities import ProjectEntity
from ayon_server.helpers.platform_tags import (
    PlatformTagInfo,
    build_platform_tag,
    get_platform_tag_fallbacks,
    is_compatible_with_platform_tag,
    parse_platform_tag,
)
from ayon_server.installer.common import get_dependency_package_options
from ayon_server.installer.models import (
    BasePackageModel,
    DependencyPackageManifest,
    InstallerManifest,
)
from ayon_server.lib.postgres import Postgres
from ayon_server.lib.redis import Redis

DATA_FIELDS = {
    "description",
    "is_project",
    "addons",
    "installer_version",
    "dependency_packages",
    "addon_development",
}

#
# DependencyPackagesModel
#


class TestDependencyPackages:
    def test_default(self):
        assert DependencyPackagesModel().root == {}

    def test_platforms(self):
        packages = DependencyPackagesModel({"windows": "win.zip", "linux": None})
        assert packages.root == {"windows": "win.zip", "linux": None}
        assert packages.model_dump() == {"windows": "win.zip", "linux": None}

    def test_unknown_platform(self):
        with pytest.raises(ValidationError):
            DependencyPackagesModel.model_validate({"amiga": "amiga.zip"})

    def test_field_accepts_dict(self):
        data = BundleDataModel(dependency_packages={"darwin": "mac.zip"})
        assert isinstance(data.dependency_packages, DependencyPackagesModel)
        assert data.model_dump()["dependency_packages"] == {"darwin": "mac.zip"}


#
# BundleDataModel
#


class TestBundleData:
    def test_empty_stored_data(self):
        data = BundleDataModel.model_validate({})
        assert data.description is None
        assert data.is_project is False
        assert data.addons == {}
        assert data.installer_version is None
        assert data.dependency_packages.root == {}
        assert data.addon_development == {}

    def test_legacy_stored_data(self):
        """Data stored before the model existed (snake_case keys)."""
        data = BundleDataModel.model_validate(
            {
                "addons": {"core": "1.0.0", "ftrack": None},
                "installer_version": "1.2.3",
                "dependency_packages": {"windows": "win.zip"},
                "is_project": True,
                "addon_development": {"core": {"enabled": True, "path": "/dev"}},
            }
        )
        assert data.addons == {"core": "1.0.0", "ftrack": None}
        assert data.installer_version == "1.2.3"
        assert data.dependency_packages.root == {"windows": "win.zip"}
        assert data.is_project is True
        assert data.addon_development == {
            "core": AddonDevelopmentItem(enabled=True, path="/dev")
        }

    def test_camel_case_input(self):
        data = BundleDataModel.model_validate(
            {"installerVersion": "1.2.3", "dependencyPackages": {"linux": "l.zip"}}
        )
        assert data.installer_version == "1.2.3"
        assert data.dependency_packages.root == {"linux": "l.zip"}

    def test_unknown_fields_are_dropped(self):
        data = BundleDataModel.model_validate({"addons": {}, "unknown": 1})
        assert "unknown" not in data.model_dump()

    def test_addon_versions(self):
        data = BundleDataModel(
            addons={
                "a": "None",
                "b": "__inherit__",
                "c": "__disable__",
                "d": "1.0.0",
                "e": None,
            }
        )
        assert data.addons == {
            "a": None,
            "b": "__inherit__",
            "c": "__disable__",
            "d": "1.0.0",
            "e": None,
        }

    def test_invalid_addon_version_is_kept(self):
        # Stored data must stay loadable: only a warning is logged
        data = BundleDataModel(addons={"core": "not-a-version"})
        assert data.addons == {"core": "not-a-version"}

    def test_dump_is_storable(self):
        dump = BundleDataModel(
            addons={"core": "1.0.0"},
            dependency_packages={"windows": "win.zip"},
            addon_development={"core": {"path": "/dev"}},
        ).model_dump(by_alias=False)
        assert set(dump) == DATA_FIELDS
        assert dump["dependency_packages"] == {"windows": "win.zip"}
        assert dump["addon_development"] == {"core": {"enabled": True, "path": "/dev"}}
        assert BundleDataModel.model_validate(dump).model_dump() == dump


#
# BundleModel
#


def bundle(**kwargs: Any) -> BundleModel:
    return BundleModel(name="test_bundle", **kwargs)


class TestBundle:
    def test_defaults(self):
        b = bundle()
        assert isinstance(b.created_at, datetime)
        assert isinstance(b.updated_at, datetime)
        assert b.description is None
        assert b.is_project is False
        assert not (b.is_production or b.is_staging or b.is_archived or b.is_dev)

    def test_invalid_name(self):
        with pytest.raises(ValidationError):
            BundleModel(name="invalid name!")

    def test_rest_dump(self):
        dump = bundle(
            description="Hello",
            dependency_packages={"linux": "l.zip"},
        ).model_dump(by_alias=True)
        assert dump["description"] == "Hello"
        assert dump["dependencyPackages"] == {"linux": "l.zip"}
        assert "updatedAt" in dump
        assert "createdAt" in dump
        assert "isProject" in dump

    def test_to_data(self):
        b = bundle(
            description="Hello",
            addons={"core": "1.0.0"},
            installer_version="1.2.3",
            dependency_packages={"windows": "win.zip"},
            addon_development={"core": {"path": "/dev"}},
            is_project=True,
            is_production=True,
            active_user="admin",
        )
        data = b.to_data()
        assert type(data) is BundleDataModel
        assert data.model_dump(by_alias=False) == {
            "description": "Hello",
            "is_project": True,
            "addons": {"core": "1.0.0"},
            "installer_version": "1.2.3",
            "dependency_packages": {"windows": "win.zip"},
            "addon_development": {"core": {"enabled": True, "path": "/dev"}},
        }

    def test_to_data_overrides_stored_data(self):
        stored = BundleDataModel(
            description="Old",
            addons={"core": "1.0.0"},
            installer_version="1.0.0",
        )
        data = bundle(addons={"core": "2.0.0"}, installer_version=None).to_data(stored)
        assert data.addons == {"core": "2.0.0"}
        assert data.installer_version is None
        assert data.description is None

    def test_from_stored_data(self):
        """Construct the bundle the same way bundle_actions does."""
        stored = BundleDataModel.model_validate(
            {
                "addons": {"core": "1.0.0"},
                "description": "Hello",
                "dependency_packages": {"linux": "l.zip"},
            }
        )
        b = BundleModel(
            **stored.model_dump(include=set(BundleDataModel.model_fields)),
            name="test_bundle",
        )
        assert b.addons == {"core": "1.0.0"}
        assert b.description == "Hello"
        assert b.dependency_packages.root == {"linux": "l.zip"}
        assert b.to_data() == stored


#
# BundlePatchModel
#


class TestBundlePatch:
    def test_empty(self):
        patch = BundlePatchModel()
        assert patch.get_changed_fields() == []
        assert patch.get_changes_description("b") == "Bundle 'b' has been updated."

    def test_description(self):
        patch = BundlePatchModel(description="Hello")
        assert patch.get_changed_fields() == ["description"]
        assert patch.get_changes_description("b") == (
            "Bundle 'b' has been updated with a new description."
        )

    def test_clear_description(self):
        """Explicit null clears the description, so it is a change."""
        patch = BundlePatchModel.model_validate({"description": None})
        assert "description" in patch.model_fields_set
        assert patch.get_changed_fields() == ["description"]
        assert "description" in patch.get_changes_description("b")

    def test_dependency_packages(self):
        patch = BundlePatchModel.model_validate(
            {"dependencyPackages": {"windows": "win.zip"}}
        )
        assert patch.dependency_packages is not None
        assert patch.dependency_packages.root == {"windows": "win.zip"}
        assert patch.get_changed_fields() == ["dependencyPackages"]

    def test_invalid_dependency_packages(self):
        with pytest.raises(ValidationError):
            BundlePatchModel.model_validate({"dependencyPackages": {"amiga": "a"}})

    def test_invalid_addon_version(self):
        with pytest.raises(ValidationError):
            BundlePatchModel(addons={"core": "not-a-version"})

    def test_changes_description(self):
        patch = BundlePatchModel(is_staging=True, description="Hello")
        assert patch.get_changes_description("b") == (
            "Bundle 'b' has been set as staging, and updated with a new description."
        )


#
# Project bundles
#


class FakeProject:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def save(self) -> None:
        pass


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Record queries of project_bundles instead of running them."""
    calls: dict[str, list[Any]] = {"execute": []}

    async def execute(query: str, *args: Any) -> None:
        calls["execute"].append((query, args))

    async def noop(*args: Any, **kwargs: Any) -> None:
        pass

    @asynccontextmanager
    async def transaction(*args: Any, **kwargs: Any):
        yield

    async def load(*args: Any, **kwargs: Any) -> FakeProject:
        return FakeProject()

    monkeypatch.setattr(Postgres, "execute", execute)
    monkeypatch.setattr(Postgres, "transaction", transaction)
    monkeypatch.setattr(Postgres, "set_project_schema", noop)
    monkeypatch.setattr(ProjectEntity, "load", load)
    monkeypatch.setattr(Redis, "delete_ns", noop)
    return calls


def set_fetchrow(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None):
    async def fetchrow(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
        return row

    monkeypatch.setattr(Postgres, "fetchrow", fetchrow)


class TestProjectBundles:
    def test_freeze_does_not_overwrite_description(self, db):
        asyncio.run(
            project_bundles.freeze_project_bundle(
                "test_project",
                addons={},
                installer_version="1.2.3",
                dependency_packages={"windows": "win.zip"},
            )
        )
        [(query, (name, data))] = db["execute"]
        assert "bundles.data || EXCLUDED.data" in query
        assert "updated_at = NOW()" in query
        assert name == project_bundles.get_project_bundle_name(
            "test_project", "production"
        )
        # Unset fields (description, addon_development) are kept in the db
        assert data == {
            "addons": {},
            "installer_version": "1.2.3",
            "dependency_packages": {"windows": "win.zip"},
            "is_project": True,
        }

    @pytest.mark.parametrize(
        "row, expected",
        [
            (None, {}),
            ({"data": {}}, {}),
            (
                {"data": {"addons": {"core": "1.0.0", "x": None}}},
                {"core": "1.0.0", "x": None},
            ),
        ],
    )
    def test_studio_bundle_addons(self, monkeypatch, row, expected):
        set_fetchrow(monkeypatch, row)
        result = asyncio.run(project_bundles.get_studio_bundle_addons("production"))
        assert result == expected

    def test_project_bundle_addons(self, monkeypatch):
        set_fetchrow(monkeypatch, {"data": {"addons": {"core": "1.0.0"}}})
        result = asyncio.run(
            project_bundles.get_project_bundle_addons("test_project", "production")
        )
        assert result == {"core": "1.0.0"}


#
# Platform tags (installer / dependency package variants)
#


class TestPlatformTags:
    @pytest.mark.parametrize(
        "tag, expected",
        [
            ("windows", ("windows", None, None)),
            ("windows-x86_64", ("windows", None, "x86_64")),
            ("windows-arm64", ("windows", None, "arm64")),
            ("darwin-arm64", ("darwin", None, "arm64")),
            ("linux", ("linux", None, None)),
            ("linux-rocky9", ("linux", "rocky9", None)),
            ("linux-x86_64", ("linux", None, "x86_64")),
            ("linux-rocky9-x86_64", ("linux", "rocky9", "x86_64")),
            ("linux-ubuntu22-arm64", ("linux", "ubuntu22", "arm64")),
        ],
    )
    def test_parse(self, tag, expected):
        assert parse_platform_tag(tag) == PlatformTagInfo(*expected)
        assert build_platform_tag(*expected) == tag

    @pytest.mark.parametrize(
        "tag",
        [
            "",
            "amiga",
            "Windows",
            "linux-",
            "linux-Rocky9",
            "linux-rocky_9",
            "linux-rocky9-x86_64-extra",
            "linux-arm64-x86_64",  # distro must not be an arch name
            "windows-rocky9",  # distro only for linux
            "darwin-rocky9-arm64",
            "linux-rocky9-amd64",
        ],
    )
    def test_invalid(self, tag):
        with pytest.raises(ValueError):
            parse_platform_tag(tag)
        with pytest.raises(ValidationError):
            DependencyPackagesModel.model_validate({tag: "package.zip"})

    def test_build_drops_non_linux_distro(self):
        assert build_platform_tag("darwin", "rocky9", "arm64") == "darwin-arm64"

    @pytest.mark.parametrize(
        "identity, expected",
        [
            (
                ("linux", "rocky9", "x86_64"),
                ["linux-rocky9-x86_64", "linux-rocky9", "linux-x86_64", "linux"],
            ),
            (("linux", "rocky9", None), ["linux-rocky9", "linux"]),
            (("linux", None, "arm64"), ["linux-arm64", "linux"]),
            (("linux", None, None), ["linux"]),
            (("darwin", None, "arm64"), ["darwin-arm64", "darwin"]),
            (("windows", "rocky9", "x86_64"), ["windows-x86_64", "windows"]),
        ],
    )
    def test_fallbacks(self, identity, expected):
        assert get_platform_tag_fallbacks(*identity) == expected

    @pytest.mark.parametrize(
        "tag, package, expected",
        [
            ("linux", ("linux", None, None), True),
            # plain platform is a fallback for all variants
            ("linux", ("linux", "rocky9", "x86_64"), True),
            ("windows", ("windows", None, "arm64"), True),
            ("linux-rocky9-x86_64", ("linux", "rocky9", "x86_64"), True),
            # generic packages
            ("linux-rocky9-x86_64", ("linux", None, None), True),
            ("linux-rocky9-x86_64", ("linux", "rocky9", None), True),
            ("linux-rocky9", ("linux", "rocky9", "arm64"), True),
            # conflicts
            ("linux-rocky9-x86_64", ("linux", "ubuntu22", "x86_64"), False),
            ("linux-rocky9-x86_64", ("linux", "rocky9", "arm64"), False),
            ("darwin-arm64", ("darwin", None, "x86_64"), False),
            ("darwin-arm64", ("windows", None, "arm64"), False),
            ("linux", ("windows", None, None), False),
            ("invalid", ("linux", None, None), False),
        ],
    )
    def test_compatibility(self, tag, package, expected):
        assert is_compatible_with_platform_tag(tag, *package) is expected

    def test_dependency_packages_tag_keys(self):
        value = {
            "windows": "win.zip",
            "windows-arm64": "win_arm.zip",
            "linux-rocky9-x86_64": "rocky.zip",
            "darwin-x86_64": None,
        }
        packages = DependencyPackagesModel.model_validate(value)
        assert packages.root == value
        data = BundleDataModel(dependency_packages=value)
        assert data.model_dump()["dependency_packages"] == value
        patch = BundlePatchModel.model_validate({"dependencyPackages": value})
        assert patch.dependency_packages is not None
        assert patch.dependency_packages.root == value


#
# Installer and dependency package manifests
#


def installer(**kwargs: Any) -> InstallerManifest:
    data = {"filename": "installer.sh", "platform": "linux", "version": "1.0.0"}
    data.update(kwargs)
    return InstallerManifest.model_validate(data)


class TestPackageManifests:
    def test_legacy_manifest(self):
        manifest = installer(platform="windows")
        assert manifest.distro_short is None
        assert manifest.arch is None
        assert manifest.platform_tag == "windows"

    @pytest.mark.parametrize("key", ["distroShort", "distro_short"])
    def test_distro_short(self, key):
        manifest = installer(**{key: "rocky9"})
        assert manifest.distro_short == "rocky9"
        dump = manifest.model_dump(by_alias=True, exclude_none=True)
        assert dump["distroShort"] == "rocky9"

    def test_distro_normalization(self):
        assert installer(distro_short="Rocky 9.4").distro_short == "rocky94"
        assert installer(distro_short="Ubuntu-22").distro_short == "ubuntu22"
        assert installer(distro_short="").distro_short is None
        with pytest.raises(ValidationError):
            installer(distro_short="arm64")

    def test_non_linux_distro_is_dropped(self):
        manifest = installer(platform="darwin", distro_short="rocky9", arch="arm64")
        assert manifest.distro_short is None
        assert manifest.platform_tag == "darwin-arm64"

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("x86_64", "x86_64"),
            ("AMD64", "x86_64"),
            ("x64", "x86_64"),
            ("arm64", "arm64"),
            ("aarch64", "arm64"),
            ("armv8l", "arm64"),
            (None, None),
        ],
    )
    def test_arch(self, value, expected):
        assert installer(arch=value).arch == expected

    def test_invalid_arch(self):
        with pytest.raises(ValidationError):
            installer(arch="riscv64")

    def test_platform_tag(self):
        manifest = installer(
            distro_short="rocky9", arch="x86_64", platformTag="ignored"
        )
        assert manifest.platform_tag == "linux-rocky9-x86_64"
        dump = manifest.model_dump(by_alias=True, exclude_none=True)
        assert dump["platformTag"] == "linux-rocky9-x86_64"

    def test_stored_manifest(self):
        manifest = installer(distro_short="rocky9", arch="arm64", python_version="3.11")
        stored = json.loads(manifest.manifest_json())
        assert "platform_tag" not in stored
        assert stored["distro_short"] == "rocky9"
        assert stored["arch"] == "arm64"
        assert stored["python_version"] == "3.11"
        assert InstallerManifest.model_validate(stored) == manifest

    def test_stored_dependency_package(self):
        """Manifest stored by server 1.15.10 (with distro_short)."""
        manifest = DependencyPackageManifest.model_validate(
            {
                "filename": "pkg.zip",
                "platform": "linux",
                "installer_version": "1.0.0",
                "distro_short": "rocky9",
            }
        )
        assert manifest.platform_tag == "linux-rocky9"


def package(
    filename: str,
    platform: str,
    distro_short: str | None = None,
    arch: str | None = None,
) -> BasePackageModel:
    return BasePackageModel.model_validate(
        {
            "filename": filename,
            "platform": platform,
            "distro_short": distro_short,
            "arch": arch,
        }
    )


class TestDependencyPackageOptions:
    def test_options(self):
        options = get_dependency_package_options(
            [
                package("win.zip", "windows"),
                package("win_arm.zip", "windows", arch="arm64"),
                package("rocky.zip", "linux", "rocky9", "x86_64"),
                package("ubuntu.zip", "linux", "ubuntu22", "x86_64"),
                package("linux.zip", "linux"),
            ]
        )
        assert options == {
            "windows": ["win_arm.zip", "win.zip"],
            "linux": ["ubuntu.zip", "rocky.zip", "linux.zip"],
            "darwin": [],
            "linux-rocky9-x86_64": ["rocky.zip", "linux.zip"],
            "linux-ubuntu22-x86_64": ["ubuntu.zip", "linux.zip"],
            "windows-arm64": ["win_arm.zip", "win.zip"],
        }


#
# Installer listing and bundle check
#


def mock_installers(
    monkeypatch: pytest.MonkeyPatch, manifests: list[InstallerManifest]
) -> None:
    by_name = {
        m.filename: desktop_installers.Installer.model_validate(m.model_dump())
        for m in manifests
    }

    def iter_names(directory: str):
        yield from by_name

    monkeypatch.setattr(desktop_installers, "iter_names", iter_names)
    monkeypatch.setattr(desktop_installers, "get_manifest", by_name.__getitem__)


INSTALLERS = [
    installer(filename="arm.sh", platform="darwin", arch="arm64"),
    installer(filename="intel.sh", platform="darwin", arch="x86_64"),
    installer(filename="rocky_arm.sh", distro_short="rocky9", arch="arm64"),
    installer(filename="rocky.sh", distro_short="rocky9", arch="x86_64"),
    installer(filename="generic_x86.sh", arch="x86_64"),
    installer(filename="generic.sh"),
    installer(filename="old.sh", version="0.9.0"),
]


class TestInstallerList:
    def filenames(self, monkeypatch, **kwargs: Any) -> list[str]:
        mock_installers(monkeypatch, INSTALLERS)
        result = asyncio.run(desktop_installers.get_installers(**kwargs))
        return [i.filename for i in result.installers]

    def test_ordering(self, monkeypatch):
        """Old launchers use the first match of version and platform."""
        assert self.filenames(monkeypatch, version="1.0.0", platform="darwin") == [
            "intel.sh",
            "arm.sh",
        ]
        assert self.filenames(monkeypatch, version="1.0.0", platform="linux") == [
            "generic.sh",
            "generic_x86.sh",
            "rocky.sh",
            "rocky_arm.sh",
        ]

    def test_filters(self, monkeypatch):
        assert self.filenames(
            monkeypatch, version="1.0.0", platform="linux", arch="arm64"
        ) == ["generic.sh", "rocky_arm.sh"]
        assert self.filenames(
            monkeypatch,
            version="1.0.0",
            platform="linux",
            arch="x86_64",
            distro_short="Rocky 9",
        ) == ["generic.sh", "generic_x86.sh", "rocky.sh"]
        assert self.filenames(
            monkeypatch, version="1.0.0", platform="linux", distro_short="ubuntu22"
        ) == ["generic.sh", "generic_x86.sh"]


class TestCheckBundlePythonVersions:
    def check(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tag: str,
        package: DependencyPackageManifest,
        installers: list[InstallerManifest],
        installer_version: str | None = "1.0.0",
    ) -> list[str]:
        async def get_manifest(filename: str) -> DependencyPackageManifest:
            return package

        mock_installers(monkeypatch, installers)
        monkeypatch.setattr(check_bundle_module, "get_manifest", get_manifest)
        issues = asyncio.run(
            check_bundle_module._validate_python_package_compatibility(
                bundle(installer_version=installer_version), tag, package.filename
            )
        )
        return [f"{i.severity}: {i.message}" for i in issues]

    def package(self, **kwargs: Any) -> DependencyPackageManifest:
        data = {
            "filename": "pkg.zip",
            "platform": "linux",
            "installer_version": "1.0.0",
            "python_version": "3.11.9",
        }
        data.update(kwargs)
        return DependencyPackageManifest.model_validate(data)

    def test_multiple_installers(self, monkeypatch):
        installers = [
            installer(
                filename="rocky.sh", distro_short="rocky9", python_version="3.11.5"
            ),
            installer(
                filename="ubuntu.sh", distro_short="ubuntu22", python_version="3.9"
            ),
        ]
        package = self.package()
        assert self.check(monkeypatch, "linux-rocky9", package, installers) == []
        # plain platform is used by all distros
        issues = self.check(monkeypatch, "linux", package, installers)
        assert len(issues) == 1
        assert "ubuntu.sh" in issues[0]

    def test_generic_installer(self, monkeypatch):
        installers = [installer(filename="any.sh", python_version="3.11")]
        package = self.package(distro_short="rocky9", arch="x86_64")
        assert self.check(monkeypatch, "linux-rocky9-x86_64", package, installers) == []

    def test_no_matching_installer(self, monkeypatch):
        installers = [installer(filename="arm.sh", arch="arm64", python_version="3.11")]
        issues = self.check(monkeypatch, "linux-x86_64", self.package(), installers)
        assert len(issues) == 1
        assert issues[0].startswith("error: No installer 1.0.0")

    def test_incompatible_package(self, monkeypatch):
        package = self.package(arch="arm64")
        issues = self.check(monkeypatch, "linux-x86_64", package, [])
        assert len(issues) == 1
        assert "built for 'linux-arm64'" in issues[0]

    def test_no_installer_version(self, monkeypatch):
        issues = self.check(
            monkeypatch, "linux", self.package(), [], installer_version=None
        )
        assert len(issues) == 1
        assert issues[0].startswith("error:")

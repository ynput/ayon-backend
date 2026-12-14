import re
from typing import TYPE_CHECKING, Literal, cast

import semver

from api.desktop.deps import get_manifest
from api.desktop.installers import get_installers
from ayon_server.addons.library import AddonLibrary
from ayon_server.exceptions import NotFoundException
from ayon_server.helpers.platform_tags import (
    is_compatible_with_platform_tag,
    parse_platform_tag,
)
from ayon_server.types import Field, OPModel, Platform
from ayon_server.version import __version__ as ayon_version

from .models import BundleModel

if TYPE_CHECKING:
    pass


# Project bundle placeholders are not real addon versions
PLACEHOLDER_VERSIONS = ("__inherit__", "__disable__")


def is_compatible(version: str, requirements: str) -> bool:
    parsed_version = semver.Version.parse(version)
    conditions = requirements.split(",")
    for condition in conditions:
        condition = condition.strip()
        if not parsed_version.match(condition):
            return False
    return True


def _python_minor(version: str) -> tuple[int, int] | None:
    """Return (major, minor) of a Python version string, None if unparseable."""
    if m := re.match(r"\s*(\d+)\.(\d+)", version):
        return int(m.group(1)), int(m.group(2))
    return None


class BundleIssueModel(OPModel):
    severity: Literal["error", "warning"] = Field(..., example="error")
    addon: str | None = Field(None, example="ftrack")
    message: str = Field(..., example="FTrack addon requires Core >= 1.0.0")
    required_addon: str | None = Field(None, example="core")


class CheckBundleResponseModel(OPModel):
    success: bool = False
    issues: list[BundleIssueModel] = Field(default_factory=list)

    def message(self):
        if self.success:
            return "Bundle is valid"
        for issue in self.issues:
            if issue.severity == "error":
                prefix = f"{issue.addon}: " if issue.addon else ""
                msg = f"{prefix}{issue.message}"
        return f"Failed to validate bundle: {msg}"


async def get_active_services() -> list[dict[str, str]]:
    # TODO
    return []


async def check_bundle(
    bundle: BundleModel,
) -> CheckBundleResponseModel:
    issues: list[BundleIssueModel] = []

    if bundle.addons is None:
        return CheckBundleResponseModel(success=True)

    addon_types: set[str] = set()

    for addon_name, addon_version in bundle.addons.items():
        if addon_version is None or addon_version in PLACEHOLDER_VERSIONS:
            continue
        try:
            addon = AddonLibrary.addon(addon_name, addon_version)
        except NotFoundException:
            issues.append(
                BundleIssueModel(
                    severity="error",
                    addon=addon_name,
                    message=f"{addon_name} {addon_version} is not active",
                    required_addon=addon_name,
                )
            )
            continue

        addon_types.add(addon.addon_type)

        if addon.compatibility is None:
            # No compatibility information available,
            # we assume it's compatible with everything.
            continue

        compat = addon.compatibility

        if compat.server_version is not None:
            # Check if the server version is compatible
            if not is_compatible(ayon_version, compat.server_version):
                msg = f"Ayon server {addon.compatibility.server_version} is required"
                issues.append(
                    BundleIssueModel(
                        severity="error",
                        addon=addon_name,
                        message=msg,
                        required_addon=None,
                    )
                )

        if compat.launcher_version is not None:
            # Check if the launcher version is compatible
            if bundle.installer_version is None:
                issues.append(
                    BundleIssueModel(
                        severity="error",
                        addon=addon_name,
                        message="Launcher is required",
                        required_addon=None,
                    )
                )
                continue

            if not is_compatible(bundle.installer_version, compat.launcher_version):
                msg = f"Launcher {compat.launcher_version} is required"
                issues.append(
                    BundleIssueModel(
                        severity="error",
                        addon=addon_name,
                        message=msg,
                        required_addon=None,
                    )
                )

        # Check for required addons.
        # If the required addon is not present, it's an error.
        # If it is present, it must match soft_required.
        # If it doesn't match compatibility, it's an warning
        # If the requirement is set to None, it must not be present.

        for r_name, r_version in (compat.required_addons or {}).items():
            b_version = bundle.addons.get(r_name)
            if b_version == "__disable__":
                b_version = None
            elif b_version == "__inherit__":
                # Actual version comes from the base bundle, we cannot check it here
                continue

            if b_version is None:
                if r_version is not None:
                    issues.append(
                        BundleIssueModel(
                            severity="error",
                            addon=addon_name,
                            message=f"{r_name} is required",
                            required_addon=r_name,
                        )
                    )
                else:
                    continue

            elif r_version is None:
                issues.append(
                    BundleIssueModel(
                        severity="error",
                        addon=addon_name,
                        message=f"{r_name} must not be used",
                        required_addon=r_name,
                    )
                )

            elif not is_compatible(b_version, r_version):
                msg = f"{r_name} {r_version} is required"
                issues.append(
                    BundleIssueModel(
                        severity="error",
                        addon=addon_name,
                        message=msg,
                        required_addon=r_name,
                    )
                )

        # Check for soft required addons.

        for r_name, r_version in (compat.soft_required_addons or {}).items():
            b_version = bundle.addons.get(r_name)
            if b_version in (None, *PLACEHOLDER_VERSIONS) or r_version is None:
                # compatible addon is not required
                continue
            if not is_compatible(b_version, r_version):
                msg = f"{r_name} {r_version} is required"
                issues.append(
                    BundleIssueModel(
                        severity="error",
                        addon=addon_name,
                        message=msg,
                        required_addon=r_name,
                    )
                )

        # Check for soft compatibility. If the required addon is not present,
        # it's not an error. If it is present, it should be compatible,
        # but it's not a hard requirement. We just warn the user.

        for r_name, r_version in (compat.compatible_addons or {}).items():
            b_version = bundle.addons.get(r_name)
            if b_version in (None, *PLACEHOLDER_VERSIONS) or r_version is None:
                # compatible addon is not required
                continue

            if not is_compatible(b_version, r_version):
                msg = f"only compatible with {r_name} {r_version}"
                issues.append(
                    BundleIssueModel(
                        severity="warning",
                        addon=addon_name,
                        message=msg,
                        required_addon=r_name,
                    )
                )

    # Check for Python version installer compatibility with dependency packs
    # We don't need dependency packages for server-only bundles
    if "pipeline" in addon_types:
        if not bundle.dependency_packages.root:
            issues.append(
                BundleIssueModel(
                    severity="warning",
                    addon=None,
                    message=(f"Bundle {bundle.name} doesn't have dependency packages."),
                    required_addon=None,
                )
            )
        else:
            # check pythons in all packages
            for platform_tag, filename in bundle.dependency_packages.root.items():
                if not filename:
                    continue

                issues.extend(
                    await _validate_python_package_compatibility(
                        bundle, platform_tag, filename
                    )
                )

    has_errors = any(issue.severity == "error" for issue in issues)
    return CheckBundleResponseModel(success=not has_errors, issues=issues)


async def _validate_python_package_compatibility(
    bundle: BundleModel,
    platform_tag: str,
    package_filename: str,
) -> list[BundleIssueModel]:
    """Validates a single package's Python compatibility against the installers.

    The package is compared with all installers of the bundle installer
    version, which may be used together with it: installers of the
    platform, whose distro and arch do not conflict with the platform tag.

    Returns a list of found issues.
    """
    try:
        manifest = await get_manifest(package_filename)
    except Exception:
        return [
            BundleIssueModel(
                severity="error",
                addon=None,
                message=f"Dependency package '{package_filename}' "
                f"manifest could not be loaded.",
                required_addon=None,
            )
        ]

    if not is_compatible_with_platform_tag(
        platform_tag, manifest.platform, manifest.distro_short, manifest.arch
    ):
        return [
            BundleIssueModel(
                severity="error",
                addon=None,
                message=(
                    f"Dependency package '{package_filename}' is built for "
                    f"'{manifest.platform_tag}' and cannot be used "
                    f"for '{platform_tag}'."
                ),
                required_addon=None,
            )
        ]

    package_python_version = manifest.python_version
    if not package_python_version:
        return []

    # 2. Fetch and validate installers
    if not bundle.installer_version:
        return [
            BundleIssueModel(
                severity="error",
                addon=None,
                message=(
                    f"Bundle {bundle.name} has no installer to validate "
                    f"dependency package '{package_filename}' with."
                ),
                required_addon=None,
            )
        ]

    tag_info = parse_platform_tag(platform_tag)
    installer_list = await get_installers(
        bundle.installer_version,
        cast(Platform, tag_info.platform),
    )
    installers = [
        installer
        for installer in installer_list.installers
        if is_compatible_with_platform_tag(
            platform_tag, installer.platform, installer.distro_short, installer.arch
        )
    ]
    if not installers:
        return [
            BundleIssueModel(
                severity="error",
                addon=None,
                message=(
                    f"No installer {bundle.installer_version} found "
                    f"for {bundle.name} on platform '{platform_tag}'."
                ),
                required_addon=None,
            )
        ]

    issues: list[BundleIssueModel] = []
    for installer in installers:
        if issue := _compare_python_versions(
            package_filename,
            package_python_version,
            platform_tag,
            installer.filename,
            installer.python_version,
        ):
            issues.append(issue)
    return issues


def _compare_python_versions(
    package_filename: str,
    package_python_version: str,
    platform_tag: str,
    installer_filename: str,
    installer_python_version: str | None,
) -> BundleIssueModel | None:
    if not installer_python_version:
        return None

    # Compiled wheels are bound to the minor version (cp311, cp312...),
    # so patch versions of the dependency package and installer may differ
    package_minor = _python_minor(package_python_version)
    installer_minor = _python_minor(installer_python_version)
    if package_minor is None or installer_minor is None:
        return BundleIssueModel(
            severity="warning",
            addon=None,
            message=(
                f"Unable to compare Python versions of dependency package "
                f"'{package_filename}' ({package_python_version}) and installer "
                f"'{installer_filename}' ({installer_python_version})."
            ),
            required_addon=None,
        )
    if package_minor == installer_minor:
        return None

    return BundleIssueModel(
        severity="error",
        addon=None,
        message=(
            f"Dependency package '{package_filename}' on '{platform_tag}' "
            f"requires Python {package_python_version}, "
            f"but installer '{installer_filename}' uses {installer_python_version}."
        ),
        required_addon=None,
    )

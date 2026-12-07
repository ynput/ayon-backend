import semver


def is_compatible_version(version: str, requirements: str) -> bool:
    """Return True if a version satisfies all comma-separated requirements

    For example `is_compatible_version("1.5.0", ">=1.0.0,<2.0.0")` is True.
    Raises ValueError when the version or a requirement is not valid semver.
    """
    parsed_version = semver.Version.parse(version)
    conditions = requirements.split(",")
    for condition in conditions:
        condition = condition.strip()
        if not parsed_version.match(condition):
            return False
    return True

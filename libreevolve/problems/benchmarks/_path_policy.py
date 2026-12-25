"""Shared path-shape checks for benchmark records and artifact metadata."""

from pathlib import Path, PurePosixPath, PureWindowsPath


# Windows device stems, including extensions/space-before-extension aliases.
# Keep this lexical: PurePath.is_reserved was removed in Python 3.15, while
# ntpath.isreserved is unavailable on Python 3.11/3.12.
# Rules: learn.microsoft.com/en-us/windows/win32/fileio/naming-a-file and
# CPython Lib/ntpath.py (_reserved_names / _isreservedname).
_WINDOWS_DEVICE_STEMS = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {prefix + digit for prefix in ("COM", "LPT") for digit in "123456789\u00b9\u00b2\u00b3"}
)


def safe_relative_path(value: object) -> Path | None:
    """Return a relative path accepted under both POSIX and Windows grammar.

    Validation runs on more than one host platform, so ``Path.is_absolute``
    alone is insufficient: on POSIX it accepts values such as ``C:/file`` and
    ``C:\\file`` as relative strings.
    """

    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    posix_path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if (
        value.startswith(("/", "\\"))
        or posix_path.is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
        or ".." in posix_path.parts
        or ".." in windows_path.parts
    ):
        return None
    # Check every Windows component, even on POSIX. Do not sanitize names:
    # stripping aliases or stream suffixes would change the artifact identity.
    if any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        return None
    for part in windows_path.parts:
        if (
            part.endswith((".", " "))
            or any(char in '<>:"|?*' for char in part)
            or part.partition(".")[0].rstrip(" ").upper() in _WINDOWS_DEVICE_STEMS
        ):
            return None
    return Path(value)

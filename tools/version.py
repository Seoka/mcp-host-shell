#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Read and set the project version (file VERSION in the repository root).

On develop the version always carries the suffix "-develop" (e.g. 0.1.1-develop):
the next patch version after the last release. A release (release/* or hotfix/*)
sets the real number; the automatic way back main -> develop (sync-develop.yaml)
sets the suffix again afterwards.

    tools/version.py get                 current version
    tools/version.py set 0.2.0           set the version
    tools/version.py develop             set <next patch>-develop (no-op if already suffixed)
    tools/version.py check-release       error if the version carries the suffix
    tools/version.py notes [VERSION]     release notes of VERSION (default: current) from
                                         RELEASE_NOTES.md, or CHANGELOG.md if not there

Only the single line in VERSION is changed (develop-guard.yaml relies on that).
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "VERSION"
CHANGELOG = ROOT / "CHANGELOG.md"
RELEASE_NOTES = ROOT / "RELEASE_NOTES.md"
SUFFIX = "-develop"
VALID = re.compile(r"\d+\.\d+\.\d+(-develop)?")


def get() -> str:
    v = VERSION_FILE.read_text().strip()
    if not VALID.fullmatch(v):
        sys.exit(f"{VERSION_FILE}: invalid version {v!r}")
    return v


def put(version: str) -> None:
    if not VALID.fullmatch(version):
        sys.exit(f"invalid version {version!r} (expected X.Y.Z or X.Y.Z{SUFFIX})")
    VERSION_FILE.write_text(version + "\n")


def next_develop(version: str) -> str:
    if version.endswith(SUFFIX):
        return version
    major, minor, patch = (int(x) for x in version.split("."))
    return f"{major}.{minor}.{patch + 1}{SUFFIX}"


def section(path: Path, version: str) -> str | None:
    """Body of the '## <version>...' section of a Markdown file (without the heading)."""
    if not path.is_file():
        return None
    m = re.search(rf"^## {re.escape(version)}(?![\w.-])[^\n]*\n(.*?)(?=^## |\Z)", path.read_text(), re.M | re.S)
    return m.group(1).strip() + "\n" if m else None


def notes(version: str) -> str:
    for path in (RELEASE_NOTES, CHANGELOG):
        body = section(path, version)
        if body:
            return body
    sys.exit(f"neither RELEASE_NOTES.md nor CHANGELOG.md has a section '## {version}'")


def main(argv: list[str]) -> None:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "get" and len(argv) == 2:
        print(get())
    elif cmd == "set" and len(argv) == 3:
        put(argv[2])
    elif cmd == "develop" and len(argv) == 2:
        old = get()
        new = next_develop(old)
        if new != old:
            put(new)
        print(new)
    elif cmd == "check-release" and len(argv) == 2:
        v = get()
        if v.endswith(SUFFIX):
            sys.exit(f"Version {v} carries the develop suffix; set the real number with "
                     f"'tools/version.py set X.Y.Z' before releasing.")
        print(v)
    elif cmd == "notes" and len(argv) in (2, 3):
        sys.stdout.write(notes(argv[2] if len(argv) == 3 else get()))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)

"""Verify that the active Python environment contains the wheel for a source checkout."""

from __future__ import annotations

import argparse
from importlib import import_module, metadata, util
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tomllib


PACKAGE = "agent_context_substrate"
DISTRIBUTION = "agent-context-substrate"


def _generated(path: PurePosixPath) -> bool:
    return "__pycache__" in path.parts or path.suffix == ".pyc"


def _package_files(root: Path) -> set[PurePosixPath]:
    paths = (PurePosixPath(path.relative_to(root).as_posix()) for path in root.rglob("*") if path.is_file())
    return {path for path in paths if not _generated(path)}


def verify(source: Path) -> tuple[int, list[str]]:
    source_package = source / "src" / PACKAGE
    project = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["name"] != DISTRIBUTION or not (source_package / "__init__.py").is_file():
        return 0, ["Source is not an agent-context-substrate checkout."]
    expected = {path for path in _package_files(source_package) if path.suffix == ".py" or path.parts[0] == "assets"}

    try:
        installed = metadata.distribution(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return len(expected), ["Distribution is missing from the active Python environment."]

    problems = []
    installed_metadata = installed.metadata
    for header, key in (("Name", "name"), ("Version", "version"), ("Requires-Python", "requires-python")):
        if installed_metadata.get(header) != project[key]:
            problems.append(f"Distribution {header} differs from the source project.")
    if installed_metadata.get("License-Expression") != project["license"]:
        problems.append("Distribution license expression differs from the source project.")
    scripts = {entry.name: entry.value for entry in installed.entry_points if entry.group == "console_scripts"}
    if scripts != project["scripts"]:
        problems.append("Distribution console scripts differ from the source project.")

    direct_url = installed.read_text("direct_url.json")
    editable = direct_url and json.loads(direct_url).get("dir_info", {}).get("editable")
    if editable or not installed.read_text("WHEEL"):
        problems.append("A non-editable wheel installation is required.")

    installed_package = Path(installed.locate_file(PACKAGE))
    spec = util.find_spec(PACKAGE)
    if not spec or not spec.origin or Path(spec.origin).resolve() != (installed_package / "__init__.py").resolve():
        problems.append("The active Python import resolves outside the installed distribution.")

    recorded = set()
    for entry in installed.files or ():
        path = PurePosixPath(entry)
        if path.parts[:1] == (PACKAGE,) and len(path.parts) > 1 and not _generated(path):
            recorded.add(PurePosixPath(*path.parts[1:]))
    present = _package_files(installed_package)
    for path in sorted(expected - (present & recorded)):
        problems.append(f"Missing from installed files or metadata: {path}")
    for path in sorted(expected & present & recorded):
        if (source_package / path).read_bytes() != (installed_package / path).read_bytes():
            problems.append(f"File differs from source: {path}")
    extras = (present | recorded) - expected
    if extras:
        problems.append(f"Unexpected installed package files: {len(extras)}")
    return len(expected), problems


def _installed_modules(package_dir: Path) -> bool:
    modules = {
        name: module for name, module in sys.modules.copy().items()
        if name == PACKAGE or name.startswith(PACKAGE + ".")
    }
    for module in modules.values():
        origin = getattr(module, "__file__", None)
        if not origin or not Path(origin).resolve().is_relative_to(package_dir):
            return False
    return PACKAGE in modules


def _run_installed_tests(source: Path, arguments: list[str]) -> int:
    # Some older test modules prepend checkout/src at collection time. Bind
    # the installed package first, then check submodule origins after pytest.
    package_dir = Path(metadata.distribution(DISTRIBUTION).locate_file(PACKAGE)).resolve()
    import_module(PACKAGE)
    if not _installed_modules(package_dir):
        print("Package imports outside the verified installation before pytest.")
        return 1
    import pytest

    os.chdir(source)
    code = int(pytest.main([*arguments, "-o", "pythonpath="]))
    if not _installed_modules(package_dir):
        print("Package imports outside the verified installation after pytest.")
        return code or 1
    print("Verified installed module origins before and after pytest.")
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1], help="Source checkout")
    parser.add_argument("--pytest", nargs=argparse.REMAINDER, metavar="ARG",
                        help="Run pytest against the verified installation. Pass test arguments last.")
    args = parser.parse_args()
    try:
        count, problems = verify(args.source)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("Could not read source files or installed distribution metadata.")
        return 1
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(f"Verified installed wheel metadata and {count} package files.")
    if args.pytest is not None:
        return _run_installed_tests(args.source, args.pytest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Preserve staged resources and produced files in a Raw attempt workspace."""

from __future__ import annotations

import filecmp
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from stat import S_IMODE


def _raise_walk_error(error: OSError) -> None:
    raise error


def _files(root: Path) -> Iterator[Path]:
    if root.is_symlink() or not root.is_dir():
        return
    for directory, dirs, names in os.walk(root, onerror=_raise_walk_error):
        parent = Path(directory)
        dirs[:] = sorted(name for name in dirs if not (parent / name).is_symlink())
        for name in sorted(names):
            file = parent / name
            if not file.is_symlink() and file.is_file():
                yield file


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def copy_workspace_files(source: Path, destination: Path) -> None:
    for file in _files(source):
        _copy_file(file, destination / file.relative_to(source))


def finalize_workspace_archive(workspace: Path, stage: Path, input_directory: Path) -> bool:
    """Publish the archive after scoring, while keeping the live paths until then."""
    archive = stage / "workspace"
    inputs = archive / "input"
    for file in _files(workspace):
        relative = file.relative_to(workspace)
        if relative.is_relative_to(input_directory):
            original = inputs / relative.relative_to(input_directory)
            if (
                original.is_file()
                and S_IMODE(file.stat().st_mode) == S_IMODE(original.stat().st_mode)
                and filecmp.cmp(file, original, shallow=False)
            ):
                continue
        _copy_file(file, archive / "artifacts" / relative)

    previous = stage / "live-workspace"
    workspace.rename(previous)
    try:
        if archive.is_dir():
            archive.rename(workspace)
    except BaseException:
        previous.rename(workspace)
        raise
    return workspace.is_dir()

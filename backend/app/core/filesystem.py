"""Filesystem helpers for application-owned directories."""

import os
import shutil
import stat
from pathlib import Path


def remove_owned_directory(path: Path) -> None:
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Cleanup path resolves outside its expected location: {path}")

    def remove_readonly_file(remove, filename, exc_info):
        error = exc_info[1]
        if os.name != "nt" or not isinstance(error, PermissionError) or remove != os.unlink:
            raise error
        info = os.stat(filename, follow_symlinks=False)
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise error
        os.chmod(filename, info.st_mode | stat.S_IWRITE)
        os.unlink(filename)

    try:
        shutil.rmtree(path, onerror=remove_readonly_file)
    except FileNotFoundError:
        if path.exists():
            raise

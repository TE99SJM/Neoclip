"""Read one directory in an isolated process, streaming results as JSON lines."""

import json
import os
import stat
import sys
from pathlib import Path
from urllib.parse import quote

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm"}


def scan_directory(root, relative):
    # The caller supplies directories discovered beneath root, never user input.
    try:
        (root / relative).resolve().relative_to(root)
    except ValueError:
        return
    with os.scandir(root / relative) as entries:
        for entry in entries:
            if entry.name.startswith("."):
                continue
            path = Path(entry.path)
            name = path.relative_to(root).as_posix()
            yield {"checking": name}
            try:
                if entry.is_dir(follow_symlinks=False):
                    yield {"directory": name}
                    continue
                if path.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                if entry.is_symlink():
                    path.resolve().relative_to(root)
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size < 1:
                    continue
            except (FileNotFoundError, ValueError):
                continue
            except OSError:
                yield {"unavailable": name}
                continue
            yield {"file": {
                "name": entry.name,
                "path": name,
                "original_url": f"/api/media?path={quote(name)}",
                "size_bytes": info.st_size,
                "modified_ns": str(info.st_mtime_ns),
            }}


def _output():
    # A windowed Neoclip.exe may start without sys.stdout even when the
    # parent connected a pipe; write to the inherited handle directly.
    if sys.stdout is not None:
        return sys.stdout
    return os.fdopen(1, "w", encoding="utf-8", newline="\n")


def main(argv):
    out = _output()
    try:
        for record in scan_directory(Path(argv[0]), argv[1]):
            out.write(json.dumps(record) + "\n")
            out.flush()
        out.write(json.dumps({"complete": True}) + "\n")
        out.flush()
        return 0
    except OSError:
        out.write(json.dumps({"unavailable": argv[1]}) + "\n")
        out.flush()
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

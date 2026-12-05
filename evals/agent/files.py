"""Reading and writing the files of a run directory without following a link (the safety review
of WP-22B, M3).

A run directory under `evals/reports/agent/` can be committed, so a contributor can supply it. A
link in it must never make the command read, cut or overwrite a file somewhere else. So:

- a run directory that is a link, and any file in it that is a link (a dangling one included), is
  refused with `SetupError` before it is read or written;
- a file is read with `O_NOFOLLOW`, appended to with `O_NOFOLLOW`, and replaced through a new
  temporary file in the same directory and `os.replace`, so a half-written report or state file
  is never seen and a link at the target is replaced, not followed.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from evals.agent.model import SetupError

REPORTS_ROOT = Path(__file__).resolve().parents[1] / "reports"
"""`evals/reports/` of this repository: what a contributor can commit run directories to."""


def _components(path: Path) -> list[Path]:
    """`path` itself, its directory, `REPORTS_ROOT` and `REPORTS_ROOT/agent` always (so a path
    given through a linked checkout cannot pass a linked `evals/reports`), and, when `path` lies
    under `REPORTS_ROOT` (judged by its text, links not followed), every directory from
    `REPORTS_ROOT` down to it."""
    found = [REPORTS_ROOT, REPORTS_ROOT / "agent", path.parent, path]
    absolute = Path(os.path.abspath(path))
    try:
        below = absolute.relative_to(REPORTS_ROOT)
    except ValueError:
        return found
    walk = REPORTS_ROOT
    found.append(walk)
    for part in below.parts:
        walk = walk / part
        found.append(walk)
    return found


def check_not_link(path: Path) -> None:
    """Raises `SetupError` when `path` or its directory is a link (also a dangling one), and, for
    a path under `evals/reports/`, when any directory on the way from there is one (for example
    `evals/reports/agent` itself, which would send every run directory somewhere else)."""
    for candidate in _components(path):
        if candidate.is_symlink():
            where = (
                "in the run directory"
                if candidate.parent == path.parent
                else "on the way to the run directory"
            )
            raise SetupError(
                f"{candidate.name} {where} is a link; the run directory and its files must be "
                "plain (a link could make the command read or change another file)"
            )


def read_bytes(path: Path) -> bytes:
    """The bytes of a plain file. Raises `SetupError` for a link, `OSError` otherwise."""
    check_not_link(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read()


def write_atomic(path: Path, data: bytes) -> None:
    """Replace `path` by `data`: written to a new temporary file next to it, then moved over it."""
    check_not_link(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def write_text_atomic(path: Path, text: str) -> None:
    write_atomic(path, text.encode("utf-8"))


def append_line(path: Path, data: bytes) -> None:
    """Append `data` to a plain file (created if missing), flushed and synced."""
    check_not_link(path)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())

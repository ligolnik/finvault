"""Small helpers for comparing and writing paths."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from finvault.errors import FinvaultError


def is_under(path: str, root: str) -> bool:
    """True when ``path`` equals ``root`` or sits inside it (by path components)."""
    path = os.path.normpath(path)
    root = os.path.normpath(root)
    if path == root:
        return True
    prefix = root if root.endswith("/") else root + "/"
    return path.startswith(prefix)


def _sweep_realpath(path: str) -> str:
    try:
        return os.path.realpath(path)
    except (ValueError, OSError) as exc:
        raise FinvaultError(
            f"can't resolve a sweep path: {exc}",
            "check the folder paths in the config and the project paths in history.jsonl, then try again",
        ) from None


def _file_id(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise FinvaultError(
            f"can't check the identity of {path}: {exc.strerror}",
            "check permissions and symlinks along the path, then run the command again",
        ) from None
    return st.st_dev, st.st_ino


def _ignores_case(folder: Path) -> bool:
    # Darwin's _PC_CASE_SENSITIVE is 11, omitted from CPython's pathconf_names.
    # Ask the volume that contains the missing name, without writing a probe.
    if sys.platform != "darwin" and "PC_CASE_SENSITIVE" not in os.pathconf_names:
        return False
    try:
        sensitive = os.pathconf(folder, os.pathconf_names.get("PC_CASE_SENSITIVE", 11))
    except OSError:
        sensitive = -1
    if sensitive == -1:
        raise FinvaultError(
            f"can't tell whether {folder} is on a case-sensitive volume",
            "check the volume is mounted and accessible, then run the command again",
        )
    return sensitive == 0


@dataclass(frozen=True)
class SweepRoot:
    """A resolved name and the identity of its deepest existing ancestor."""

    real: str
    anchor: tuple[int, int]
    missing: str
    ignore_case: bool

    @classmethod
    def capture(cls, path: str) -> SweepRoot:
        real = _sweep_realpath(path)
        folder = Path(real)
        while (anchor := _file_id(folder)) is None:
            folder = folder.parent
        missing = unicodedata.normalize("NFC", real[len(str(folder)) :])
        ignore_case = bool(missing) and _ignores_case(folder)
        if ignore_case:
            missing = missing.casefold()
        return cls(unicodedata.normalize("NFC", real), anchor, missing, ignore_case)


def under_sweep_roots(path: str, roots: tuple[SweepRoot, ...]) -> bool:
    """Match resolved ancestors by device and inode, even across alternate spellings.

    Keep the resolved text too. A mounted image and its closed mountpoint have
    different identities, and deleted components have no identity at all.
    """
    if not roots or not os.path.isabs(path):
        return False
    real = _sweep_realpath(path)
    normalized = unicodedata.normalize("NFC", real)
    if any(is_under(normalized, root.real) for root in roots):
        return True
    # Stop at a matching mountpoint before trying to stat its mode-000 children.
    candidate = Path(real)
    for folder in (*reversed(candidate.parents), candidate):
        identity = _file_id(folder)
        if identity is None:
            break
        for root in roots:
            if identity != root.anchor:
                continue
            if not root.missing:
                return True
            tail = unicodedata.normalize("NFC", real[len(str(folder)) :])
            if root.ignore_case:
                tail = tail.casefold()
            if is_under(tail, root.missing):
                return True
    return False


def path_variants(path: str) -> tuple[str, ...]:
    """The path as written plus its resolved form (e.g. /tmp vs /private/tmp)."""
    norm = os.path.normpath(path)
    real = os.path.realpath(norm)
    return (norm,) if real == norm else (norm, real)


def same_path(a: str, b: str) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


def fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.filename is None:
            exc.filename = path
        raise
    finally:
        os.close(fd)


def write_temp_beside(path: str, data: bytes, mode: int) -> str:
    """Write ``data`` to a fsynced temp file in ``path``'s folder and return its name.

    The temp may hold vault lines, so it is removed on any failure, Ctrl-C included.
    """
    folder = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=folder)
    written = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        written = True
    finally:
        if not written:
            os.unlink(tmp)
    return tmp


def append_fsync(path: str, data: bytes, mode: int = 0o600) -> None:
    """Append and fsync. Refuses (ELOOP) when ``path`` is a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "ab") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def trim_partial_line(path: str) -> int:
    """Cut a last line that lacks its newline and return how many bytes were cut.

    Every append finvault makes ends in a newline, so an unterminated tail is
    the remains of an append that failed part way (a full disk, a crash). Its
    full line is still at its source and is appended again on the retry.
    """
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    try:
        size = os.fstat(fd).st_size
        if size == 0 or os.pread(fd, 1, size - 1) == b"\n":
            return 0
        keep = 0
        end = size
        while end > 0:
            start = max(0, end - (1 << 16))
            cut = os.pread(fd, end - start, start).rfind(b"\n")
            if cut >= 0:
                keep = start + cut + 1
                break
            end = start
        os.ftruncate(fd, keep)
        os.fsync(fd)
        return size - keep
    finally:
        os.close(fd)


def ensure_dir_inside(path: str, root: str, mode: int = 0o700, *, create: bool = True) -> None:
    """Check ``path`` folder by folder below ``root``, optionally creating missing folders.

    Every component between ``root`` and ``path`` must be a real folder, so
    nothing written under ``path`` can land outside ``root``.
    """
    root = os.path.normpath(root)
    path = os.path.normpath(path)
    hint = "finvault keeps swept data only inside the vault; move that entry away and run the command again"
    if not is_under(path, root):
        raise FinvaultError(f"{path} is not inside {root}", hint)
    if os.path.islink(root) or not os.path.isdir(root):
        raise FinvaultError(f"{root} is not a folder", hint)
    rel = os.path.relpath(path, root)
    if rel == ".":
        return
    cur = root
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if not create:
                return
            os.mkdir(cur, mode)
            st = os.lstat(cur)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise FinvaultError(f"{cur} is a symlink or not a folder", hint)

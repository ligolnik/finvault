"""macOS attributes that os.stat doesn't expose at full precision or at all."""

from __future__ import annotations

import ctypes
import os
import struct
import sys

# <sys/attr.h>: bitmap count, reserved, common, volume, directory, file, fork.
_CREATION = struct.pack("=HH5I", 5, 0, 0x200, 0, 0, 0, 0)  # ATTR_CMN_CRTIME
_ENTRIES = struct.pack("=HH5I", 5, 0, 0, 0, 2, 0, 0)  # ATTR_DIR_ENTRYCOUNT
_NOFOLLOW = 1  # FSOPT_NOFOLLOW
_NS = 1_000_000_000
_LIBC = ctypes.CDLL(None, use_errno=True)
if sys.platform == "darwin":
    _ARGS = (ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
    _LIBC.getattrlist.argtypes = (ctypes.c_char_p, *_ARGS)
    _LIBC.fgetattrlist.argtypes = (ctypes.c_int, *_ARGS)
    _LIBC.fsetattrlist.argtypes = (ctypes.c_int, *_ARGS)


def _read(path: str | int, attributes: bytes, size: int) -> bytes:
    # getattrlist prefixes the requested value with the total length (uint32).
    buf = ctypes.create_string_buffer(4 + size)
    if isinstance(path, int):
        result = _LIBC.fgetattrlist(path, attributes, buf, len(buf), 0)
    else:
        result = _LIBC.getattrlist(os.fsencode(path), attributes, buf, len(buf), _NOFOLLOW)
    if result:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), path)
    if struct.unpack_from("=I", buf)[0] != len(buf):
        raise OSError(f"unexpected attribute length for {path}")
    return buf.raw[4:]


def entry_count(path: str) -> int:
    """Count even a mode-000 directory without ever making it writable."""
    if sys.platform == "darwin":
        return int(struct.unpack("=I", _read(path, _ENTRIES, 4))[0])
    # Test hosts without getattrlist need read permission to list names.
    try:
        return len(os.listdir(path))
    except PermissionError:
        mode = os.lstat(path).st_mode & 0o7777
        os.chmod(path, mode | 0o400, follow_symlinks=False)
        try:
            return len(os.listdir(path))
        finally:
            os.chmod(path, mode, follow_symlinks=False)


def birthtime_ns(path: str | int) -> int | None:
    """Read a Darwin timespec without the rounding of stat's float st_birthtime."""
    if sys.platform != "darwin":
        return None
    sec, ns = struct.unpack("=qq", _read(path, _CREATION, 16))
    return int(sec) * _NS + int(ns)


def restore_times(fd: int, birth: int | None, atime: int, mtime: int) -> None:
    """Restore dates on an open copy, never through a symlink."""
    if birth is not None:
        # APFS moves creation back when mtime precedes it.
        os.utime(fd, ns=(atime, birth))
    os.utime(fd, ns=(atime, mtime))
    if birth is not None and birthtime_ns(fd) != birth:
        # rsync can truncate mtime below the original creation time. utime
        # cannot move creation forward again, so set it explicitly.
        timespec = struct.pack("=qq", *divmod(birth, _NS))
        if _LIBC.fsetattrlist(fd, _CREATION, timespec, len(timespec), 0):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))

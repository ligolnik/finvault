"""Checksum lists: the sha256 of every file under a folder.

A manifest is stored inside its own image at ``.finvault/manifest.json``, so file
names never sit on disk in plain text while the vault is locked. Its shape is
documented in docs/state.md.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from dataclasses import dataclass, field

from finvault import macattrs
from finvault.errors import FinvaultError
from finvault.jsonutil import as_dict, as_list
from finvault.pathutil import write_temp_beside

SCHEMA_VERSION = 2
MANIFEST_DIR = ".finvault"
MANIFEST_FILE = "manifest.json"
MIGRATION_COMPLETE = "migration-complete"
# Present only while an image is a disposable copy that has never been open at its real path.
COPY_IN_PROGRESS = "copy-in-progress"
# Names macOS creates at a volume root; never part of the user's data.
VOLUME_ENTRIES = frozenset(
    {MANIFEST_DIR, ".fseventsd", ".Spotlight-V100", ".Trashes", ".TemporaryItems", ".DocumentRevisions-V100"}
)
CHUNK = 1 << 20


def _damaged(where: str, reason: str = "is damaged") -> FinvaultError:
    plain = os.path.dirname(os.path.dirname(where)) + ".plain"
    if os.path.isdir(plain):
        hint = f"the original is safe at {plain}; see README: Rollback"
    else:
        hint = f"keep the image and check for {plain} or the encrypted archive; see README: Rollback"
    return FinvaultError(f"checksum list at {where} {reason}", hint)


@dataclass(frozen=True)
class FileTimes:
    birthtime_ns: int | None
    mtime_ns: int

    @classmethod
    def read(cls, path: str, st: os.stat_result) -> FileTimes:
        try:
            return cls(macattrs.birthtime_ns(path), st.st_mtime_ns)
        except OSError as exc:
            raise FinvaultError(
                f"cannot read the creation date of {path} ({exc})",
                "check permissions and that the volume supports creation dates, then try again",
            ) from exc


@dataclass
class Manifest:
    files: dict[str, dict[str, object]] = field(default_factory=dict[str, dict[str, object]])
    symlinks: dict[str, str] = field(default_factory=dict[str, str])
    dirs: list[str] = field(default_factory=list[str])
    special: list[str] = field(default_factory=list[str])
    times: dict[str, FileTimes] = field(default_factory=dict[str, FileTimes])
    schema_version: int = SCHEMA_VERSION

    def to_json(self) -> dict[str, object]:
        data: dict[str, object] = {
            "schema_version": self.schema_version,
            "files": self.files,
            "symlinks": self.symlinks,
            "dirs": self.dirs,
            "special": self.special,
        }
        if self.schema_version >= 2:
            data["times"] = {
                rel: {"birthtime_ns": t.birthtime_ns, "mtime_ns": t.mtime_ns} for rel, t in self.times.items()
            }
        return data

    @classmethod
    def from_json(cls, data: object, where: str) -> Manifest:
        table = as_dict(data)
        version = table.get("schema_version") if table is not None else None
        if table is None or type(version) is not int or version not in (1, SCHEMA_VERSION):
            raise FinvaultError(
                f"checksum list at {where} has an unknown format",
                f"this finvault reads schema_version 1 and {SCHEMA_VERSION}; update finvault",
            )
        files_raw = as_dict(table.get("files"))
        links_raw = as_dict(table.get("symlinks"))
        dirs_raw = as_list(table.get("dirs"))
        special_raw = as_list(table.get("special", [])) or []
        if files_raw is None or links_raw is None or dirs_raw is None:
            raise _damaged(where)
        files: dict[str, dict[str, object]] = {}
        for rel, entry in files_raw.items():
            info = as_dict(entry)
            if info is None:
                raise _damaged(where)
            files[rel] = info
        dirs = [str(d) for d in dirs_raw]
        times: dict[str, FileTimes] = {}
        if version >= 2:
            raw = as_dict(table.get("times"))
            if raw is None or set(raw) != set(files) | set(dirs):
                raise _damaged(where)
            for rel, value in raw.items():
                item = as_dict(value)
                if item is None or "birthtime_ns" not in item:
                    raise _damaged(where)
                birth, mtime = item["birthtime_ns"], item.get("mtime_ns")
                if type(mtime) is not int or (birth is None and sys.platform == "darwin"):
                    raise _damaged(where)
                if birth is not None and type(birth) is not int:
                    raise _damaged(where)
                times[rel] = FileTimes(birth, mtime)
        return cls(
            files=files,
            symlinks={rel: str(target) for rel, target in links_raw.items()},
            dirs=dirs,
            special=[str(s) for s in special_raw],
            times=times,
            schema_version=version,
        )

    def file_count(self) -> int:
        return len(self.files) + len(self.symlinks)

    def without(self, top_names: frozenset[str]) -> Manifest:
        """A copy without entries under the given top-level names."""
        if not top_names:
            return self

        def keep(rel: str) -> bool:
            return rel.split(os.sep, 1)[0] not in top_names

        return Manifest(
            files={r: v for r, v in self.files.items() if keep(r)},
            symlinks={r: v for r, v in self.symlinks.items() if keep(r)},
            dirs=[d for d in self.dirs if keep(d)],
            special=[x for x in self.special if keep(x)],
            times={r: v for r, v in self.times.items() if keep(r)},
            schema_version=self.schema_version,
        )


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _walk_error(err: OSError) -> None:
    """Fail the walk: a folder that can't be listed must never look empty."""
    raise FinvaultError(
        f"can't read {err.filename}: {err.strerror}",
        "make every folder in it readable (chmod u+rx) and run the command again",
    ) from err


FileStats = dict[str, os.stat_result]


def build_manifest(
    root: str, *, volume_root: bool = False, exclude: frozenset[str] = frozenset(), stats: FileStats | None = None
) -> Manifest:
    """Hash every file under ``root``.

    ``volume_root`` skips macOS volume entries at the top level; ``exclude`` skips
    further top-level names (the sweep archive folder). Optional pre-read stats
    let the caller detect edits to early files while later ones are hashed.
    Only the creation and modification times are saved alongside file checksums.
    """
    m = Manifest()
    if stats is not None:
        stats["."] = os.lstat(root)
    skip: frozenset[str] = (VOLUME_ENTRIES if volume_root else frozenset[str]()) | exclude
    for dirpath, dirnames, all_files in os.walk(root, topdown=True, onerror=_walk_error, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root)
        filenames = all_files
        if rel_dir == "." and skip:
            dirnames[:] = [d for d in dirnames if d not in skip]
            filenames = [f for f in all_files if f not in skip]
        dirnames.sort()
        for name in list(dirnames):
            rel = name if rel_dir == "." else os.path.join(rel_dir, name)
            full = os.path.join(dirpath, name)
            st = os.lstat(full)
            if stats is not None:
                stats[rel] = st
            if stat.S_ISLNK(st.st_mode):
                m.symlinks[rel] = os.readlink(full)
                dirnames.remove(name)
            else:
                m.dirs.append(rel)
                m.times[rel] = FileTimes.read(full, st)
        for name in sorted(filenames):
            rel = name if rel_dir == "." else os.path.join(rel_dir, name)
            full = os.path.join(dirpath, name)
            st = os.lstat(full)
            if stats is not None:
                stats[rel] = st
            if stat.S_ISLNK(st.st_mode):
                m.symlinks[rel] = os.readlink(full)
            elif stat.S_ISREG(st.st_mode):
                m.times[rel] = FileTimes.read(full, st)
                m.files[rel] = {"sha256": sha256_file(full), "size": st.st_size, "mode": stat.S_IMODE(st.st_mode)}
            else:
                m.special.append(rel)
    m.dirs.sort()
    m.special.sort()
    return m


def refuse_uncopyable(root: str, stats: FileStats, command: str) -> None:
    special: list[str] = []
    locked: list[str] = []
    immutable = stat.UF_IMMUTABLE | stat.SF_IMMUTABLE
    for rel, st in stats.items():
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            special.append(rel)
        if getattr(st, "st_flags", 0) & immutable:
            locked.append(rel)
    if special:
        raise FinvaultError(
            f"these special files can't be copied from {root}: {', '.join(sorted(special))}",
            f"stop the programs that use them, remove sockets and pipes they recreate, "
            f"and move device files aside, then {command}",
        )
    if locked:
        raise FinvaultError(
            f"these files are locked in Finder in {root}: {', '.join(sorted(locked))}",
            f"unlock them (chflags nouchg <file>, or ask an administrator to clear schg), then {command}",
        )


def restore_times(src: str, dst: str, expected: Manifest, stats: FileStats) -> None:
    """Restore only the expected files and directories in the temporary image."""
    for parent, dirs, files, fd in os.fwalk(dst, onerror=_walk_error):
        rel = os.path.relpath(parent, dst)
        prefix = "" if rel == "." else rel + os.sep
        dirs[:] = [name for name in dirs if prefix + name in expected.times and prefix + name not in expected.files]
        dates = FileTimes.read(src, stats["."]) if rel == "." else expected.times[rel]
        macattrs.restore_times(fd, dates.birthtime_ns, stats[rel].st_atime_ns, dates.mtime_ns)
        for name in files:
            key = prefix + name
            if key not in expected.files:
                continue
            dates = expected.times[key]
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                st = os.fstat(file_fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise FinvaultError(f"unexpected file at {key}", "check the temporary copy and retry migration")
                macattrs.restore_times(file_fd, dates.birthtime_ns, stats[key].st_atime_ns, dates.mtime_ns)
            finally:
                os.close(file_fd)


def refuse_hard_links(stats: FileStats) -> None:
    """Group regular files by device and inode, counting only names inside the source."""
    groups: dict[tuple[int, int], list[str]] = {}
    for rel, st in stats.items():
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            groups.setdefault((st.st_dev, st.st_ino), []).append(rel)
    if groups:
        names = sorted(rel for group in groups.values() for rel in group)
        outside = [group[0] for group in groups.values() if stats[group[0]].st_nlink > len(group)]
        message = f"these files are hard-linked: {', '.join(names)}"
        if outside:
            message += f". A name outside the folder would stay readable for {', '.join(sorted(outside))}"
        raise FinvaultError(message, "replace the extra names with copies (or symlinks), then migrate")


@dataclass
class ManifestDiff:
    missing: list[str] = field(default_factory=list[str])
    changed: list[str] = field(default_factory=list[str])
    added: list[str] = field(default_factory=list[str])

    def ok(self) -> bool:
        return not (self.missing or self.changed or self.added)

    def summary(self, limit: int = 20) -> dict[str, object]:
        return {
            "missing": len(self.missing),
            "changed": len(self.changed),
            "added": len(self.added),
            "examples": (self.missing + self.changed + self.added)[:limit],
        }


def changes_since(root: str, stats: FileStats) -> ManifestDiff:
    """Recheck identities and write times without doing another long hash pass."""
    diff = ManifestDiff()
    for rel, before in stats.items():
        try:
            after = os.lstat(os.path.join(root, rel))
        except (FileNotFoundError, NotADirectoryError):
            diff.missing.append(rel)
            continue
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
            or before.st_size != after.st_size
            or before.st_nlink != after.st_nlink
        ):
            diff.changed.append(rel)
    return diff


def compare(
    expected: Manifest, actual: Manifest, *, check_modes: bool = True, check_birthtime: bool = True
) -> ManifestDiff:
    """Paths missing from, changed in, or added to ``actual`` relative to ``expected``."""
    diff = ManifestDiff()
    for kind_exp, kind_act in (
        (expected.files, actual.files),
        (expected.symlinks, actual.symlinks),
    ):
        for rel, want in kind_exp.items():
            got = kind_act.get(rel)
            if got is None:
                diff.missing.append(rel)
            elif isinstance(want, dict) and isinstance(got, dict):
                if want.get("sha256") != got.get("sha256") or (check_modes and want.get("mode") != got.get("mode")):
                    diff.changed.append(rel)
            elif want != got:
                diff.changed.append(rel)
        diff.added.extend(rel for rel in kind_act if rel not in kind_exp)
    for want_paths, got_paths in ((expected.dirs, actual.dirs), (expected.special, actual.special)):
        diff.missing.extend(set(want_paths) - set(got_paths))
        diff.added.extend(set(got_paths) - set(want_paths))
    for rel in expected.times.keys() & actual.times.keys():
        before, after = expected.times[rel], actual.times[rel]
        if before.mtime_ns != after.mtime_ns or (check_birthtime and before.birthtime_ns != after.birthtime_ns):
            diff.changed.append(rel)
    diff.missing.sort()
    diff.changed = sorted(set(diff.changed))
    diff.added.sort()
    return diff


def manifest_path(volume: str) -> str:
    return os.path.join(volume, MANIFEST_DIR, MANIFEST_FILE)


def _metadata_dir(volume: str) -> str:
    """Validate an existing metadata directory without writing to the image."""
    folder = os.path.join(volume, MANIFEST_DIR)
    try:
        st = os.lstat(folder)
    except FileNotFoundError:
        return folder
    if not stat.S_ISDIR(st.st_mode):
        raise FinvaultError(
            f"{folder} is a symlink or not a folder",
            "keep the image aside and run finvault init for a fresh one",
        )
    return folder


def has_migration(volume: str) -> bool:
    """Protect completed copies and older or already exposed images with only a list."""
    folder = _metadata_dir(volume)
    for name in (MIGRATION_COMPLETE, MANIFEST_FILE):
        try:
            os.lstat(os.path.join(folder, name))
        except FileNotFoundError:
            continue
        return True
    return False


def save_manifest(volume: str, manifest: Manifest) -> None:
    folder = _metadata_dir(volume)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = manifest_path(volume)
    data = json.dumps(manifest.to_json(), indent=1, sort_keys=True).encode()
    tmp = write_temp_beside(path, data, 0o600)
    try:
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise


def copy_in_progress(volume: str) -> bool:
    try:
        os.lstat(os.path.join(_metadata_dir(volume), COPY_IN_PROGRESS))
    except FileNotFoundError:
        return False
    return True


def mark_copy_in_progress(volume: str) -> None:
    """Mark an image as a disposable copy before anything is written into it."""
    folder = _metadata_dir(volume)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.close(os.open(os.path.join(folder, COPY_IN_PROGRESS), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))


def clear_copy_in_progress(volume: str) -> None:
    """From here on the image may hold edits, so it must never be refreshed again."""
    os.unlink(os.path.join(_metadata_dir(volume), COPY_IN_PROGRESS))


def mark_migration_complete(volume: str) -> None:
    path = os.path.join(_metadata_dir(volume), MIGRATION_COMPLETE)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))


def load_manifest(volume: str) -> Manifest:
    path = manifest_path(volume)
    try:
        with open(path, "rb") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise FinvaultError(
            f"no checksum list at {path}",
            "this image was not filled by finvault migrate; nothing to verify against",
        ) from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise _damaged(path, "is not valid JSON") from None
    return Manifest.from_json(data, path)

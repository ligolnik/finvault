"""The finvault commands. Each takes a ``Config`` and ``Deps`` and returns an ``Outcome``.

Images are identified by their image path as ``hdiutil info`` reports it, never by
mountpoint or device name. Every image a vault owns lives under its own
``state_dir``, so two vaults on one Mac never touch each other's images.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from typing import Concatenate, ParamSpec

from finvault import macattrs
from finvault import manifest as mf
from finvault import sweep as sw
from finvault.config import SIZE_RE, Config, Folder
from finvault.errors import (
    EXIT_BUSY,
    EXIT_FAILURE,
    EXIT_INTERRUPTED,
    EXIT_MISMATCH,
    EXIT_OK,
    ConcurrentChangeError,
    FinvaultError,
)
from finvault.jsonutil import as_dict, as_list
from finvault.pathutil import fsync_dir, is_under, same_path, write_temp_beside
from finvault.platform import Attached, BusyTerminal, Platform, Process, match_terminals, size_mb

STATE_SCHEMA_VERSION = 1
STATE_MARKER = "vault.json"
PENDING_SWEEP = "pending-sweep.json"
PENDING_SCHEMA_VERSION = 1
DIR_MODE = 0o700
LOCKED_MODE = 0o000
MIN_PASSPHRASE_LEN = 12
KILL_WAIT_SEC = 15.0
KILL_POLL_SEC = 0.5
SWEEP_ATTEMPTS = 3
SWEEP_RETRY_SEC = 1.0
DETACH_SETTLE_SEC = 5.0
DETACH_ATTEMPTS = 15
DETACH_RETRY_SEC = 2.0
DETACH_POLL_SEC = 0.25
HOLDER_CHECKS = 3
HOLDER_RECHECK_SEC = 0.2
SIZE_UNITS = {"m": 1, "g": 1024, "t": 1024 * 1024}


@dataclass
class Deps:
    platform: Platform
    ask_passphrase: Callable[[], str]
    ask_new_passphrase: Callable[[], str]
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    warn: Callable[[str], None]


@dataclass
class Outcome:
    data: dict[str, object] = field(default_factory=dict[str, object])
    exit_code: int = EXIT_OK


# ------------------------------------------------------------------ state


@contextmanager
def _command_lock(cfg: Config) -> Generator[None, None, None]:
    """Keep the same inode across commands. Closing the fd releases the lock even on cancellation."""
    path = os.path.join(cfg.state_dir, "command.lock")
    with ExitStack() as cleanup:
        try:
            os.makedirs(cfg.state_dir, mode=DIR_MODE, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            cleanup.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise FinvaultError(f"{path} is not a private regular file", "move it aside and run the command again")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pid = os.pread(fd, 32, 0).partition(b"\n")[0]
                owner = f" (pid {int(pid)})" if pid.isdigit() else ""
                raise FinvaultError(
                    f"another finvault command is running on this vault{owner}", "wait for it to finish", EXIT_BUSY
                ) from None
            previous = os.pread(fd, 32, 0)
            if len(previous) == 32 or (previous and not previous.removesuffix(b"\n").isdigit()):
                raise FinvaultError(f"{path} contains unexpected data", "move it aside and run the command again")
            os.fchmod(fd, 0o600)
            record = f"{os.getpid()}\n".encode()
            if os.write(fd, record) != len(record):
                raise FinvaultError(f"could not write the pid to {path}", "check free space and run the command again")
            os.ftruncate(fd, len(record))
        except OSError as exc:
            raise FinvaultError(
                f"cannot lock {path}: {exc.strerror or exc}", "check the state folder and its permissions, then retry"
            ) from None
        yield


_P = ParamSpec("_P")


def _exclusive(command: Callable[Concatenate[Config, _P], Outcome]) -> Callable[Concatenate[Config, _P], Outcome]:
    @wraps(command)
    def run(cfg: Config, *args: _P.args, **kwargs: _P.kwargs) -> Outcome:
        with _command_lock(cfg):
            return command(cfg, *args, **kwargs)

    return run


def _marker_path(cfg: Config) -> str:
    return os.path.join(cfg.state_dir, STATE_MARKER)


def check_state(cfg: Config) -> None:
    """Refuse a state folder that another config already owns."""
    path = _marker_path(cfg)
    try:
        with open(path, "rb") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return
    except (json.JSONDecodeError, PermissionError) as exc:
        raise FinvaultError(f"cannot read {path}: {exc}", "fix or remove that file by hand") from None
    marker = as_dict(data)
    if marker is None or marker.get("schema_version") != STATE_SCHEMA_VERSION:
        raise FinvaultError(f"{path} has an unknown format", "update finvault")
    owner = marker.get("config_path")
    if owner != cfg.config_path:
        raise FinvaultError(
            f"state folder {cfg.state_dir} belongs to another vault ({owner})",
            "give each vault its own state_dir; if you moved this config, edit config_path in " + path,
        )


def ensure_state(cfg: Config) -> None:
    """Create the state folders (mode 700) and claim them for this config."""
    check_state(cfg)
    for d in (cfg.state_dir, cfg.images_dir, cfg.archive_dir, cfg.mnt_dir):
        os.makedirs(d, mode=DIR_MODE, exist_ok=True)
        os.chmod(d, DIR_MODE)
    path = _marker_path(cfg)
    if not os.path.exists(path):
        data = {"schema_version": STATE_SCHEMA_VERSION, "config_path": cfg.config_path}
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
            fh.write("\n")


# ---------------------------------------------------------------- helpers


def attached_by_folder(cfg: Config, deps: Deps) -> dict[str, Attached]:
    """This vault's attached images, keyed by folder name (matched on image path)."""
    return _by_folder(cfg, deps.platform.attached_images())


def _by_folder(cfg: Config, attached: list[Attached]) -> dict[str, Attached]:
    by_path = {a.image_path: a for a in attached}
    out: dict[str, Attached] = {}
    for folder in cfg.folders:
        image = by_path.get(os.path.realpath(cfg.image_path(folder)))
        if image is not None:
            out[folder.name] = image
    return out


def _lock_images(cfg: Config, attached: list[Attached]) -> dict[str, Attached]:
    """Include vault-owned verification mounts. A mountpoint alone never proves ownership."""
    out = _by_folder(cfg, attached)
    state = os.path.realpath(cfg.state_dir)
    mnt = os.path.join(state, "mnt")
    for image in attached:
        if image in out.values() or not is_under(image.image_path, state):
            continue
        if any(mp != mnt and is_under(mp, mnt) for mp in image.mount_points):
            # A relative path with a slash can't collide with a configured folder name.
            out["./" + os.path.relpath(image.image_path, state)] = image
    return out


def is_unlocked_at_path(folder: Folder, att: Attached | None) -> bool:
    if att is None:
        return False
    return any(same_path(mp, folder.path) for mp in att.mount_points)


def _mode(path: str) -> int | None:
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        return None


def _detach_image(cfg: Config, deps: Deps, image: str) -> None:
    """Close one image, looking up its current device by image path first.

    macOS can hold a volume for a moment after the last process using it
    exits, so a busy detach is tried again (never forced: that could lose
    writes still in flight).
    """
    real = os.path.realpath(image)
    for attempt in range(1, DETACH_ATTEMPTS + 1):
        att = next((a for a in deps.platform.attached_images() if a.image_path == real), None)
        if att is None:
            return
        if att.device is None:
            raise FinvaultError(f"can't find the device for {image}", "close it with Disk Utility")
        try:
            deps.platform.detach(att.device)
            return
        except FinvaultError as exc:
            if exc.exit_code != EXIT_BUSY:
                raise
            if attempt == DETACH_ATTEMPTS:
                raise FinvaultError(
                    exc.message,
                    "macOS may still be indexing the volume (Spotlight), or a program not visible to lsof holds it; "
                    "wait a minute and run finvault lock again",
                    EXIT_BUSY,
                ) from exc
            if attempt == 1:
                deps.warn(f"{image} is still busy; trying again for up to {int(DETACH_ATTEMPTS * DETACH_RETRY_SEC)} s")
            deps.sleep(DETACH_RETRY_SEC)


def _parse_size(size: str) -> int:
    if not SIZE_RE.fullmatch(size) or len(size) > 20:
        raise FinvaultError("invalid image size", "write it like '500m', '8g' or '1t'")
    return int(size[:-1]) * SIZE_UNITS[size[-1]]


def disk_usage(path: str) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path, followlinks=False):
        total += os.lstat(dirpath).st_blocks * 512
        for name in files:
            total += os.lstat(os.path.join(dirpath, name)).st_blocks * 512
    return total


def image_size_mb(cfg: Config, folder: Folder) -> int:
    if folder.size:
        return _parse_size(folder.size)
    used = disk_usage(folder.path) if os.path.isdir(folder.path) else 0
    return max(cfg.image.min_size_gb * 1024, size_mb(used * cfg.image.size_factor))


def _existing_unattached_image(cfg: Config, deps: Deps, exclude: str | None = None) -> str | None:
    attached = {a.image_path for a in deps.platform.attached_images()}
    for f in cfg.folders:
        image = cfg.image_path(f)
        if image != exclude and os.path.isdir(image) and os.path.realpath(image) not in attached:
            return image
    return None


def _vault_passphrase(cfg: Config, deps: Deps, exclude: str | None = None) -> str:
    """Ask for the vault's passphrase and check it against one of its images.

    A closed image is preferred; an unlocked one is checked too, so a new image
    or archive can never get a different passphrase.
    """
    images = [
        cfg.image_path(f) for f in cfg.folders if cfg.image_path(f) != exclude and os.path.isdir(cfg.image_path(f))
    ]
    if not images:
        return deps.ask_new_passphrase()
    probe = _existing_unattached_image(cfg, deps, exclude) or images[0]
    return _checked_passphrase(deps, probe)


def _checked_passphrase(deps: Deps, probe: str) -> str:
    pw = deps.ask_passphrase()
    if not deps.platform.check_passphrase(probe, pw):
        raise FinvaultError("wrong passphrase for this vault", "type the passphrase this vault's images use")
    return pw


def _busy_report(procs: list[Process]) -> list[dict[str, object]]:
    return [{"pid": p.pid, "command": p.command, "files": p.files[:5]} for p in procs]


def _busy_terminals(deps: Deps, procs: list[Process]) -> list[BusyTerminal] | None:
    """The hc terminals the busy processes run under, found by process ancestry.

    None when hc is unavailable; [] when nothing is busy (hc is not asked).
    """
    if not procs:
        return []
    terms = deps.platform.hc_terminals()
    if terms is None:
        return None
    parents = deps.platform.process_parents()
    return match_terminals([p.pid for p in procs], parents, terms, os.getpid())


def _term_report(terms: list[BusyTerminal] | None) -> list[dict[str, object]] | None:
    if terms is None:
        return None
    return [
        {
            "address": b.terminal.address,
            "cwd": b.terminal.cwd,
            "where": b.terminal.where,
            "busy_pids": list(b.busy_pids),
            "self": b.is_self,
        }
        for b in terms
    ]


def _manifest_excludes(cfg: Config, folder: Folder) -> frozenset[str]:
    if cfg.sweep is not None and cfg.sweep.archive_folder == folder.name:
        return frozenset({cfg.sweep.archive_subdir})
    return frozenset()


# ------------------------------------------------------------------- init


@_exclusive
def init(cfg: Config, deps: Deps, name: str) -> Outcome:
    folder = cfg.folder(name)
    image = cfg.image_path(folder)
    ensure_state(cfg)
    if os.path.exists(image):
        return Outcome({"name": name, "image": image, "created": False, "reason": "image already exists"})
    size = image_size_mb(cfg, folder)
    pw = _vault_passphrase(cfg, deps, exclude=image)
    deps.platform.create_image(image, size, f"finvault-{name}", pw)
    return Outcome({"name": name, "image": image, "created": True, "size_mb": size})


@_exclusive
def resize(cfg: Config, deps: Deps, name: str, size: str) -> Outcome:
    """Resize a closed image, including one whose first migration ran out of space."""
    folder = cfg.folder(name)
    image = cfg.image_path(folder)
    requested = _parse_size(size)
    check_state(cfg)
    if os.path.islink(image) or not os.path.isdir(image):
        raise FinvaultError(f"no usable image for {name}", f"check {image} or run finvault init {name} first")
    if name in attached_by_folder(cfg, deps):
        raise FinvaultError(f"the image for {name} is open", "run finvault lock first, then retry resize")
    pw = deps.ask_passphrase()
    minimum, old = deps.platform.resize_limits(image, pw)
    if requested < minimum:
        raise FinvaultError(
            f"the image for {name} needs more room than {size}",
            f"choose a size of at least {minimum}m and run finvault resize {name} again",
        )
    deps.platform.resize_image(image, size, pw)
    _, new = deps.platform.resize_limits(image, pw)
    return Outcome({"name": name, "old_size_mb": old, "new_size_mb": new})


# ---------------------------------------------------------------- migrate


def _require_idle(deps: Deps, path: str, *, recursive: bool) -> None:
    procs = deps.platform.open_files(path, recursive=recursive)
    if procs:
        raise FinvaultError(
            f"{len(procs)} process(es) have files open under {path}",
            "quit them (see busy) and run the command again",
            EXIT_BUSY,
            {"busy": _busy_report(procs)},
        )


def _mismatch(what: str, hint: str, diff: mf.ManifestDiff) -> FinvaultError:
    return FinvaultError(what, hint, EXIT_MISMATCH, {"diff": diff.summary()})


def _copy_into_image(deps: Deps, name: str, src: str, tmp: str) -> None:
    """Copy into an empty image, or refresh one marked as an unfinished copy; refuse anything else.

    Only the copy-in-progress marker makes an image disposable. An image with
    files and no marker may hold edits (a finished migration, an older version's,
    or one that was open at its real path), so it is never overwritten.
    """
    hint = f"rename it aside and run finvault init {name} for a fresh one"
    try:
        unfinished = mf.copy_in_progress(tmp)
        if not unfinished and mf.has_migration(tmp):
            raise FinvaultError("this image already holds a migrated copy", hint)
        if not unfinished and set(os.listdir(tmp)) - mf.VOLUME_ENTRIES:
            raise FinvaultError("this image already holds files that finvault didn't mark as an unfinished copy", hint)
        if not unfinished:
            mf.mark_copy_in_progress(tmp)
    except OSError as exc:
        raise FinvaultError(f"cannot check the image for {name} ({exc.strerror})", hint) from exc
    if unfinished:
        deps.warn(f"{name}: unfinished earlier migration, refreshing the copy and removing stale files from the image")
        deps.platform.rsync(src, tmp, name, delete=True)
    else:
        deps.platform.rsync(src, tmp, name)


def _check_handoff(src: str, plain: str, expected: mf.Manifest, stats: mf.FileStats) -> None:
    """Both copies must still match the first list and each other at handoff."""
    hint = f"keep both copies, compare {plain} with the image at {src} and follow Rollback in the README"
    try:
        image_stats: mf.FileStats = {}
        live = mf.build_manifest(src, volume_root=True, stats=image_stats)
        original = mf.build_manifest(plain)
        source_diff = mf.compare(expected, original)
        # If the original changed, use the first list to distinguish an
        # independent edit in the image from the change in .plain.
        image_diff = mf.compare(original if source_diff.ok() else expected, live)
        if image_diff.ok():
            image_diff = mf.changes_since(src, image_stats)
        if source_diff.ok():
            source_diff = mf.changes_since(plain, stats)
    except (OSError, FinvaultError) as exc:
        raise FinvaultError(f"could not recheck both copies ({exc})", hint, EXIT_MISMATCH) from exc
    if not source_diff.ok() and not image_diff.ok():
        both = mf.ManifestDiff(
            missing=sorted(set(source_diff.missing + image_diff.missing)),
            changed=sorted(set(source_diff.changed + image_diff.changed)),
            added=sorted(set(source_diff.added + image_diff.added)),
        )
        raise _mismatch("both copies changed, either could have newer files", hint, both)
    if not source_diff.ok():
        raise _mismatch(f"{plain} changed during migration and is newer than the image", hint, source_diff)
    if not image_diff.ok():
        raise _mismatch(f"the image at {src} changed and may have newer files than {plain}", hint, image_diff)


@_exclusive
def migrate(cfg: Config, deps: Deps, name: str) -> Outcome:
    folder = cfg.folder(name)
    src = folder.path
    plain = src + ".plain"
    image = cfg.image_path(folder)
    check_state(cfg)
    if not os.path.isdir(image):
        raise FinvaultError(f"no image for {name}", f"run finvault init {name} first")
    if name in attached_by_folder(cfg, deps):
        raise FinvaultError(f"the image for {name} is unlocked", "run finvault lock first; migrate only runs once")
    if os.path.islink(src) or not os.path.isdir(src):
        raise FinvaultError(f"{src} is not a folder", "check the path in the config")
    if os.path.ismount(src):
        raise FinvaultError(f"{src} is already a mountpoint", "it looks migrated already")
    if os.path.lexists(plain):
        raise FinvaultError(f"{plain} already exists", "migrate stopped earlier; see the rollback steps in the README")
    if os.path.lexists(os.path.join(src, mf.MANIFEST_DIR)):
        raise FinvaultError(f"{src} contains {mf.MANIFEST_DIR}", "that name is reserved for finvault's checksum list")
    for reserved in _manifest_excludes(cfg, folder):
        if os.path.lexists(os.path.join(src, reserved)):
            raise FinvaultError(
                f"{src} contains {reserved}, the sweep archive_subdir",
                "rename that entry, or set a different [sweep] archive_subdir in the config",
            )
    _require_idle(deps, src, recursive=True)
    pw = deps.ask_passphrase()
    if not deps.platform.check_passphrase(image, pw):
        raise FinvaultError(f"wrong passphrase for {image}", "type the passphrase this vault's images use")

    # 1. checksum list of the source
    stats: mf.FileStats = {}
    expected = mf.build_manifest(src, stats=stats)
    mf.refuse_uncopyable(src, stats, "migrate")
    mf.refuse_hard_links(stats)

    # 2-3. copy into the image at a temporary path and check the copy
    ensure_state(cfg)
    tmp = tempfile.mkdtemp(prefix=f"{name}-", dir=cfg.mnt_dir)
    try:
        deps.platform.attach(image, tmp, pw)
        mounted = {
            att.image_path
            for att in deps.platform.attached_images()
            if any(same_path(mp, tmp) for mp in att.mount_points)
        }
        if mounted != {os.path.realpath(image)} or not deps.platform.is_mount(tmp):
            raise FinvaultError(
                f"cannot confirm that {image} is mounted at {tmp}",
                "check the mounted images in Disk Utility, then run migrate again",
            )
        _copy_into_image(deps, name, src, tmp)
        mf.restore_times(src, tmp, expected, stats)
        diff = mf.compare(expected, mf.build_manifest(tmp, volume_root=True))
        if not diff.ok():
            raise _mismatch(
                f"the copy of {name} does not match the original",
                "the original is untouched; check the differences and run migrate again",
                diff,
            )
        # Catch edits and renames while this is still a disposable temporary
        # copy: a retry then refreshes it without touching a live image.
        diff = mf.changes_since(src, stats)
        if not diff.ok():
            raise _mismatch(
                f"{src} changed during the copy",
                "stop programs writing there and run finvault migrate again",
                diff,
            )
        # Last chance to refuse while the copy is still disposable: a busy
        # refusal here leaves the mark, so the retry can refresh the copy.
        _require_idle(deps, src, recursive=True)
        # Clear the mark before the image can ever be mounted at its real path,
        # so no failure from here on can leave a live image marked disposable.
        mf.clear_copy_in_progress(tmp)
    except OSError as exc:
        raise FinvaultError(
            f"could not finish the temporary copy of {name} ({exc})",
            "keep the original, check free space and permissions and run finvault migrate again",
        ) from exc
    finally:
        _detach_image(cfg, deps, image)
        try:
            os.rmdir(tmp)
        except FileNotFoundError:
            pass  # The temporary mountpoint already disappeared.
        except OSError as exc:
            raise FinvaultError(
                f"cannot remove the temporary mountpoint {tmp}: {exc.strerror or exc}",
                "check the mount in Disk Utility and preserve any files there before retrying migrate",
            ) from None

    # 4. Rename before the last source walk so programs opening the old
    # path can no longer change the original behind that walk.
    _require_idle(deps, src, recursive=True)
    src_mode = stat.S_IMODE(os.stat(src).st_mode)
    os.rename(src, plain)
    # The rename itself updates the folder's ctime.
    stats["."] = os.lstat(plain)
    hint = f"keep {plain} and the image, check finvault status and see README: Rollback"
    try:
        os.mkdir(src, LOCKED_MODE)
        if macattrs.entry_count(src):
            raise FinvaultError(f"{src} holds files written after the rename", f"move them aside, then {hint}")
    except OSError as exc:
        raise FinvaultError(f"could not prepare {src} after the rename ({exc})", hint) from exc
    try:
        deps.platform.attach(image, src, pw)
    except (FinvaultError, OSError) as exc:
        try:
            os.rmdir(src)
            os.rename(plain, src)
        except OSError as rollback:
            raise FinvaultError(f"could not restore {src} after attach failed ({rollback})", hint) from exc
        raise FinvaultError(
            f"could not attach {image} ({exc})",
            f"the original is back at {src}. Check finvault status, rename the closed image aside, "
            f"then run finvault init {name} and finvault migrate {name}",
        ) from exc
    if not is_unlocked_at_path(folder, attached_by_folder(cfg, deps).get(name)):
        raise FinvaultError(f"the image for {name} did not mount at {src}", hint)
    try:
        os.chmod(src, src_mode)
        mf.save_manifest(src, expected)
    except OSError as exc:
        raise FinvaultError(
            f"could not save the checksum list for {name} ({exc})",
            f"keep {plain} and the image, check permissions and free space, then see Rollback in the README",
        ) from exc
    _check_handoff(src, plain, expected, stats)
    try:
        mf.mark_migration_complete(src)
    except OSError as exc:
        raise FinvaultError(
            f"could not mark the migration of {name} complete ({exc})",
            f"keep {plain} and the image, check permissions and free space, then see Rollback in the README",
        ) from exc
    return Outcome(
        {
            "name": name,
            "path": src,
            "plain_copy": plain,
            "files": expected.file_count(),
            "image": image,
            "next": "check your programs work, then run finvault archive",
        }
    )


# ---------------------------------------------------------------- archive


@_exclusive
def archive(cfg: Config, deps: Deps) -> Outcome:
    check_state(cfg)
    plains = [(f, f.path + ".plain") for f in cfg.folders if os.path.isdir(f.path + ".plain")]
    if not plains:
        raise FinvaultError("no .plain folders to archive", "run finvault migrate first")
    names = [os.path.basename(p) for _f, p in plains]
    clash = sorted({n for n in names if names.count(n) > 1})
    if clash:
        raise FinvaultError(
            f"the archive can't hold folders that share a name: {', '.join(clash)}",
            "archive each of these .plain folders separately by hand and verify each encrypted copy. "
            "Renaming just a .plain folder makes finvault skip it",
        )
    ensure_state(cfg)
    out = os.path.join(cfg.archive_dir, f"plain-{deps.now().strftime('%Y%m%d-%H%M%S')}.dmg")
    if os.path.lexists(out):
        raise FinvaultError(f"{out} already exists", "wait a second and run archive again")
    pw = _vault_passphrase(cfg, deps)
    hint = "keep the .plain folders, stop programs writing to them and run finvault archive again"
    stats: dict[str, mf.FileStats] = {p: {} for _f, p in plains}
    expected = {os.path.basename(p): mf.build_manifest(p, stats=stats[p]) for _f, p in plains}
    for path, entries in stats.items():
        mf.refuse_uncopyable(path, entries, "archive")
    deps.platform.create_archive(out, [p for _f, p in plains], "finvault-archive", pw)
    os.chmod(out, 0o600)
    tmp = tempfile.mkdtemp(prefix="archive-", dir=cfg.mnt_dir)
    try:
        deps.platform.attach(out, tmp, pw, readonly=True)
        for base, want in expected.items():
            # hdiutil puts a lone -srcfolder's contents at the volume root, and
            # several -srcfolder entries each in their own top-level folder.
            if len(expected) == 1:
                got = mf.build_manifest(tmp, volume_root=True)
            else:
                got = mf.build_manifest(os.path.join(tmp, base))
            # A read-only hdiutil -srcfolder archive can lose creation dates.
            diff = mf.compare(want, got, check_birthtime=False)
            if not diff.ok():
                raise _mismatch(f"archive copy of {base} does not match", hint, diff)
    finally:
        _detach_image(cfg, deps, out)
        os.rmdir(tmp)
    for _f, path in plains:
        try:
            diff = mf.compare(expected[os.path.basename(path)], mf.build_manifest(path))
        except (OSError, FinvaultError) as exc:
            raise FinvaultError(f"could not recheck {path} ({exc})", hint, EXIT_MISMATCH) from exc
        if not diff.ok():
            raise _mismatch(f"{path} changed and is newer than the archive", hint, diff)
    # Revisit early files even if they changed during a later folder's hash.
    for path, before in stats.items():
        try:
            diff = mf.changes_since(path, before)
        except OSError as exc:
            raise FinvaultError(f"could not recheck {path} ({exc})", hint, EXIT_MISMATCH) from exc
        if not diff.ok():
            raise _mismatch(f"{path} changed and may be newer than the archive", hint, diff)
    return Outcome(
        {
            "archive": out,
            "folders": [f.name for f, _p in plains],
            "files": sum(m.file_count() for m in expected.values()),
            "next": "delete these .plain folders once you are sure: " + ", ".join(repr(p) for _f, p in plains),
        }
    )


# ----------------------------------------------------------------- unlock


def _prepare_mountpoint(path: str) -> None:
    """Only the mounted image may be writable at this path."""
    if not os.path.lexists(path):
        os.mkdir(path, LOCKED_MODE)
    elif _mode(path) != LOCKED_MODE:
        os.chmod(path, LOCKED_MODE, follow_symlinks=False)


def _outside_warning(path: str, count: int) -> str:
    written = "1 file was" if count == 1 else f"{count} files were"
    recovery = "Move them aside, unlock, then move them into the folder."
    if not os.path.lexists(path + ".plain"):
        recovery = "If this is the original folder, migrate it first. Otherwise move the files aside before unlocking."
    return (
        f"{written} written into {path} while its image wasn't mounted. "
        f"These files are outside the vault and block unlock. {recovery}"
    )


def _relock_closed(path: str, warn: Callable[[str], None]) -> None:
    """Close a prepared mountpoint and check for late writes without reopening it."""
    try:
        if os.path.islink(path) or not os.path.isdir(path) or os.path.ismount(path):
            return
        if _mode(path) == LOCKED_MODE:
            count = macattrs.entry_count(path)
        else:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                # Stop new writes before counting, using the same directory for both.
                try:
                    os.fchmod(fd, LOCKED_MODE)
                except OSError as exc:
                    warn(f"couldn't set {path} back to mode 000 ({exc.strerror or exc}); run finvault lock")
                count = len(os.listdir(fd))
            finally:
                os.close(fd)
    except OSError as exc:
        warn(f"couldn't secure and check {path} ({exc.strerror or exc}); check for files and run finvault lock")
        return
    if count:
        warn(_outside_warning(path, count))


def _files_at_closed_path(folder: Folder) -> str:
    if not os.path.lexists(folder.path + ".plain"):
        return (
            f"{folder.path} holds files and isn't migrated: if you rolled it back, remove it from the config "
            f"(README: Rollback); otherwise run finvault migrate {folder.name}"
        )
    return f"{folder.path} holds files outside the vault. Move them aside, unlock, then move them into the folder"


def _unlock_folder(cfg: Config, deps: Deps, folder: Folder, pw: str) -> str | None:
    """Leave an unmigrated folder alone. Relock a prepared one on any failure, including Ctrl-C."""
    path = folder.path
    if os.path.lexists(path):
        if os.path.islink(path) or not os.path.isdir(path):
            return f"{path} is not a folder; check the path in the config"
        if os.path.ismount(path):
            return f"{path} is already a mountpoint; unmount it first"
        if macattrs.entry_count(path):
            return _files_at_closed_path(folder)
    elif not os.path.isdir(os.path.dirname(path)):
        return f"parent folder {os.path.dirname(path)} is missing; create it first"

    attached = False
    try:
        _prepare_mountpoint(path)
        if macattrs.entry_count(path):
            return _files_at_closed_path(folder)
        deps.platform.attach(cfg.image_path(folder), path, pw)
        attached = True
        return None
    finally:
        if not attached:
            _relock_closed(path, deps.warn)


def _is_unfinished_copy(path: str) -> bool:
    try:
        return mf.copy_in_progress(path)
    except FinvaultError:
        return False  # a broken metadata folder is never treated as disposable


def _close_unfinished_copy(cfg: Config, deps: Deps, folder: Folder) -> str:
    """An image still marked as a disposable migrate copy must never be live with the mark.

    Clear the mark first (the image is protected from then on, since it was
    open at its real path), then close it again and say how to start over.
    """
    hint = (
        f"the image holds an unfinished migrate copy and is now kept as is; "
        f"rename it aside and run finvault init {folder.name}, then finvault migrate {folder.name}"
    )
    try:
        mf.clear_copy_in_progress(folder.path)
    except OSError as exc:
        hint += f" (could not clear its unfinished mark: {exc.strerror or exc}; don't run migrate on it)"
    try:
        _detach_image(cfg, deps, cfg.image_path(folder))
    except FinvaultError as exc:
        return f"{hint}; closing it failed ({exc.message}), run finvault lock"
    _relock_closed(folder.path, deps.warn)
    return hint


@_exclusive
def unlock(cfg: Config, deps: Deps) -> Outcome:
    check_state(cfg)
    att = attached_by_folder(cfg, deps)
    already: list[str] = []
    skipped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    todo: list[Folder] = []
    for f in cfg.folders:
        if not os.path.isdir(cfg.image_path(f)):
            skipped.append({"name": f.name, "reason": "no image yet (run finvault init)"})
        elif f.name in att:
            if is_unlocked_at_path(f, att[f.name]):
                already.append(f.name)
            else:
                where = ", ".join(att[f.name].mount_points) or "no mountpoint"
                failed.append({"name": f.name, "reason": f"unlocked elsewhere ({where}); run finvault lock"})
        else:
            todo.append(f)
    unlocked: list[str] = []
    if todo:
        pw = _checked_passphrase(deps, cfg.image_path(todo[0]))
        for f in todo:
            try:
                problem = _unlock_folder(cfg, deps, f, pw)
            except OSError as exc:
                problem = f"can't prepare {f.path} ({exc.strerror or exc}); check the folder permissions and try again"
            except FinvaultError as exc:
                problem = f"{f.path}: {exc}"
            if problem:
                failed.append({"name": f.name, "reason": problem})
            else:
                unlocked.append(f.name)
    if unlocked:
        now_att = attached_by_folder(cfg, deps)
        for name in list(unlocked):
            f = cfg.folder(name)
            if not is_unlocked_at_path(f, now_att.get(name)):
                unlocked.remove(name)
                _relock_closed(f.path, deps.warn)
                reason = "hdiutil reported success but the image is not at its path; check finvault status and retry"
                failed.append({"name": name, "reason": reason})
            elif _is_unfinished_copy(f.path):
                unlocked.remove(name)
                failed.append({"name": name, "reason": _close_unfinished_copy(cfg, deps, f)})
            elif not os.path.exists(mf.manifest_path(f.path)):
                deps.warn(f"{name}: no checksum list inside the image; was it filled by finvault migrate?")
    data: dict[str, object] = {"unlocked": unlocked, "already_unlocked": already, "skipped": skipped, "failed": failed}
    return Outcome(data, EXIT_FAILURE if failed else EXIT_OK)


# ------------------------------------------------------------------- lock


def _settled_after_detach(cfg: Config, deps: Deps, closed: list[str]) -> tuple[dict[str, Attached], set[str]]:
    """Attached images once the ones just closed have left ``hdiutil info``.

    The list can lag a detach for a moment; a folder still on it is never set to
    mode 000, so wait (up to ``DETACH_SETTLE_SEC``) rather than skip it.
    """
    waited = 0.0
    while True:
        attached = deps.platform.attached_images()
        att = _lock_images(cfg, attached)
        if not any(name in att for name in closed) or waited >= DETACH_SETTLE_SEC:
            # Exclude every live mount from the leftover check, even another vault's.
            return att, {mp for image in attached for mp in image.mount_points}
        deps.sleep(DETACH_POLL_SEC)
        waited += DETACH_POLL_SEC


def _not_mode_000(
    cfg: Config,
    deps: Deps,
    att: dict[str, Attached],
    closed: list[str],
    relocked: list[str],
    *,
    files: dict[str, int],
) -> list[str]:
    """Warn about any attached image or closed folder not left as a mode-000 directory.

    Check all three cases:
    - every attached image, including one that appeared while closing another;
    - every folder detached in this run (``closed``) that relocking did not set to 000,
      whatever is at its path or however long ``hdiutil info`` keeps listing it;
    - every closed folder whose path holds anything but a mode-000 directory
      (a plain file, a symlink, a folder with another mode). A missing path is fine:
      unlock recreates it.
    """
    bad = set(att) | {n for n in closed if n not in relocked}
    for f in cfg.folders:
        if f.name in att or not os.path.isdir(cfg.image_path(f)) or not os.path.lexists(f.path):
            continue
        if os.path.islink(f.path) or not os.path.isdir(f.path) or _mode(f.path) != LOCKED_MODE:
            bad.add(f.name)
        elif f.path in files:
            # Already mode 000 but nonempty. Report these under files_outside.
            bad.discard(f.name)
    names = [f.name for f in cfg.folders if f.name in bad]
    if names:
        hint = "check finvault status and the folder paths" if files else "run finvault lock again"
        deps.warn(f"{', '.join(names)} still attached or not set to mode 000; {hint}")
    return names


def _has_source_files(path: str) -> bool:
    """Check a closed source without opening up a protected mountpoint."""
    try:
        info = os.lstat(path)
        return stat.S_ISDIR(info.st_mode) and _entry_count(path) > 0
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise FinvaultError(f"can't inspect {path}: {exc}", "restore access and run finvault lock again") from exc


def _migration_step(cfg: Config, folder: Folder) -> str | None:
    """The next step for a source whose image is closed or missing."""
    name = folder.name
    if not os.path.isdir(cfg.image_path(folder)):
        return f"run finvault init {name} and finvault migrate {name}, then finvault lock"
    if _has_source_files(folder.path):
        if os.path.lexists(folder.path + ".plain"):
            return "Move these files aside, unlock, then move them into the folder and run finvault lock"
        return (
            f"if this is the original folder, run finvault migrate {name}, then finvault lock. "
            "If already migrated, move the files aside before unlocking (README: Daily routine)"
        )
    return None


def _not_in_vault(cfg: Config, att: dict[str, Attached]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for folder in cfg.folders:
        if folder.name in att:
            continue
        try:
            os.lstat(folder.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise FinvaultError(
                f"can't inspect {folder.path}: {exc}", "restore access and run finvault lock again"
            ) from exc
        step = _migration_step(cfg, folder)
        if step:
            out.append({"name": folder.name, "path": folder.path, "next": step})
    return out


def _sweep_hint(cfg: Config) -> str:
    """An initialized archive with plain files still needs migration before unlock can work."""
    assert cfg.sweep is not None
    archive = cfg.folder(cfg.sweep.archive_folder)
    return _migration_step(cfg, archive) or "unlock, then lock to sweep them"


def _mnt_leftovers(cfg: Config, mounted: set[str]) -> list[str]:
    """Never descend into, remove or change an unexpected entry, even an empty folder."""
    root = os.path.join(os.path.realpath(cfg.state_dir), "mnt")
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode):
            return [root]
        return [os.path.join(root, n) for n in sorted(os.listdir(root)) if os.path.join(root, n) not in mounted]
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise FinvaultError(f"can't inspect {root}: {exc}", "restore access and run finvault lock again") from exc


def _entry_count(path: str) -> int:
    try:
        return macattrs.entry_count(path)
    except OSError as exc:
        raise FinvaultError(f"could not check {path} ({exc})", "check the folder permissions and try again") from exc


def _seal_if_empty(path: str) -> int:
    """Return the entry count, including any writes that raced the chmod."""
    count = _entry_count(path)
    if not count and _mode(path) != LOCKED_MODE:
        os.chmod(path, LOCKED_MODE, follow_symlinks=False)
        count = _entry_count(path)
    return count


def _relock_mountpoints(cfg: Config, deps: Deps, att: dict[str, Attached]) -> tuple[list[str], dict[str, int]]:
    """Set each closed vault folder to mode 000. Never touches a folder with files, or follows a symlink."""
    done: list[str] = []
    files: dict[str, int] = {}
    for f in cfg.folders:
        if f.name in att or not os.path.isdir(cfg.image_path(f)) or not os.path.isdir(f.path):
            continue
        if os.path.islink(f.path):
            # chmod would change the link's target; _not_mode_000 reports it instead.
            continue
        try:
            count = _seal_if_empty(f.path)
        except OSError as exc:
            deps.warn(f"could not secure {f.path} ({exc}); check permissions and run finvault lock")
            continue
        if count:
            files[f.path] = count
            deps.warn(_outside_warning(f.path, count))
        else:
            done.append(f.name)
    return done, files


def _open_in_vault(deps: Deps, att: dict[str, Attached]) -> list[Process]:
    seen: dict[int, Process] = {}
    for a in att.values():
        for mp in a.mount_points:
            for p in deps.platform.open_files(mp):
                if p.pid in seen:
                    seen[p.pid].files.extend(p.files)
                else:
                    seen[p.pid] = p
    return sorted(seen.values(), key=lambda p: p.pid)


def _require_backups_released(folder: str, deps: Deps) -> None:
    """An open writer could keep writing to a backup after its last name is removed."""
    holders = [p for p in deps.platform.open_files(folder, recursive=True) if p.pid != os.getpid()]
    if holders:
        raise FinvaultError(
            f"{len(holders)} process(es) have backups open in {folder}",
            "quit them (see busy) and run the command again",
            EXIT_BUSY,
            {"busy": _busy_report(holders)},
        )


def _history_holders(cfg: Config, deps: Deps) -> list[Process]:
    """Processes other than finvault that have the shared history file open."""
    assert cfg.sweep is not None
    if not os.path.lexists(cfg.sweep.history):
        return []
    return [p for p in deps.platform.open_files(cfg.sweep.history) if p.pid != os.getpid()]


def _require_history_released(cfg: Config, deps: Deps) -> None:
    """Refuse to rewrite history while a process holds it open.

    The rewrite renames a new file over the old one; a process that already has
    the old file open would keep appending to it, and those lines would be lost.
    """
    assert cfg.sweep is not None
    holders = _history_holders(cfg, deps)
    for _ in range(HOLDER_CHECKS - 1):
        if not holders:
            break
        # An append that opens and closes the file is caught now and then; only
        # a process still holding it a moment later blocks the rewrite.
        deps.sleep(HOLDER_RECHECK_SEC)
        holders = _history_holders(cfg, deps)
    if holders:
        raise FinvaultError(
            f"{len(holders)} process(es) keep {cfg.sweep.history} open; rewriting it now would lose what they "
            "write next",
            "quit them (see busy), or use lock --skip-sweep, then unlock, then lock to sweep",
            EXIT_BUSY,
            {"busy": _busy_report(holders)},
        )


def _run_sweep(cfg: Config, deps: Deps, *, command: str) -> tuple[dict[str, object], sw.SweepPlan]:
    """Sweep, then plan again until nothing is left, so a late write or an
    interrupted earlier sweep cannot leave traces behind.

    Returns the report and the final plan, whose session ids and paste hashes
    feed the check after the images close (the projects folders and the archive
    can't be read then).
    """
    assert cfg.sweep is not None
    archive_dir = cfg.sweep_archive_dir()
    assert archive_dir is not None
    vault_root = cfg.folder(cfg.sweep.archive_folder).path
    progress = sw.SweepProgress()
    projects: set[str] = set()
    warned: set[str] = set()
    for attempt in range(1, SWEEP_ATTEMPTS + 2):
        try:
            plan = sw.plan_sweep(cfg.sweep, cfg.vault_paths(), archive_dir, process_table=deps.platform.process_parents)
            for warning in plan.warnings:
                if warning not in warned:
                    deps.warn(warning)
                    warned.add(warning)
            if not plan.is_complete():
                raise FinvaultError(
                    "the sweep can't check everything it must move; nothing was closed",
                    "fix the problems (unlock every folder first), or use lock --skip-sweep, then unlock, then lock",
                    details={"problems": list(plan.problems)},
                )
            if plan.is_empty():
                plan.paths.projects.update(projects)
                return progress.report(), plan
            if attempt > SWEEP_ATTEMPTS:
                break
            for sid in plan.file_history:
                _require_backups_released(os.path.join(cfg.sweep.file_history, sid), deps)
            for folder, names in ((cfg.sweep.caches_dir, plan.mcp_logs), (cfg.sweep.session_env, plan.session_env)):
                for name in names:
                    _require_idle(deps, os.path.join(folder, name), recursive=True)
            for name, record in plan.session_records.items():
                for filename in (name, *record.keys):
                    _require_idle(deps, os.path.join(cfg.sweep.sessions_dir, filename), recursive=False)
            if plan.vaulted:
                _require_history_released(cfg, deps)
            try:
                sw.apply_sweep(plan, cfg.sweep, archive_dir, vault_root, cfg.vault_paths(), progress=progress)
            finally:
                # History may already have moved before a paste or backup forced a retry.
                projects.update(plan.paths.projects)
        except ConcurrentChangeError as exc:
            if isinstance(exc, sw.ChangeAfterCopy):
                progress.counts["copies_retained"] += 1
            if attempt >= SWEEP_ATTEMPTS:
                if progress.counts.total() or progress.backup_files or progress.session_files:
                    partial = progress.report()
                    if progress.backup_files:
                        partial["file_history_files"] = progress.backup_files
                    if progress.session_files:
                        partial["session_data_files"] = progress.session_files
                    raise ConcurrentChangeError(exc.path, swept=partial, command=command) from exc
                raise ConcurrentChangeError(exc.path, unchanged=True) from exc
            deps.sleep(SWEEP_RETRY_SEC)
    raise FinvaultError(
        f"vault traces kept appearing after {SWEEP_ATTEMPTS} sweep passes; nothing was closed",
        "a Claude Code session is still writing about the vault; close it (finvault status), then lock again",
    )


def _require_archive_unlocked(cfg: Config, att: dict[str, Attached], *, locking: bool = False) -> None:
    assert cfg.sweep is not None
    folder = cfg.folder(cfg.sweep.archive_folder)
    if not is_unlocked_at_path(folder, att.get(folder.name)):
        hint = _migration_step(cfg, folder) if folder.name not in att else None
        raise FinvaultError(
            f"the sweep archive lives in {folder.name}, which is not unlocked",
            hint or "run finvault unlock first (or use lock --skip-sweep, then unlock, then lock)",
            details={"not_in_vault": _not_in_vault(cfg, att)} if locking else None,
        )


# Values are identifiers or paths only. Never persist a plan, history lines or file contents.
PendingSweep = dict[str, set[str]]
_PENDING_NAMES = frozenset(
    {"paste_files", "file_history_folders", "mcp_log_folders", "session_env_folders", "session_records"}
)
_PENDING_KEYS = frozenset(
    {
        *_PENDING_NAMES,
        "history",
        "projects",
        "scratch_folders",
        "leftover_temps",
        "unreadable",
        "unverified",
    }
)


def _load_pending(cfg: Config) -> PendingSweep:
    path = os.path.join(cfg.state_dir, PENDING_SWEEP)
    hint = "check the pending sweep file, then unlock and lock again"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FinvaultError(f"{path} is not a regular file", hint)
            data = as_dict(json.load(fh))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise FinvaultError(f"cannot read {path}: {exc}", hint) from None
    version = data.pop("schema_version", None) if data else None
    if data is None or type(version) is not int or version != PENDING_SCHEMA_VERSION:
        raise FinvaultError(f"{path} has an unknown format", "check the file or update finvault")
    pending: PendingSweep = {}
    for key, value in data.items():
        names = as_list(value)
        if key not in _PENDING_KEYS or not names:
            raise FinvaultError(f"invalid pending sweep list in {path}", hint)
        for name in names:
            if not isinstance(name, str) or not name or "\x00" in name:
                raise FinvaultError(f"invalid pending sweep name in {path}", hint)
            if key in _PENDING_NAMES:
                if "/" in name or name in (".", ".."):
                    raise FinvaultError(f"invalid pending sweep name in {path}", hint)
            elif not os.path.isabs(name):
                raise FinvaultError(f"invalid pending sweep path in {path}", hint)
            pending.setdefault(key, set()).add(name)
    if not pending:
        raise FinvaultError(f"empty pending sweep file at {path}", hint)
    return pending


def _save_pending(cfg: Config, pending: PendingSweep) -> None:
    path = os.path.join(cfg.state_dir, PENDING_SWEEP)
    try:
        if pending:
            if not os.path.exists(_marker_path(cfg)):
                ensure_state(cfg)
            data = {"schema_version": PENDING_SCHEMA_VERSION, **{k: sorted(v) for k, v in pending.items()}}
            tmp = write_temp_beside(path, (json.dumps(data) + "\n").encode(), 0o600)
            try:
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        else:
            os.unlink(path)
        fsync_dir(cfg.state_dir)
    except OSError as exc:
        raise FinvaultError(
            f"cannot update {path}: {exc}", "check free space and permissions, then unlock and lock again"
        ) from exc


def _check_traces(
    cfg: Config,
    deps: Deps,
    pending: PendingSweep,
    plan: sw.SweepPlan | None,
    check: sw.SessionCheck,
) -> dict[str, object]:
    """A closed image hides the archive's hashes and the projects' session ids."""
    assert cfg.sweep is not None
    sessions = pending.get("file_history_folders", set())
    pastes = pending.get("paste_files", set())
    projects = pending.get("projects", set())
    # Recheck unresolved names. A transcript for another project may have
    # appeared since the last lock. Saved names never authorize a move.
    check.environments -= pending.get("session_env_folders", set())
    check.records -= pending.get("session_records", set())
    if plan is None:
        check.pending_logs = pending.get("mcp_log_folders", set())
    else:
        check.backups -= sessions
        sessions = plan.session_ids
        pastes = pastes | plan.paste_hashes
    left = sw.traces_left(
        cfg.sweep,
        cfg.vault_paths(),
        sessions,
        pastes,
        before_close=plan.paths if plan is not None else None,
        check=check,
        pending_projects=projects,
        process_table=deps.platform.process_parents,
    )
    if plan is None:
        # Restoring access to a cache doesn't recover the identifiers hidden
        # in the closed archive and projects. It still needs an unlocked pass.
        unverified = pending.get("unverified", set()) | pending.get("unreadable", set())
        if unverified:
            left["unverified"] = sorted(unverified)
    # A changed glob must not hide a path previously identified as a trace.
    for key in ("scratch_folders", "leftover_temps"):
        remaining = {p for p in pending.get(key, set()) if os.path.lexists(p)}
        if remaining:
            left[key] = sorted(remaining | {str(p) for p in as_list(left.get(key)) or []})
    if projects:
        pending["projects"] = projects
    if left:
        if check.incomplete:
            # Store checks may fail after detach. A closed retry lacks the
            # transcripts needed to verify them even if access returns.
            pending.setdefault("unverified", set()).add(cfg.folder(cfg.sweep.archive_folder).path)
        # A damaged line is reported under problems. Persist only the history path.
        if "history_lines" in left or check.damaged_history:
            pending.setdefault("history", set()).add(cfg.sweep.history)
        for key, value in left.items():
            if key in _PENDING_KEYS:
                pending.setdefault(key, set()).update(str(n) for n in as_list(value) or [])
        if pending or plan is not None:
            _save_pending(cfg, pending)
    return left


def _interrupted_lock(cfg: Config, deps: Deps, before: dict[str, Attached], detached: list[str]) -> Outcome:
    """Ctrl-C can arrive after a detach succeeded but before Python recorded it."""
    try:
        # Let hdiutil's listing catch up for the interrupted detach, too.
        missing_mounts = [
            f.name
            for f in cfg.folders
            if f.name not in detached
            and is_unlocked_at_path(f, before.get(f.name))
            and not deps.platform.is_mount(f.path)
        ]
        after, mounted = _settled_after_detach(cfg, deps, detached + missing_mounts)
    except (FinvaultError, OSError) as exc:
        deps.warn(f"couldn't confirm which images closed ({exc}). Check finvault status and run finvault lock again")
        after = {name: image for name, image in before.items() if name not in detached}
        mounted = {mp for image in after.values() for mp in image.mount_points}
    closed = [name for name in before if name not in after]
    data: dict[str, object] = {"interrupted": True, "closed": closed, "still_open": list(after)}
    unprotected: list[str] = []
    files: dict[str, int] = {}
    for f in cfg.folders:
        # A temporary migration mount may have left the original files at f.path.
        if f.name not in closed or not is_unlocked_at_path(f, before[f.name]):
            continue
        try:
            if (
                os.path.realpath(f.path) in mounted
                or deps.platform.is_mount(f.path)
                or os.path.islink(f.path)
                or not os.path.isdir(f.path)
            ):
                unprotected.append(f.name)
                continue
            if count := _seal_if_empty(f.path):
                files[f.path] = count
                deps.warn(_outside_warning(f.path, count))
                if _mode(f.path) != LOCKED_MODE:
                    unprotected.append(f.name)
        except (OSError, FinvaultError) as exc:
            unprotected.append(f.name)
            deps.warn(f"couldn't secure {f.path} ({exc}). Check its permissions and run finvault lock again")
    if unprotected:
        data["not_mode_000"] = unprotected
    if files:
        data["files_outside"] = files
    return Outcome(data, EXIT_INTERRUPTED)


@_exclusive
def lock(cfg: Config, deps: Deps, *, force: bool = False, skip_sweep: bool = False) -> Outcome:
    check_state(cfg)
    check = sw.SessionCheck.capture(cfg.sweep) if cfg.sweep and not skip_sweep else None
    att = _lock_images(cfg, deps.platform.attached_images())
    attached_folders = {f.name: f for f in cfg.folders if f.name in att}

    killed: list[str] = []
    procs = _open_in_vault(deps, att)
    terms = _busy_terminals(deps, procs)
    to_kill = [b.terminal.address for b in terms or [] if not b.is_self]
    if procs and force and to_kill:
        for address in to_kill:
            deps.platform.hc_kill(address)
            killed.append(address)
        waited = 0.0
        while procs and waited < KILL_WAIT_SEC:
            deps.sleep(KILL_POLL_SEC)
            waited += KILL_POLL_SEC
            procs = _open_in_vault(deps, att)
        terms = _busy_terminals(deps, procs)
    if procs:
        hint = "quit them (busy, terminals) or use --force to end the listed hc terminals"
        if any(b.is_self for b in terms or []):
            hint = "this terminal itself works in the vault (self: true); cd out of the vault and run lock again"
        raise FinvaultError(
            f"{len(procs)} process(es) still have files open in the vault",
            hint,
            EXIT_BUSY,
            {"busy": _busy_report(procs), "terminals": _term_report(terms), "killed": killed},
        )

    sweep_report: dict[str, object] | None = None
    last_plan: sw.SweepPlan | None = None
    pending = _load_pending(cfg)
    guarded = pending
    if cfg.sweep is not None and attached_folders:
        misplaced = {f.path for f in attached_folders.values() if not is_unlocked_at_path(f, att[f.name])}
        if not skip_sweep and not misplaced:
            _require_archive_unlocked(cfg, att, locking=True)
            sweep_report, last_plan = _run_sweep(cfg, deps, command="lock")

        # Detach hides the archive and transcripts. Record the need for an
        # unlocked pass before the first detach, even if a later check raises.
        required = misplaced or {cfg.folder(cfg.sweep.archive_folder).path}
        guarded = {**pending, "unverified": pending.get("unverified", set()) | required}
        _save_pending(cfg, guarded)
        if last_plan is None:
            pending = guarded
            if skip_sweep:
                deps.warn("sweep skipped. Run finvault unlock, then lock to sweep and verify the shared files")
            else:
                deps.warn("sweep skipped because an image was mounted away from its configured folder")
    elif pending and cfg.sweep is None and not skip_sweep:
        raise FinvaultError("a sweep is still pending", "restore the [sweep] settings, then unlock and lock again")

    locked: list[str] = []
    failed: list[dict[str, object]] = []
    try:
        for name, image in att.items():
            if last_plan is not None and cfg.sweep is not None and name in attached_folders:
                sw.collect_project_sessions(cfg.sweep, (attached_folders[name].path,), last_plan)
                if not last_plan.is_complete():
                    failed.append({"name": name, "reason": "; ".join(last_plan.problems) + ". Unlock and lock again"})
                    continue
            try:
                _detach_image(cfg, deps, image.image_path)
                locked.append(name)
            except FinvaultError as exc:
                failed.append({"name": name, "reason": str(exc), "busy": exc.exit_code == EXIT_BUSY})
        att_after, mounted = _settled_after_detach(cfg, deps, locked)
        for name in att_after:
            if not any(item["name"] == name for item in failed):
                failed.append({"name": name, "reason": "image is still open. Run finvault lock again"})
        relocked, files = _relock_mountpoints(cfg, deps, att_after)
    except KeyboardInterrupt:
        interrupted = _interrupted_lock(cfg, deps, att, locked)
        if last_plan is not None and check is not None:
            # Preserve the pre-detach unverified marker even when saving late writes.
            try:
                late = _check_traces(cfg, deps, guarded, last_plan, check)
                if late:
                    interrupted.data["written_while_locking"] = late
            except (FinvaultError, OSError) as exc:
                deps.warn(f"couldn't check for late writes ({exc}). Unlock and lock again")
        return interrupted
    not_locked = _not_mode_000(cfg, deps, att_after, locked, relocked, files=files)
    unprotected = _not_in_vault(cfg, att_after)
    leftovers = _mnt_leftovers(cfg, mounted)
    data: dict[str, object] = {"locked": [n for n in locked if n not in att_after], "sweep": sweep_report}
    if att or failed:
        data["failed"] = failed
    if att:
        data.update(mode_000=relocked, killed=killed, terminals=_term_report(terms))
    else:
        data["already_locked"] = relocked
    if unprotected:
        data["not_in_vault"] = unprotected
    if leftovers:
        data["mnt_leftovers"] = leftovers
        deps.warn(f"inspect the entries under {cfg.mnt_dir} and move them somewhere safe, then run finvault lock again")
    if not_locked:
        data["not_mode_000"] = not_locked
    if files:
        data["files_outside"] = files
    left: dict[str, object] = {}
    outside = list(last_plan.paths.outside_projects.values()) if last_plan is not None else []
    if outside:
        data["traces_outside"] = {"problems": outside}
    if cfg.sweep is not None and check is not None:
        left = _check_traces(cfg, deps, pending, last_plan, check)
        if "unreadable" in left:
            deps.warn("check permissions on the unreadable paths, then unlock and lock again")
        if "history_lines" in left and "projects" in pending:
            deps.warn("restore the missing project aliases listed in pending-sweep.json, then unlock and lock again")
        if left and last_plan is None:
            data["traces_outside"] = left
            hint = "run finvault lock again" if cfg.sweep.archive_folder in att_after else _sweep_hint(cfg)
            if left.keys() == {"unverified"}:
                deps.warn(f"couldn't verify the shared files — {hint}")
            else:
                deps.warn(f"vault traces are outside the vault ({', '.join(sorted(left))}); {hint}")
        elif left:
            data["written_while_locking"] = left
            if "history_lines" in left:
                data["history_lines_written_while_locking"] = left["history_lines"]
            deps.warn(
                "vault traces were written while locking and are still outside the vault "
                f"({', '.join(sorted(left))}); close the session writing them, then unlock and lock again"
            )
    # Every remaining attachment is already in failed. A closed folder with
    # the wrong mode is an independent failure, even if another image is busy.
    code = EXIT_OK
    if left or outside or files or unprotected or leftovers or any(name not in att_after for name in not_locked):
        code = EXIT_FAILURE
    elif failed:
        code = EXIT_BUSY if all(item.get("busy") for item in failed) else EXIT_FAILURE
    if last_plan is not None and not left:
        # Verification finished. Keep any earlier pending list if another
        # check failed. When traces remain, _check_traces saved their names.
        _save_pending(cfg, {} if code == EXIT_OK else pending)
    return Outcome(data, code)


# ----------------------------------------------------------------- status


def status(cfg: Config, deps: Deps) -> Outcome:
    check_state(cfg)
    att = _lock_images(cfg, deps.platform.attached_images())
    folders: list[dict[str, object]] = []
    warnings: list[str] = []
    for name, image in att.items():
        if name.startswith("./"):
            warnings.append(f"{name} is still open at {', '.join(image.mount_points)}. Run finvault lock")
    for f in cfg.folders:
        a = att.get(f.name)
        mode = _mode(f.path)
        entry: dict[str, object] = {
            "name": f.name,
            "path": f.path,
            "image": os.path.isdir(cfg.image_path(f)),
            "unlocked": is_unlocked_at_path(f, a),
            "mountpoint_mode": None if mode is None else oct(mode),
            "plain_copy": os.path.isdir(f.path + ".plain"),
        }
        if a is not None:
            entry["busy_processes"] = len(_open_in_vault(deps, {f.name: a}))
            if not is_unlocked_at_path(f, a):
                warnings.append(
                    f"{f.name} is unlocked at {', '.join(a.mount_points)}, not at {f.path}. Run finvault lock"
                )
        elif entry["image"] and _has_source_files(f.path):
            if entry["plain_copy"]:
                warnings.append(f"{f.path} holds files while its image is closed")
            else:
                entry.update(migrated=False, next=f"finvault migrate {f.name}")
        folders.append(entry)
    pending: dict[str, object] | None = None
    history_holders: list[dict[str, object]] | None = None
    if cfg.sweep is not None:
        history_holders = _busy_report(_history_holders(cfg, deps))
        try:
            plan = _preview_sweep(cfg, deps, att)
            pending = plan.counts()
            warnings.extend(plan.warnings)
        except ConcurrentChangeError:
            pending = {"error": "history changed while reading; run status again"}
        archive = cfg.folder(cfg.sweep.archive_folder)
        if not is_unlocked_at_path(archive, att.get(archive.name)) and pending.get("history_lines"):
            warnings.append(f"vault history lines are waiting outside the vault; {_sweep_hint(cfg)}")
    data: dict[str, object] = {
        "folders": folders,
        "terminals": _term_report(_busy_terminals(deps, _open_in_vault(deps, att))),
        "sweep_pending": pending,
        "history_holders": history_holders,
        "warnings": warnings,
    }
    return Outcome(data)


# ----------------------------------------------------------------- verify


def verify(cfg: Config, deps: Deps) -> Outcome:
    check_state(cfg)
    att = attached_by_folder(cfg, deps)
    results: list[dict[str, object]] = []
    bad = False
    checked = 0
    for f in cfg.folders:
        if not is_unlocked_at_path(f, att.get(f.name)):
            results.append({"name": f.name, "result": "locked, not checked"})
            continue
        checked += 1
        excludes = _manifest_excludes(cfg, f)
        expected = mf.load_manifest(f.path).without(excludes)
        actual = mf.build_manifest(f.path, volume_root=True, exclude=excludes)
        diff = mf.compare(expected, actual)
        results.append({"name": f.name, "result": "ok" if diff.ok() else "differs", **diff.summary()})
        bad = bad or not diff.ok()
    if not checked:
        raise FinvaultError("no image is unlocked, so nothing can be verified", "run finvault unlock first")
    return Outcome({"images": results}, EXIT_MISMATCH if bad else EXIT_OK)


# ------------------------------------------------------------ sweep/restore


def _require_sweep(cfg: Config) -> None:
    if cfg.sweep is None:
        raise FinvaultError(f"{cfg.config_path} has no [sweep] section", "add one (see config.example.toml)")


def _preview_sweep(cfg: Config, deps: Deps, att: dict[str, Attached]) -> sw.SweepPlan:
    """A closed archive is intentionally inaccessible. Only check its index when unlocked."""
    assert cfg.sweep is not None
    folder = cfg.folder(cfg.sweep.archive_folder)
    archive = cfg.sweep_archive_dir() if is_unlocked_at_path(folder, att.get(folder.name)) else None
    protected = frozenset(
        f.path
        for f in cfg.folders
        if f.name not in att
        and os.path.isdir(cfg.image_path(f))
        and os.path.isdir(f.path)
        and not os.path.islink(f.path)
        and _mode(f.path) == LOCKED_MODE
        and not _has_source_files(f.path)
    )
    return sw.plan_sweep(
        cfg.sweep, cfg.vault_paths(), archive, process_table=deps.platform.process_parents, protected=protected
    )


def sweep(cfg: Config, deps: Deps, *, dry_run: bool) -> Outcome:
    with nullcontext() if dry_run else _command_lock(cfg):
        check_state(cfg)
        _require_sweep(cfg)
        assert cfg.sweep is not None
        if dry_run:
            plan = _preview_sweep(cfg, deps, attached_by_folder(cfg, deps))
            for warning in plan.warnings:
                deps.warn(warning)
            return Outcome({"dry_run": True, **plan.counts()})
        _require_archive_unlocked(cfg, attached_by_folder(cfg, deps))
        report, _plan = _run_sweep(cfg, deps, command="sweep")
        return Outcome({"dry_run": False, **report})


@_exclusive
def restore_history(cfg: Config, deps: Deps) -> Outcome:
    check_state(cfg)
    _require_sweep(cfg)
    assert cfg.sweep is not None
    _require_archive_unlocked(cfg, attached_by_folder(cfg, deps))
    archive_dir = cfg.sweep_archive_dir()
    assert archive_dir is not None
    _require_history_released(cfg, deps)
    return Outcome(sw.restore_history(cfg.sweep, archive_dir, cfg.folder(cfg.sweep.archive_folder).path))

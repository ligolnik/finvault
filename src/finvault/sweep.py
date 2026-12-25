"""Move a vault's traces out of Claude Code's shared files.

History parsing and file selection operate on sample data. Project path
comparisons also consult the filesystem, including while the images are open.
"""

from __future__ import annotations

import errno
import fnmatch
import json
import os
import re
import shutil
import signal
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache

from finvault.config import SweepSettings
from finvault.errors import ConcurrentChangeError, FinvaultError
from finvault.jsonutil import as_dict
from finvault.pathutil import (
    SweepRoot,
    append_fsync,
    ensure_dir_inside,
    fsync_dir,
    trim_partial_line,
    under_sweep_roots,
    write_temp_beside,
)

HASH_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
ARCHIVE_HISTORY = "history.jsonl"
ARCHIVE_FILE_HISTORY = "file-history"
ARCHIVE_PASTE_CACHE = "paste-cache"
# Late lines for other projects that could not go back into the shared history
# (a full main disk). restore-history merges them back.
ARCHIVE_OVERFLOW = "history-overflow.jsonl"
MOVE_PREFIX = ".finvault-move-"
DIR_MODE = 0o700
FILE_MODE = 0o600

# ---------------------------------------------------------------- pure layer


def split_lines(data: bytes) -> list[bytes]:
    """Split on b"\\n" only, keeping each line's ending (the last may lack one)."""
    if not data:
        return []
    parts = data.split(b"\n")
    lines = [p + b"\n" for p in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def ensure_newline(line: bytes) -> bytes:
    return line if line.endswith(b"\n") else line + b"\n"


def parse_line(line: bytes) -> dict[str, object] | None:
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return as_dict(obj)


def paste_hashes(line: bytes) -> set[str]:
    """The paste-cache hashes a history line refers to (only safe file-name hashes)."""
    obj = parse_line(line)
    if obj is None:
        return set()
    pasted = as_dict(obj.get("pastedContents"))
    if pasted is None:
        return set()
    found: set[str] = set()
    for value in pasted.values():
        entry = as_dict(value)
        if entry is not None:
            h = entry.get("contentHash")
            if isinstance(h, str) and HASH_RE.match(h):
                found.add(h)
    return found


def pastes_to_move(kept: list[bytes], vaulted: list[bytes]) -> set[str]:
    """Hashes referenced by vaulted lines and by no kept line.

    Pass the lines already in the vault's archive along with ``vaulted``, so a
    paste whose move failed after its history line was archived is found again.
    """
    in_vaulted: set[str] = set()
    for line in vaulted:
        in_vaulted |= paste_hashes(line)
    in_kept: set[str] = set()
    for line in kept:
        in_kept |= paste_hashes(line)
    return in_vaulted - in_kept


def session_ids_from_names(names: list[str]) -> set[str]:
    """Session ids from ``<sessionId>.jsonl`` file names in a projects folder."""
    ids: set[str] = set()
    for name in names:
        if name.endswith(".jsonl"):
            sid = name[: -len(".jsonl")]
            if SESSION_RE.match(sid):
                ids.add(sid)
    return ids


def file_history_to_move(names: list[str], session_ids: set[str]) -> list[str]:
    return sorted(n for n in names if n in session_ids)


def scratch_matches(names: list[str], patterns: tuple[str, ...]) -> list[str]:
    return sorted(n for n in names if any(fnmatch.fnmatchcase(n, p) for p in patterns))


def new_archive_lines(existing: list[bytes], vaulted: list[bytes]) -> list[bytes]:
    """Vaulted lines not already in the archive, newline-terminated, in order."""
    seen = {ensure_newline(line) for line in existing}
    out: list[bytes] = []
    for line in vaulted:
        norm = ensure_newline(line)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _effective_timestamps(lines: list[bytes]) -> list[float]:
    """Each line's timestamp; a line without one inherits the previous line's."""
    out: list[float] = []
    prev = 0.0
    for line in lines:
        obj = parse_line(line)
        ts = obj.get("timestamp") if obj else None
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            prev = float(ts)
        out.append(prev)
    return out


def merge_history(current: list[bytes], archived: list[bytes]) -> list[bytes]:
    """Merge archived lines back into history, sorted by timestamp, without duplicates."""
    cur = [ensure_newline(line) for line in current]
    arc = [ensure_newline(line) for line in archived]
    present = set(cur)
    items: list[tuple[float, int, int, bytes]] = [
        (ts, 0, i, line) for i, (ts, line) in enumerate(zip(_effective_timestamps(cur), cur, strict=True))
    ]
    for i, (ts, line) in enumerate(zip(_effective_timestamps(arc), arc, strict=True)):
        if line not in present:
            present.add(line)
            items.append((ts, 1, i, line))
    items.sort(key=lambda t: (t[0], t[1], t[2]))
    return [t[3] for t in items]


# ------------------------------------------------------------ file system layer

FileStamp = tuple[int, int, int]


def file_stamp(path: str) -> FileStamp | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ino)


def _list(path: str) -> list[str] | None:
    """Names in ``path``; [] when it is missing; None when it can't be read (locked)."""
    try:
        return sorted(os.listdir(path))
    except FileNotFoundError:
        return []
    except OSError:
        return None


@dataclass
class SweepPaths:
    roots: tuple[SweepRoot, ...]
    projects: set[str]

    @classmethod
    def capture(cls, paths: tuple[str, ...], projects: set[str] | None = None) -> SweepPaths:
        roots = tuple(SweepRoot.capture(p) for p in paths)
        return cls(roots, set() if projects is None else projects)

    def matches(self, project: str) -> bool:
        # An alias seen while unlocked may disappear during detach.
        if project in self.projects:
            return True
        if under_sweep_roots(project, self.roots):
            self.projects.add(project)
            return True
        return False


def is_vaulted_line(line: bytes, roots: tuple[str, ...] | Callable[[str], bool]) -> bool:
    matches = roots if callable(roots) else SweepPaths.capture(roots).matches
    return _vaulted_project(parse_line(line), matches)


def _vaulted_project(obj: dict[str, object] | None, matches: Callable[[str], bool]) -> bool:
    project = obj.get("project") if obj else None
    return isinstance(project, str) and bool(project) and matches(project)


def _mentions_vault(line: bytes, names: tuple[bytes, ...], matches: Callable[[str], bool]) -> bool:
    if any(name in line for name in names):
        return True
    # A damaged prefix can hide an otherwise intact project field. Check aliases
    # using the same identities as for a complete record, without logging the line.
    raw = line.decode("utf-8", errors="replace")
    for match in re.finditer(r'"project"\s*:\s*(?=")', raw):
        try:
            project, _ = json.JSONDecoder().raw_decode(raw, match.end())
        except json.JSONDecodeError:
            continue
        if isinstance(project, str) and matches(project):
            return True
    return False


def _inspect_history(
    lines: list[bytes],
    paths: SweepPaths,
    vault_paths: tuple[str, ...] = (),
    *,
    matched_projects: set[str] | None = None,
) -> tuple[list[bytes], list[bytes], list[str]]:
    """Keep damaged records intact, but flag any that could hide a vault entry."""

    # Resolve each distinct project only once per read, including unrelated projects.
    @cache
    def matches(project: str) -> bool:
        if not paths.matches(project):
            return False
        if matched_projects is not None:
            matched_projects.add(project)
        return True

    names = tuple(os.fsencode(name) for name in (*vault_paths, *(root.real for root in paths.roots)))
    kept: list[bytes] = []
    vaulted: list[bytes] = []
    problems: list[str] = []
    for number, line in enumerate(lines, 1):
        obj = parse_line(line)
        if obj is None and _mentions_vault(line, names, matches):
            problems.append(
                f"history.jsonl has a damaged line that mentions the vault (line {number}). "
                "Repair that line, then lock again"
            )
        (vaulted if _vaulted_project(obj, matches) else kept).append(line)
    return kept, vaulted, problems


def split_history(lines: list[bytes], roots: tuple[str, ...] | SweepPaths) -> tuple[list[bytes], list[bytes]]:
    """Return (kept, vaulted), preserving even damaged lines for recovery."""
    paths = SweepPaths.capture(roots) if isinstance(roots, tuple) else roots
    kept, vaulted, _ = _inspect_history(lines, paths)
    return kept, vaulted


@dataclass
class SweepPlan:
    history_path: str
    history_stamp: FileStamp | None
    paths: SweepPaths
    kept: list[bytes] = field(default_factory=list[bytes])
    vaulted: list[bytes] = field(default_factory=list[bytes])
    pastes: list[str] = field(default_factory=list[str])
    file_history: list[str] = field(default_factory=list[str])
    scratch: list[str] = field(default_factory=list[str])
    unreadable_projects: list[str] = field(default_factory=list[str])
    problems: list[str] = field(default_factory=list[str])
    warnings: list[str] = field(default_factory=list[str])
    project_folders: dict[str, str] = field(default_factory=dict[str, str])
    session_ids: set[str] = field(default_factory=set[str])
    paste_hashes: set[str] = field(default_factory=set[str])

    def counts(self) -> dict[str, object]:
        return {
            "history_lines": len(self.vaulted),
            "paste_files": len(self.pastes),
            "file_history_folders": len(self.file_history),
            "scratch_folders": len(self.scratch),
            "unreadable_project_folders": len(self.unreadable_projects),
            "problems": list(self.problems),
        }

    def is_empty(self) -> bool:
        return not (self.vaulted or self.pastes or self.file_history or self.scratch)

    def is_complete(self) -> bool:
        """False when part of what the sweep must check could not be checked."""
        return not self.problems


@dataclass
class SweepProgress:
    """Completed work across passes, including a pass interrupted by a concurrent change."""

    counts: Counter[str] = field(default_factory=Counter[str])
    backup_files: int = 0  # A session can be partly moved before its folder is removed.

    def report(self) -> dict[str, object]:
        return {
            "history_lines": 0,
            "paste_files": 0,
            "file_history_folders": 0,
            "scratch_folders": 0,
            "unreadable_project_folders": 0,
            "problems": [],
            **self.counts,
        }


def plan_sweep(settings: SweepSettings, vault_paths: tuple[str, ...], archive_dir: str | None = None) -> SweepPlan:
    """Read the shared files and decide what a sweep would move. Changes nothing.

    ``archive_dir`` is the vault's sweep archive; its history lines name pastes
    that earlier, interrupted sweeps did not finish moving.
    """
    paths = SweepPaths.capture(vault_paths)
    plan = SweepPlan(history_path=settings.history, history_stamp=None, paths=paths)
    unreadable: list[str] = []
    try:
        plan.history_stamp = file_stamp(settings.history)
        if plan.history_stamp is not None:
            links = os.lstat(settings.history).st_nlink
            if links > 1:
                plan.problems.append(
                    f"{settings.history} has {links} hard links; another name for it would keep the swept lines"
                )
            with open(settings.history, "rb") as fh:
                lines = split_lines(fh.read())
            if file_stamp(settings.history) != plan.history_stamp:
                raise ConcurrentChangeError(settings.history)
            plan.kept, plan.vaulted, damaged = _inspect_history(lines, paths, vault_paths)
            plan.problems.extend(damaged)
    except OSError:
        unreadable.append(settings.history)
    plan.problems.extend(
        f"{leftover} was left by an interrupted rewrite and may hold vault history; check it, then delete it"
        for leftover in _leftover_rewrites(settings.history, unreadable)
    )
    for leftover in _leftover_temps(settings.paste_cache, ".finvault-", unreadable, recoveries=True):
        if _is_recovery(os.path.basename(leftover)):
            plan.problems.append(_recovery_problem(leftover))
        else:
            plan.problems.append(
                f"{leftover} was left by an interrupted paste restore and holds a vault paste; check it, then delete it"
            )
    plan.problems.extend(f"can't read {folder}. Fix its permissions, then lock again" for folder in unreadable)
    archived: list[bytes] = []
    if archive_dir is not None:
        index = os.path.join(archive_dir, ARCHIVE_HISTORY)
        try:
            archived = read_lines(index)
        except OSError:
            plan.problems.append(f"can't read the sweep archive {index}; fix its permissions, then lock")
    wanted = pastes_to_move(plan.kept, plan.vaulted + archived)
    # Every paste the vault's lines name, shared or not: traces_left drops the
    # ones still shared when it runs, since sharing can end during the close.
    for vault_line in plan.vaulted + archived:
        plan.paste_hashes |= paste_hashes(vault_line)
    if settings.paste_cache not in unreadable:
        for h in sorted(wanted):
            paste = os.path.join(settings.paste_cache, f"{h}.txt")
            try:
                mode = os.lstat(paste).st_mode
            except FileNotFoundError:
                continue
            except OSError:
                plan.problems.append(f"can't check {paste}. Fix its permissions, then lock again")
                continue
            if stat.S_ISLNK(mode):
                plan.problems.append(f"{paste} is a symlink; replace it with the file it points to, or remove it")
            elif stat.S_ISREG(mode):
                plan.pastes.append(h)
                plan.problems.extend(_hard_link_problems(paste))

    try:
        projects = SweepRoot.capture(settings.projects_dir)
        for root, identity in zip(vault_paths, paths.roots, strict=True):
            if under_sweep_roots(settings.projects_dir, (identity,)):
                plan.project_folders[root] = settings.projects_dir
            elif under_sweep_roots(root, (projects,)):
                plan.project_folders[root] = root
    except FinvaultError as exc:
        # A failed identity lookup must not hide earlier failures to read shared files.
        plan.problems.append(str(exc))
    collect_project_sessions(settings, vault_paths, plan)
    fh_names = _list(settings.file_history)
    if fh_names is None:
        plan.problems.append(f"can't read {settings.file_history}")
    for name in file_history_to_move(fh_names or [], plan.session_ids):
        entry = os.path.join(settings.file_history, name)
        mode = os.lstat(entry).st_mode
        if stat.S_ISLNK(mode):
            plan.problems.append(f"{entry} is a symlink; finvault won't follow it out of {settings.file_history}")
        elif stat.S_ISDIR(mode):
            plan.file_history.append(name)
            for dirpath, dirs, files in os.walk(entry, onerror=_raise_walk_error):
                plan.problems.extend(
                    _recovery_problem(os.path.join(dirpath, f)) for f in dirs + files if _is_recovery(f)
                )
                for f in files:
                    plan.problems.extend(_hard_link_problems(os.path.join(dirpath, f)))

    try:
        plan.scratch = _scratch_folders(settings, plan.warnings)
    except FinvaultError as exc:
        plan.problems.append(str(exc))
    return plan


def collect_project_sessions(settings: SweepSettings, vault_paths: tuple[str, ...], plan: SweepPlan) -> None:
    """Accumulate sessions while the project folders are still mounted."""
    # Use the membership established by identity while all roots were open.
    # Some earlier images may already be closed during a pre-detach refresh.
    for root in vault_paths:
        project = plan.project_folders.get(root)
        if project is None:
            continue
        if project == settings.projects_dir:
            plan.session_ids |= _all_project_sessions(project, plan)
            continue
        names = _list(project)
        if names is None:
            plan.unreadable_projects.append(root)
            plan.problems.append(f"can't read {root}, so its sessions' file-history can't be found")
            continue
        plan.session_ids |= session_ids_from_names(names)


def _all_project_sessions(projects_dir: str, plan: SweepPlan) -> set[str]:
    """Session ids of every project folder in ``projects_dir``; unreadable ones become problems."""
    ids: set[str] = set()
    names = _list(projects_dir)
    if names is None:
        plan.unreadable_projects.append(projects_dir)
        plan.problems.append(f"can't read {projects_dir}, so its sessions' file-history can't be found")
        return ids
    ids |= session_ids_from_names(names)
    for name in names:
        entry = os.path.join(projects_dir, name)
        mode = os.lstat(entry).st_mode
        if stat.S_ISLNK(mode):
            plan.problems.append(f"{entry} is a symlink; finvault won't follow it to find sessions")
        elif stat.S_ISDIR(mode):
            inner = _list(entry)
            if inner is None:
                plan.unreadable_projects.append(entry)
                plan.problems.append(f"can't read {entry}, so its sessions' file-history can't be found")
            else:
                ids |= session_ids_from_names(inner)
    return ids


def _raise_walk_error(err: OSError) -> None:
    raise err


def _hard_link_problems(path: str) -> list[str]:
    st = os.lstat(path)
    if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
        return [f"{path} has {st.st_nlink} hard links; another name for it would keep its contents after the sweep"]
    return []


def _leftover_temps(folder: str, prefix: str, unreadable: list[str], *, recoveries: bool = False) -> list[str]:
    """Scan once for interrupted writes and, in the paste cache, interrupted moves."""
    names = _list(folder)
    if names is None:
        unreadable.append(folder)
        return []
    return [
        os.path.join(folder, n)
        for n in names
        if (n.startswith(prefix) and n.endswith(".tmp")) or (recoveries and _is_recovery(n))
    ]


def _is_recovery(name: str) -> bool:
    return name.startswith(MOVE_PREFIX) and name.endswith(".recover")


def _recovery_problem(path: str) -> str:
    return f"{path} was left by an interrupted move; compare it with the archive and recover it by hand before retrying"


def _leftover_rewrites(history: str, unreadable: list[str]) -> list[str]:
    """Temp files a killed history rewrite left beside ``history`` (named by ``write_temp_beside``)."""
    return _leftover_temps(os.path.dirname(history) or ".", f".{os.path.basename(history)}.", unreadable)


def vaulted_history_lines(settings: SweepSettings, vault_paths: tuple[str, ...]) -> int:
    """How many lines in the shared history belong to the vault right now."""
    return len(split_history(read_lines(settings.history), vault_paths)[1])


def backup_names(settings: SweepSettings) -> set[str]:
    """Snapshot before lock starts. If unreadable, no name is known to predate the lock."""
    return set(_list(settings.file_history) or [])


def _other_project_sessions(settings: SweepSettings, roots: tuple[SweepRoot, ...], candidates: set[str]) -> set[str]:
    """Only a real transcript in a non-vault project can clear a new, unknown backup."""
    projects = os.path.realpath(settings.projects_dir)
    if not candidates or under_sweep_roots(projects, roots):
        return set()
    found: set[str] = set()
    for name in _list(projects) or []:
        path = os.path.join(projects, name)
        if os.path.islink(path) or not os.path.isdir(path) or under_sweep_roots(path, roots):
            continue
        for sid in candidates - found:
            transcript = os.path.join(path, f"{sid}.jsonl")
            if not os.path.islink(transcript) and os.path.isfile(transcript):
                found.add(sid)
        if found == candidates:
            break
    return found


def traces_left(
    settings: SweepSettings,
    vault_paths: tuple[str, ...],
    session_ids: set[str],
    known_pastes: set[str],
    before_close: SweepPaths | None = None,
    *,
    initial_backups: set[str] | None = None,
    pending_projects: set[str] | None = None,
) -> dict[str, object]:
    """What belongs in the vault but sits outside it now, for a check after the images close.

    The last plan supplies session ids, paste hashes and the identities seen
    while the images were open. Check both the old and current roots for late
    history lines, but only current mountpoints can explain unreadable folders.
    Retain aliases needed to recognize outstanding lines on a closed retry.
    """
    out: dict[str, object] = {}
    paths = SweepPaths.capture(vault_paths)
    current = paths.roots
    if before_close is not None:
        paths.roots += before_close.roots
        paths.projects.update(before_close.projects)
    if pending_projects is not None:
        paths.projects.update(pending_projects)
    unreadable: list[str] = []
    try:
        lines = read_lines(settings.history)
    except OSError:
        unreadable.append(settings.history)
        lines = []
    # A damaged line can still identify a project even though it stays in kept.
    matched: set[str] = set()
    kept, vaulted, problems = _inspect_history(lines, paths, vault_paths, matched_projects=matched)
    if pending_projects is not None:
        for project in matched - pending_projects:
            try:
                if under_sweep_roots(project, current):
                    continue
            except FinvaultError:
                # A vanished parent alias can leave a known project below a
                # mode-000 mountpoint. Keep the match for closed retries.
                pass
            pending_projects.add(project)
    if problems:
        out["problems"] = problems
    if vaulted:
        out["history_lines"] = len(vaulted)
    # A paste another project's lines still use is shared, not a vault trace (as in pastes_to_move).
    shared: set[str] = set()
    for line in kept:
        shared |= paste_hashes(line)
    hashes = (known_pastes | pastes_to_move(kept, vaulted)) - shared
    pastes = sorted(h for h in hashes if os.path.lexists(os.path.join(settings.paste_cache, f"{h}.txt")))
    if pastes:
        out["paste_files"] = pastes
    leftovers = _leftover_rewrites(settings.history, unreadable)
    leftovers += _leftover_temps(settings.paste_cache, ".finvault-", unreadable, recoveries=True)
    if leftovers:
        out["leftover_temps"] = leftovers
    fh_names = _list(settings.file_history)
    if fh_names is None:
        unreadable.append(settings.file_history)
    backups = set(fh_names or []) & session_ids
    if initial_backups is not None:
        # Even the last project listing can race a writer inside detach. Do
        # not move an unidentified backup, but don't certify it as safe either.
        new = set(fh_names or []) - initial_backups - session_ids
        candidates = {sid for sid in new if not os.path.isfile(os.path.join(settings.file_history, sid))}
        backups |= candidates - _other_project_sessions(settings, paths.roots, candidates)
    if backups:
        out["file_history_folders"] = sorted(backups)
    try:
        scratch = _scratch_folders(settings)
    except FinvaultError:
        unreadable.append(settings.scratch_root)
    else:
        if scratch:
            out["scratch_folders"] = scratch
    # Folders inside a closed, mode-000 image are expected to be unreadable.
    outside: list[str] = []
    for folder in unreadable:
        try:
            if under_sweep_roots(folder, current):
                continue
        except FinvaultError:
            # An inaccessible ancestor can also prevent checking the folder's identity.
            pass
        outside.append(folder)
    if outside:
        out["unreadable"] = outside
    return out


def _free_name(dst: str, *, paste: bool) -> str:
    if paste:
        # restore-history can only match a paste to its original hash.
        raise FinvaultError(
            f"a paste already exists at {dst}",
            "compare the shared and archived pastes, keep the correct copy at that name, then retry",
        )
    n = 1
    while os.path.lexists(f"{dst}.{n}"):
        n += 1
    return f"{dst}.{n}"


def _same_content(a: str, b: str) -> bool:
    if os.path.islink(a) or os.path.islink(b):
        return os.path.islink(a) and os.path.islink(b) and os.readlink(a) == os.readlink(b)
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            ca = fa.read(1 << 20)
            cb = fb.read(1 << 20)
            if ca != cb:
                return False
            if not ca:
                return True


def _move_identity(st: os.stat_result) -> tuple[int, ...]:
    """File identity and contents metadata that survive a rename."""
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size, st.st_mtime_ns)


def _identity(st: os.stat_result) -> tuple[int, ...]:
    # ctime moves on every write and can't be set back, unlike mtime.
    return (*_move_identity(st), st.st_ctime_ns)


class ChangeAfterCopy(ConcurrentChangeError):
    """A new archive copy was synced, but the source changed again before removal."""


@contextmanager
def _claim_source(src: str, before: os.stat_result, *, existing: bool = False) -> Generator[None, None, None]:
    """Take the name out of circulation before publishing. Never unlink the public name."""
    if _identity(os.lstat(src)) != _identity(before):
        raise ConcurrentChangeError(src)
    name = os.path.basename(src)
    suffix = f".{name}.recover" if len(os.fsencode(name)) <= 200 else ".recover"
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(src), prefix=MOVE_PREFIX, suffix=suffix, delete=False) as slot:
        recovery = slot.name
        reserved = os.fstat(slot.fileno())
    try:
        os.rename(src, recovery)
    except OSError as exc:
        if _identity(os.lstat(recovery)) == _identity(reserved):
            os.unlink(recovery)  # Only the empty reservation.
        raise FinvaultError(f"cannot rename {src}: {exc}", "check the folder's permissions and retry") from exc

    done = False
    try:
        claimed = os.lstat(recovery)
        # Rename itself changes ctime. Check everything else against the copy,
        # then use the new ctime to detect writes while we sync the archive.
        if _move_identity(claimed) != _move_identity(before):
            raise ConcurrentChangeError(src)
        yield
        if _identity(os.lstat(recovery)) != _identity(claimed):
            if existing:
                raise ConcurrentChangeError(src)
            raise ChangeAfterCopy(src)
        done = True
    finally:
        if not done:
            # A second save may already have recreated src. A rename back would
            # overwrite it, so restore the name with an exclusive hard link.
            try:
                os.link(recovery, src, follow_symlinks=False)
            except OSError as exc:
                raise FinvaultError(
                    f"cannot put {recovery} back at {src}: {exc}",
                    "compare both files and recover the interrupted move by hand, then retry",
                    details={"problems": [_recovery_problem(recovery)]},
                ) from exc
        os.unlink(recovery)


def _link_in(tmp: str, dst: str, *, paste: bool) -> str:
    """Give ``tmp`` the name ``dst`` (or a free ``dst.N``), never replacing or following an entry."""
    target = dst
    while True:
        try:
            os.link(tmp, target)
            return target
        except FileExistsError:
            target = _free_name(dst, paste=paste)


def _copy_in(src: str, dst: str, before: os.stat_result, *, paste: bool) -> str:
    """Copy regular file ``src`` into a new private file and link it in at ``dst``."""
    folder = os.path.dirname(dst)
    src_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(src_fd, "rb") as inp:
        if _identity(os.fstat(inp.fileno())) != _identity(before):
            raise ConcurrentChangeError(src)
        fd, tmp = tempfile.mkstemp(prefix=".finvault-", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "wb") as out:
                shutil.copyfileobj(inp, out, 1 << 20)
                out.flush()
                os.fchmod(out.fileno(), stat.S_IMODE(before.st_mode))
                os.fsync(out.fileno())
            os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
            with _claim_source(src, before):
                placed = _link_in(tmp, dst, paste=paste)
                fsync_dir(folder)
                return placed
        finally:
            os.unlink(tmp)


def _symlink_in(link: str, dst: str, *, paste: bool) -> str:
    target = dst
    while True:
        try:
            os.symlink(link, target)
            return target
        except FileExistsError:
            if os.path.islink(target) and os.readlink(target) == link:
                return target
            target = _free_name(dst, paste=paste)


def move_file(src: str, dst: str, root: str, *, allow_symlink: bool = True, paste: bool = False) -> str:
    """Move one file below ``root``. Number conflicting backups and refuse conflicting pastes.

    The copy is written to a new private file and linked in, so an entry put
    at ``dst`` meanwhile is never replaced or followed. ``src`` is deleted only
    after the copy's folder entry is on disk and only if ``src`` is unchanged.
    """
    if _is_recovery(os.path.basename(src)):
        raise FinvaultError(_recovery_problem(src), "recover the file by hand, then run the command again")
    folder = os.path.dirname(dst)
    ensure_dir_inside(folder, root, DIR_MODE)
    before = os.lstat(src)
    if (paste or not allow_symlink) and stat.S_ISLNK(before.st_mode):
        raise FinvaultError(f"{src} is a symlink", "replace it with the file it points to, or remove it")
    problems = _hard_link_problems(src)
    if problems:
        raise FinvaultError(problems[0], "remove the other names for the file, then run the command again")
    if os.path.lexists(dst):
        dst_before = os.lstat(dst)
        if _same_content(src, dst):
            with _claim_source(src, before, existing=True):
                fsync_dir(folder)
                # The copy already there counts only if it is still the one compared.
                if _identity(os.lstat(dst)) != _identity(dst_before):
                    raise ConcurrentChangeError(dst)
            return dst
    if stat.S_ISLNK(before.st_mode):
        link = os.readlink(src)
        with _claim_source(src, before):
            placed = _symlink_in(link, dst, paste=paste)
            fsync_dir(folder)
            return placed
    if stat.S_ISREG(before.st_mode):
        return _copy_in(src, dst, before, paste=paste)
    raise FinvaultError(f"{src} is not a regular file or symlink", "move or delete it by hand, then lock again")


def move_tree(src: str, dst: str, root: str, *, progress: SweepProgress | None = None) -> int:
    """Move a folder into the vault below ``root`` file by file, merging with what is there."""
    if os.path.islink(src) or not os.path.isdir(src):
        raise FinvaultError(f"{src} is a symlink or not a folder", "finvault won't follow it; move it by hand")
    if progress is None:
        progress = SweepProgress()
    initial = progress.backup_files
    for dirpath, dirnames, filenames in os.walk(src, topdown=True, followlinks=False):
        rel = os.path.relpath(dirpath, src)
        target = dst if rel == "." else os.path.join(dst, rel)
        ensure_dir_inside(target, root, DIR_MODE)
        for name in list(dirnames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                move_file(full, os.path.join(target, name), root)
                dirnames.remove(name)
                progress.backup_files += 1
        for name in filenames:
            move_file(os.path.join(dirpath, name), os.path.join(target, name), root)
            progress.backup_files += 1
    for dirpath, _dirnames, _files in os.walk(src, topdown=False):
        try:
            os.rmdir(dirpath)
        except OSError as exc:
            if exc.errno == errno.ENOTEMPTY:
                raise ConcurrentChangeError(dirpath) from exc
            raise
    return progress.backup_files - initial


def _open_scratch_root(root: str) -> int | None:
    """Pin the real root so a later rename can't redirect a listing or deletion."""
    try:
        return os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if os.path.islink(root):
            raise FinvaultError(f"scratch_root {root} is a symlink", "set scratch_root to a real folder") from exc
        raise FinvaultError(f"can't read {root}", "check scratch_root and its permissions, then lock again") from exc


def _scratch_folders(settings: SweepSettings, warnings: list[str] | None = None) -> list[str]:
    root = settings.scratch_root
    fd = _open_scratch_root(root)
    if fd is None:
        return []
    folders: list[str] = []
    try:
        for name in scratch_matches(os.listdir(fd), settings.scratch_globs):
            path = os.path.join(root, name)
            mode = os.lstat(name, dir_fd=fd).st_mode
            if stat.S_ISDIR(mode):
                folders.append(path)
            elif warnings is not None:
                reason = "is a symlink" if stat.S_ISLNK(mode) else "is not a directory"
                warnings.append(f"leaving {path} alone because it {reason}")
    except OSError as exc:
        raise FinvaultError(f"can't check {root}", "check its permissions, then lock again") from exc
    finally:
        os.close(fd)
    return folders


def _delete_scratch(path: str, scratch_root: str) -> bool:
    if os.path.dirname(path) != os.path.normpath(scratch_root):
        raise FinvaultError(f"refusing to delete {path} outside {scratch_root}", "check scratch_root, then lock again")
    fd = _open_scratch_root(scratch_root)
    if fd is None:
        return False
    name = os.path.basename(path)
    try:
        try:
            mode = os.lstat(name, dir_fd=fd).st_mode
        except FileNotFoundError:
            return False
        if not stat.S_ISDIR(mode):
            raise ConcurrentChangeError(path)
        shutil.rmtree(name, dir_fd=fd)
        return True
    except OSError as exc:
        raise FinvaultError(f"can't remove {path}", "check its contents and permissions, then lock again") from exc
    finally:
        os.close(fd)


def _read_tail(fd: int, offset: int) -> bytes:
    chunks: list[bytes] = []
    while chunk := os.pread(fd, 1 << 20, offset):
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _commit_history(
    path: str,
    stamp: FileStamp,
    new_content: bytes,
    archive_file: str,
    add: list[bytes],
    *,
    roots: tuple[str, ...] | SweepPaths,
    progress: SweepProgress | None = None,
) -> int:
    """Rewrite history atomically and return how many late-appended lines were recovered.

    The stamp is checked before ``add`` goes to the archive and again after,
    right before the rename (a retry skips lines already archived). Claude Code appends
    without locking, so a line can still land on the old file between that check
    and the rename: it is read back from the old file and split again, vaulted
    lines to the archive and the rest onto the new history.

    The tail is read before anything else can fail, so a failed folder sync
    still saves the late lines before the error is raised.
    """
    mode = stat.S_IMODE(os.stat(path).st_mode)
    tmp = write_temp_beside(path, new_content, mode)
    committed = False
    try:
        if file_stamp(path) != stamp:
            raise ConcurrentChangeError(path)
        if add:
            _append_history(archive_file, b"".join(add), FILE_MODE)
        if progress is not None:
            progress.counts["history_lines_archived"] += len(add)
        old_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(old_fd)
            if (st.st_size, st.st_mtime_ns, st.st_ino) != stamp or file_stamp(path) != stamp:
                raise ConcurrentChangeError(path)
            if st.st_nlink > 1:
                raise FinvaultError(
                    f"{path} has {st.st_nlink} hard links; another name for it would keep the swept lines",
                    "remove the other names for the file, then run the command again",
                )
            # After replace, this descriptor and then memory hold the only
            # copy of a late append. Deliver pending signals after saving it.
            previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
            try:
                os.replace(tmp, path)
                committed = True
                tail = _read_tail(old_fd, stamp[0])
                failures: list[OSError] = []
                try:
                    fsync_dir(os.path.dirname(path))
                except OSError as exc:
                    if exc.filename is None:
                        exc.filename = os.path.dirname(path)
                    failures.append(exc)
                late = split_lines(tail)
                if late:
                    try:
                        kept, vaulted = split_history(late, roots)
                    except FinvaultError:
                        # The old inode is unlinked. Preserve even unclassifiable
                        # lines before restoring the signal mask.
                        _save_late_lines(path, mode, archive_file, late, [])
                        raise
                    failures.extend(_save_late_lines(path, mode, archive_file, kept, vaulted, progress=progress))
                if failures:
                    raise failures[0]
                return len(late)
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        finally:
            os.close(old_fd)
    finally:
        if not committed and os.path.exists(tmp):
            os.unlink(tmp)


def _append_history(path: str, data: bytes, mode: int) -> None:
    """Append, roll back a short append to an existing file, and name the file in any error.

    The rollback keeps the next prompt on its own line. The file name lets the CLI
    say which file a write or fsync failed on, even when the error names only a descriptor.
    """
    try:
        fd: int | None = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        fd = None  # first write: append_fsync creates it, and there's nothing to roll back to
    try:
        start = os.fstat(fd).st_size if fd is not None else 0
        try:
            append_fsync(path, data, mode)
        except OSError as exc:
            if exc.filename is None:
                exc.filename = path
            # Never trim a pre-existing tail or a different writer's later record.
            if fd is not None:
                tail = _read_tail(fd, start)
                if 0 < len(tail) < len(data) and data.startswith(tail) and os.fstat(fd).st_size == start + len(tail):
                    os.ftruncate(fd, start)
                    os.fsync(fd)
            raise
    finally:
        if fd is not None:
            os.close(fd)


def _save_late_lines(
    path: str,
    mode: int,
    archive_file: str,
    kept: list[bytes],
    vaulted: list[bytes],
    *,
    progress: SweepProgress | None = None,
) -> list[OSError]:
    """Write late lines where they belong, each destination tried on its own.

    Memory holds the only copy, so a failure never stops the other write. Vaulted
    lines that can't reach the archive go back into history for the next sweep;
    other lines that can't reach history are parked in ``ARCHIVE_OVERFLOW``.
    """
    failures: list[OSError] = []
    if kept:
        try:
            _append_history(path, b"".join(kept), mode)
        except OSError as exc:
            failures.append(exc)
            # Park them inside the vault rather than lose them; restore-history returns them.
            overflow = os.path.join(os.path.dirname(archive_file), ARCHIVE_OVERFLOW)
            try:
                trim_partial_line(overflow)
                _append_history(overflow, b"".join(ensure_newline(line) for line in kept), FILE_MODE)
            except OSError as again:
                failures.append(again)
    if vaulted:
        try:
            add = new_archive_lines(read_lines(archive_file), vaulted)
            _append_history(archive_file, b"".join(add), FILE_MODE)
            if progress is not None:
                progress.counts["history_lines"] += len(vaulted)
                progress.counts["history_lines_archived"] += len(add)
        except OSError as exc:
            failures.append(exc)
            try:
                _append_history(path, b"".join(vaulted), mode)
            except OSError as again:
                failures.append(again)
    return failures


def read_lines(path: str) -> list[bytes]:
    try:
        with open(path, "rb") as fh:
            return split_lines(fh.read())
    except FileNotFoundError:
        return []


def _ensure_archive(archive_dir: str, vault_root: str, *, create: bool) -> None:
    try:
        ensure_dir_inside(archive_dir, vault_root, DIR_MODE, create=create)
        for name in (ARCHIVE_HISTORY, ARCHIVE_PASTE_CACHE, ARCHIVE_FILE_HISTORY, ARCHIVE_OVERFLOW):
            entry = os.path.join(archive_dir, name)
            try:
                mode = os.lstat(entry).st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                raise FinvaultError(
                    f"{entry} is a symlink",
                    "finvault keeps swept data only inside the vault; move it away and run the command again",
                )
    except OSError as exc:
        raise FinvaultError(
            f"can't check the sweep archive {archive_dir}", "check its permissions, then run the command again"
        ) from exc


def apply_sweep(
    plan: SweepPlan,
    settings: SweepSettings,
    archive_dir: str,
    vault_root: str,
    vault_paths: tuple[str, ...],
    *,
    progress: SweepProgress | None = None,
) -> dict[str, object]:
    """Carry out a plan. History goes first: if it changed, nothing else moves.

    Everything is written below ``archive_dir``, which must sit inside the
    unlocked ``vault_root`` with no symlink on the way. A plan that could not
    check everything is refused: moving part of the traces would let ``lock``
    report a clean vault.
    """
    if not plan.is_complete():
        raise FinvaultError(
            "the sweep can't check everything it must move: " + "; ".join(plan.problems),
            "fix each problem listed, or use lock --skip-sweep, then unlock, then lock to sweep",
            details={"problems": list(plan.problems)},
        )
    if progress is None:
        progress = SweepProgress()
    counts = progress.counts
    if plan.is_empty():
        return progress.report()
    _ensure_archive(archive_dir, vault_root, create=True)
    archive_file = os.path.join(archive_dir, ARCHIVE_HISTORY)
    trimmed = trim_partial_line(archive_file)
    if trimmed:
        counts["archive_partial_bytes_trimmed"] += trimmed
    if plan.vaulted and plan.history_stamp is not None:
        add = new_archive_lines(read_lines(archive_file), plan.vaulted)
        late = _commit_history(
            plan.history_path,
            plan.history_stamp,
            b"".join(plan.kept),
            archive_file,
            add,
            roots=SweepPaths.capture(vault_paths, plan.paths.projects),
            progress=progress,
        )
        counts["history_lines"] += len(plan.vaulted)
        counts["history_lines_written_meanwhile"] += late
    for h in plan.pastes:
        src = os.path.join(settings.paste_cache, f"{h}.txt")
        if os.path.lexists(src):
            move_file(src, os.path.join(archive_dir, ARCHIVE_PASTE_CACHE, f"{h}.txt"), vault_root, paste=True)
            counts["paste_files"] += 1
    for sid in plan.file_history:
        move_tree(
            os.path.join(settings.file_history, sid),
            os.path.join(archive_dir, ARCHIVE_FILE_HISTORY, sid),
            vault_root,
            progress=progress,
        )
        counts["file_history_folders"] += 1
    for path in plan.scratch:
        if _delete_scratch(path, settings.scratch_root):
            counts["scratch_folders"] += 1
    return progress.report()


def restore_history(settings: SweepSettings, archive_dir: str, vault_root: str) -> dict[str, object]:
    """Merge archived history lines back and copy back missing paste files."""
    _ensure_archive(archive_dir, vault_root, create=False)
    archive_file = os.path.join(archive_dir, ARCHIVE_HISTORY)
    overflow = os.path.join(archive_dir, ARCHIVE_OVERFLOW)
    trim_partial_line(archive_file)
    trim_partial_line(overflow)
    archived = read_lines(archive_file) + read_lines(overflow)
    stamp = file_stamp(settings.history)
    current = read_lines(settings.history) if stamp is not None else []
    merged = merge_history(current, archived)
    added = len(merged) - len(current)
    if added:
        if stamp is None:
            os.makedirs(os.path.dirname(settings.history), mode=DIR_MODE, exist_ok=True)
            tmp = write_temp_beside(settings.history, b"".join(merged), FILE_MODE)
            try:
                if os.path.lexists(settings.history):
                    raise ConcurrentChangeError(settings.history)
                os.link(tmp, settings.history)
            finally:
                os.unlink(tmp)
        else:
            _commit_history(settings.history, stamp, b"".join(merged), archive_file, [], roots=())
    pastes_restored = 0
    conflicts: list[str] = []
    paste_src = os.path.join(archive_dir, ARCHIVE_PASTE_CACHE)
    names = _list(paste_src)
    if names is None:
        unit = "line" if added == 1 else "lines"
        raise FinvaultError(
            f"can't read {paste_src}; restored {added} {unit} but no pastes.",
            "Fix its permissions and run restore-history again.",
        )
    for name in names:
        src = os.path.join(paste_src, name)
        dst = os.path.join(settings.paste_cache, name)
        if not name.endswith(".txt") or not os.path.isfile(src) or os.path.islink(src):
            continue
        if os.path.lexists(dst):
            if not _same_content(src, dst):
                conflicts.append(dst)
            continue
        os.makedirs(settings.paste_cache, mode=DIR_MODE, exist_ok=True)
        if _restore_copy(src, dst):
            pastes_restored += 1
        else:
            conflicts.append(dst)
    report: dict[str, object] = {"history_lines_restored": added, "paste_files_restored": pastes_restored}
    if conflicts:
        report["paste_files_differing"] = conflicts
    return report


def _restore_copy(src: str, dst: str) -> bool:
    """Copy ``src`` to a new ``dst`` through a private temp file; False if ``dst`` appeared meanwhile."""
    fd, tmp = tempfile.mkstemp(prefix=".finvault-", suffix=".tmp", dir=os.path.dirname(dst))
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out, 1 << 20)
            out.flush()
            os.fchmod(out.fileno(), FILE_MODE)
            os.fsync(out.fileno())
        try:
            os.link(tmp, dst)
        except FileExistsError:
            return False
        return True
    finally:
        os.unlink(tmp)

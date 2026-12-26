# finvault state files

`src/finvault/vault.py` manages the command lock, state marker and pending sweep file.
`src/finvault/manifest.py` writes the checksum list and migration markers inside each image.

## State folder layout

Each vault's config sets `state_dir`. Everything the vault owns lives there:

| Path | Mode | What |
|---|---|---|
| `<state_dir>/command.lock` | 600 | Per-vault command lock and process ID |
| `<state_dir>/vault.json` | 600 | State marker (below) |
| `<state_dir>/pending-sweep.json` | 600 | Names and paths awaiting sweep verification |
| `<state_dir>/images/<name>.sparsebundle` | 700 | One encrypted image per folder |
| `<state_dir>/archive/plain-<YYYYMMDD-HHMMSS>.dmg` | 600 | Read-only encrypted archive of the `.plain` folders |
| `<state_dir>/mnt/` | 700 | Temporary mountpoints during `migrate` and `archive` |

Two vaults on one Mac use two configs with two different `state_dir`s. They
share no images, checksum lists, archives or passphrases.

`resize` reads the size limits from the closed sparse bundle and changes its
cap in place. The config and state marker remain unchanged.

## Command lock (`<state_dir>/command.lock`)

`init`, `resize`, `migrate`, `archive`, `unlock`, `lock`, `sweep` without `--dry-run` and
`restore-history` hold an exclusive, non-blocking `flock` for the whole command.
If another command holds it, the new command exits `3`. `status`, `verify` and
`sweep --dry-run` take no lock.

After acquiring the lock, the command writes its decimal process ID and a newline.
The file stays in place. The operating system releases the lock when the command
exits, even after a crash. An old process ID alone never blocks a command.
Leave the file in place so all commands lock the same file.

## State marker: `<state_dir>/vault.json`

Claims the state folder for one config file, so a second config pointing at the
same folder is refused.

```json
{"schema_version": 1, "config_path": "/Users/example/.finvault/config.toml"}
```

- `init`, `migrate`, `archive` or a `lock` that must save pending traces creates the marker once.
- Readers: every command. A different `config_path` stops the command. A
  missing marker means "not claimed yet". An unknown `schema_version` stops the
  command with "update finvault".
- If you move the config file, edit `config_path` by hand.

## Pending sweep (`<state_dir>/pending-sweep.json`)

`lock` records outstanding traces here because the history archive and project
transcripts that identify them become unreadable when the images close. The
file is outside the encrypted images. It contains only a schema version and
lists of names or paths, never prompts, session titles, keys or file contents.

```json
{
  "schema_version": 1,
  "paste_files": ["abc"],
  "file_history_folders": ["session-a"],
  "mcp_log_folders": ["-elsewhere-docs"],
  "session_env_folders": ["session-a"],
  "session_records": ["42.json"],
  "history": ["/elsewhere/history.jsonl"],
  "scratch_folders": ["/elsewhere/scratch/docs"],
  "leftover_temps": ["/elsewhere/.history.jsonl.abc.tmp"]
}
```

- Each list is optional. `paste_files` holds hashes without the `.txt` suffix.
  `file_history_folders` and `session_env_folders` hold session IDs. `session_records`
  holds process record filenames and `mcp_log_folders` holds project folder names.
  New backups, environments and records whose session could not be identified
  during detach stay on the list for verification. The other lists hold absolute paths.
  `projects` remembers aliases needed to recognize outstanding history lines or
  transcripts after a mount or symlink disappeared. Only verification uses saved
  identifiers. A sweep verifies current ownership before moving files. `unreadable`
  records failed checks. `unverified` records a skipped sweep or a check that
  needs the images unlocked.
- With sweeping configured, `lock` atomically records `unverified` before it
  starts closing configured images. It keeps all earlier entries and adds
  the sweep archive folder's path. If images are mounted elsewhere, it
  records their configured paths instead and closes them without sweeping.
  If the write fails, lock leaves the images open.
- An interrupted check or `--skip-sweep` leaves verification pending. Ctrl-C
  during detach preserves `unverified` even when lock records late writes. A closed
  retry reports `unverified` until an unlocked sweep can check the shared files.
  When the check finishes, lock replaces the temporary entry with any traces
  it found. A failed lock preserves all earlier entries. A closed retry checks
  the saved names and keeps the list even if a trace disappears. Only a successful
  lock that swept while unlocked clears earlier entries.
- A missing file means there is no saved list. An unreadable file, malformed
  list or unknown schema stops lock. Check the file or update finvault, then
  unlock and lock again.

## Checksum list: `<volume>/.finvault/manifest.json`

Written inside each image by `migrate`, so file names are encrypted with the
data. It is never stored outside the image.

```json
{
  "schema_version": 2,
  "files": {"sub/report.txt": {"sha256": "<hex>", "size": 123, "mode": 384}},
  "times": {
    "sub": {"birthtime_ns": 946684800000000000, "mtime_ns": 1672531200123456789},
    "sub/report.txt": {"birthtime_ns": 946684800000000000, "mtime_ns": 1672531200123456789}
  },
  "symlinks": {"link": "sub/report.txt"},
  "dirs": ["sub"],
  "special": []
}
```

- Paths are relative to the folder root. Volume entries (`.fseventsd`,
  `.Spotlight-V100`, `.Trashes`, `.TemporaryItems`, `.DocumentRevisions-V100`,
  `.finvault`) and the sweep archive subfolder are not listed.
- Writer: `migrate`. Readers: `verify`, `unlock` (checks it exists).
- Version 2 records creation and modification times in nanoseconds since the Unix epoch
  for every regular file and subfolder. Symlinks are checked by target. The volume root
  is excluded because macOS and the sweep can create entries there.
- `verify` still reads version 1, which has no `times` and checks no dates. A version 2
  list with missing dates is damaged. An unknown version stops `verify` with "update finvault".
- The temporary migration copy gets the source dates before comparison. The read-only
  archive can lose creation dates, so only its creation-date comparison is skipped.
  Checks of the `.plain` originals still include both dates.

## Migration markers: `<volume>/.finvault/copy-in-progress` and `migration-complete`

Both are empty, mode-600 files in a real directory inside the encrypted image,
next to the checksum list.

- `copy-in-progress`: `migrate` creates it in an empty image before copying
  anything in, and removes it at the temporary mount after its last checks, before
  the image is ever mounted at its real path. While it exists, the image has only
  been mounted at a temporary path, so its contents are a disposable copy of the
  intact original. An image is never live with the mark: if `unlock` opens one
  that still has it (its source was moved aside), it clears the mark, closes the
  image again and reports it as an unfinished copy to rename aside.
- `migration-complete`: `migrate` creates it last, after renaming the original to
  `.plain`, mounting the image at its real path and checking both copies.

Before copying, `migrate` looks at the temporary mount:

- Empty (no user entries, no checksum list, no markers): first copy.
- `copy-in-progress` present: an unfinished earlier attempt. `migrate` warns and
  refreshes the copy with `rsync --delete`, excluding the volume entries above.
- Anything else (files without `copy-in-progress`, a checksum list, or
  `migration-complete`): refused. Such an image may hold edits: a finished
  migration, an older finvault's, or one that was mounted at its real path.

The checksum list is written once the image is mounted at its real path. A failure after the mark is removed but before the image goes live leaves an image `migrate` refuses: rename it aside and init a fresh one. To start
over, rename the locked image aside and run `finvault init <name>` for a fresh image.

## Sweep archive: `<archive folder>/<archive_subdir>/`

Inside the configured `sweep.archive_folder`, so it is encrypted with that image.
No component of this path, and none of the entries below, may be a symlink.
The sweep and `restore-history` check the archive path before writing or trimming
files. `verify` leaves this folder out of both the checksum list and the folder it checks.

- `history.jsonl`: swept lines, byte-for-byte, appended without duplicates. The sweep uses these lines to find pastes left behind by an interrupted move. A missing index is normal on first use. An unreadable index blocks the sweep.
- `history-overflow.jsonl` (only after a failure): lines for other projects written during a history rewrite
  that could not go back into the shared history because its disk was full. `restore-history` merges them back.
- `paste-cache/<hash>.txt`: paste files only vaulted lines referenced.
- `file-history/<sessionId>/`: edit backups for the vault's sessions.
- `session-data/mcp-logs/<encoded project>/` contains the project's cache folder, including its
  `mcp-logs-<server>/` subfolders.
- `session-data/session-env/<sessionId>/` contains a vault session's environment folder, even if empty.
- `session-data/sessions/<pid>.json` contains a vault session's record after its process exits.
  Matching `<pid>.<hex>.key` files go beside it. Keys move first so an interrupted sweep can still
  identify the session from the shared record.

Hard links within or between `file-history` and `session-data` point to one archived copy.
Every name must be selected for archiving. A name in scratch, a live record or key, or any
other name outside the move set blocks the sweep. The sweep verifies all the links and the
contents of the archived copy before removing any source in the group.

`restore-history` leaves backups and `session-data` in the archive. Scratch folders are deleted
without an archive copy. Before each project image closes, lock checks its transcripts again
for new sessions and numbered scratch paths. Only outstanding names and paths go into
`pending-sweep.json`.

If an edit backup or a file under `session-data` already exists with different content, the new one goes
beside it as `<name>.1`, `<name>.2` and so on. A paste gets its `<hash>.txt`
name only after the source has been checked. A different paste at that name
stops the sweep so both copies can be compared.

## Interrupted moves in shared folders

During a move, `sweep.py` renames the source in place in its paste cache, backup folder,
MCP log folder, session environment or session records directory to `.finvault-move-<random>.<original name>.recover`. Very long
names omit the original name. The next sweep lists leftovers under `problems`
and leaves them in place. Compare the recovery file with the archive and any
new file at the original path. Restore missing data without overwriting a new
file, then move the recovery file out of the shared folder and retry.

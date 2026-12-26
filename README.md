# finvault

A macOS command-line tool that keeps folders inside encrypted APFS sparse bundles.
Each folder is unlocked at its original path, so programs using it see no change.
When the vault is locked, the data on disk can't be read.

- **Encryption:** macOS's built-in `hdiutil`, AES-256, APFS sparse bundles. No extra software, no kernel extensions.
- **One image per folder,** unlocked with `hdiutil attach -mountpoint <path> -nobrowse` at the folder's own path.
- **One passphrase per vault,** typed by hand at each unlock. All passphrase prompts require a terminal that can turn off echo. finvault refuses redirected passphrase input. It passes the value to `hdiutil` only through standard input (`-stdinpass`). It never appears on a command line, in an environment variable, in a file or in a log.
- **Locked mountpoints** are empty folders set to mode 000, so nothing can quietly write plain text into them.
- **Claude Code sweep:** each lock moves matching history lines, pastes, edit backups, MCP logs, session environments and stale session records into the vault. It deletes matching scratch folders.
- **Several vaults** can live on one Mac. Each has its own config, state folder and passphrase.

Lock and unlock are always run by hand. finvault installs no launchd jobs, timers or login items.

## Why

On one Mac, many programs run as you: AI coding agents working in different projects and apps,
editors, sync tools. Any of them can read any folder you can. finvault is for a folder of sensitive
files, finances for example, that should be readable only while you are deliberately working in it.

- **Locked, the data is unreadable.** It sits encrypted inside its image, and the folder itself is an
  empty mode-000 directory, so an agent that wanders in finds nothing and can't write there either.
- **Agents keep copies of what they read.** Claude Code writes your prompts, pasted text and file
  backups into files every session shares, under `~/.claude`. Locking only the folder would leave
  those copies readable from any other project. So `lock` first moves the vault's part of them into
  the vault (the sweep). `restore-history` restores history lines and pastes. File backups stay
  in the vault. You can [copy them back by hand](#recovering-a-sessions-edit-backups).
- **Only you can unlock it.** Unlock needs the passphrase typed by hand. There is no Keychain entry,
  timer or background job an agent could use to open the vault on its own.
- **Locking is safe to ask for.** `lock` refuses while anything still has files open in the vault, or
  while the sweep can't check everything it must move, rather than half-locking.

While the vault is unlocked, anything running as you can read it. finvault shortens that window;
it doesn't replace being careful about what runs while it is open.

## Requirements

- macOS with `hdiutil`, `plutil`, `rsync` and `lsof` (all built in).
- Python 3.11 or newer. No third-party packages.
- Optional: `hc`, used to list and end terminals working in the vault.

## Install

```sh
git clone <this repo> ~/src/finvault        # anywhere outside the vault
mkdir -p ~/bin
~/src/finvault/scripts/install.sh ~/bin/finvault /opt/homebrew/bin/python3
finvault --version
```

`install.sh` builds a single-file zipapp and writes it to the path you give, with the
given interpreter's absolute path as its shebang. Run it again to update. Keep the
installed tool outside the vault so it works while the vault is locked.

## Configure

```sh
mkdir -p ~/.finvault && chmod 700 ~/.finvault
cp config.example.toml ~/.finvault/config.toml
$EDITOR ~/.finvault/config.toml
```

Every command reads `~/.finvault/config.toml` unless you pass `--config <path>`.
`config.example.toml` documents every key. The essentials:

- `state_dir` (required): this vault's images, archives and temporary mountpoints.
- `[[folders]]`: `name` (the image name) and `path` (unlocked at exactly that path). Optional `size` caps the image (`"8g"`). Otherwise the cap is `size_factor` × the folder's current size, never below `min_size_gb`.
- `[sweep]`: where swept Claude Code files go and which scratchpad folders to delete.

To vault a project's Claude Code transcripts and memory too, add its folder under
`~/.claude/projects/` as another `[[folders]]` entry. Claude Code replaces each non-alphanumeric
character in the project path with `-`. Sessions started in subfolders, including in-repository
worktrees, can have separate project folders. Run `status` to find any that still need migration.

### More than one vault

Give each vault its own config and its own `state_dir`:

```sh
finvault --config ~/.finvault-work/config.toml unlock
```

finvault refuses a `state_dir` that another config already claimed (see `docs/state.md`).
Vaults never share images, checksum lists, archives or passphrases. Locking one leaves the others alone.

## Commands

Every command prints plain text when stdout is a terminal, and JSON when it is piped or captured
(scripts and agents). `--json` or `--text` picks one explicitly. Diagnostics always go to stderr.
If a filesystem error stops a command, it exits `1`. The JSON includes `ok: false`, `error`, a recovery
`hint` and the affected `path` when known. After a failed `lock`, `sweep` or `restore-history`, some work
may already have finished. Fix the reported problem and run `finvault status` to see what's left.

Only one command at a time can change a vault. A second one exits `3` and gives the running
command's process ID when available. Wait for it to finish and try again. You can still run
`status`, `verify`, `sweep --dry-run` and commands on other vaults.

```console
$ finvault status
Vault: 2 folders
  docs   UNLOCKED, 1 process busy  ~/Documents/Finances
  notes  locked (mode 000)  ~/Documents/Notes
Terminals working in the vault:
  t9 (Work / 1), busy pids 4121
Waiting to be swept: 3 history lines, 1 paste file
```

| Command | What it does |
|---|---|
| `finvault init <name>` | Create the encrypted image for a folder in `<state_dir>/images/` (mode 700). Asks for the passphrase. On the first image it asks twice (12 characters minimum). Later images must use the same one: it is checked against an existing image, locked or unlocked. |
| `finvault resize <name> <size>` | Change a closed image's cap, for example `finvault resize docs 50g`. Asks for the passphrase and reports the old and new caps in MB. |
| `finvault migrate <name>` | Hash every file, copy the folder into its image with `rsync -aE` at a temporary path, restore creation and modification times, check the copy, rename the original to `<path>.plain`, unlock the image at the real path and check both copies again. **Keeps the original.** |
| `finvault archive` | Build a read-only, encrypted, compressed image in `<state_dir>/archive/` from the folders found at each configured `<path>.plain`, check the image, recheck the originals and list them in `next`. |
| `finvault unlock` | Ask for and check the passphrase once while the mountpoints stay locked. Check each mountpoint for files and keep it at mode 000 until its image is mounted. |
| `finvault lock [--force] [--skip-sweep]` | Refuse while any process has files open in the vault (`lsof`), listing the `hc` terminals those processes run under. A terminal is matched by process ancestry (each busy pid's parents up to a terminal's pid or foreground pid from `hc get`), never by the folder it started in. `--force` ends those terminals with `hc kill`, except any terminal `finvault` itself runs under (`"self": true`). Then sweep, close every image including temporary migration and archive mounts, and set each closed folder to mode 000. See [When lock needs another step](#when-lock-needs-another-step). |
| `finvault status` | Which images are unlocked, any temporary images still mounted, busy processes, the `hc` terminals they run under, and how much is waiting to be swept. An image with plain files still at its path and no `.plain` copy shows `migrated: false` and a `next` step. |
| `finvault verify` | Check each unlocked image against the checksum list saved inside it at migration. |
| `finvault sweep [--dry-run]` | Run the sweep by itself (needs the sweep archive folder unlocked unless `--dry-run`). |
| `finvault restore-history` | Merge the swept history lines back into `history.jsonl` in timestamp order, and copy back missing paste files. A paste already there with different content is left alone and listed under `paste_files_differing`. |

Exit codes: `0` success, `1` failure, `2` usage error, `3` vault busy, `4` checksum mismatch,
`5` a shared file changed during the run, `130` interrupted while closing images.
Exit `5` can follow a partial sweep. It is always safe to run the command again.

`verify` compares against the list saved at migration, so files you edited since then
show as changed. That's expected after normal use. Along with contents, file modes, paths
and symlink targets, new checksum lists check creation dates and nanosecond modification
times of regular files and subfolders. Older lists still work without date checks.
`verify` does not check resource forks or extended attributes.

### When lock needs another step

`lock` checks the final list of attached images, including any that appeared while it was
closing others. It exits `1` if any check fails, except when busy images are the only problem.

- If you press Ctrl-C while images are closing, lock checks the closed mountpoints without reopening
  them and reports any files it finds there. It exits `130` with `interrupted: true`, `closed` and
  `still_open` in the JSON. Run `finvault lock` again to finish.
  If a required image closed first or verification is pending, unlock and lock again.
- If images stay busy after retries, they remain open. Wait a minute and run `finvault lock` again.
  Busy images alone give exit `3`. If another check also fails, lock exits `1`.
- `not_in_vault` lists configured paths without an image or with files still outside a closed image.
  Follow each entry's `next` step. Missing source paths are skipped.
- `files_outside` gives the number of entries at each nonempty closed mountpoint, even at
  mode 000. For an original folder, finish migration. For a migrated folder, [move the files
  aside before unlocking](#daily-routine).
- `not_mode_000` lists configured images still attached and closed folders that could not be
  set to mode 000. Check `finvault status` and the folder paths. Resolve any `files_outside`
  first, then run `finvault lock` again.
- `mnt_leftovers` lists unexpected entries under `<state_dir>/mnt/`, even empty directories left
  after a temporary image closes. Inspect them and move them somewhere safe before retrying.
  Lock never deletes these entries.
- `written_while_locking` lists history lines, pastes, edit backups, MCP logs, session environments
  and records, scratch folders or temp files found after the images closed, and any paths that
  couldn't be checked (`unreadable`). A new backup, environment or record also counts if its session
  can't be traced to a different project. Close the writer, unlock and lock again. Check unidentified
  files by hand before moving them.
- If a vault session's transcript folder is outside the vault, `traces_outside` lists it after
  closing. Add it to the config, then run `init` and `migrate` for it.
- On an already closed vault, `traces_outside` reports outstanding traces. Lock remembers names and
  paths in [pending-sweep.json](docs/state.md) so it can check them even with the archive closed.
  If a project alias disappeared during lock, restore it so the sweep can verify the project again.
  Unlock, then lock to sweep the traces. If the archive folder still needs migration, follow the hint first.
- With the sweep enabled, if an image is mounted away from its configured folder, `lock` closes it
  and reports the configured path under `traces_outside.unverified` with exit `1`.
  A closed retry also reports `unverified` if a previous lock stopped before it could finish checking
  the shared files. Fix the reported problem, then run `finvault unlock` followed by `finvault lock`.

## Moving a folder into the vault

Before copying, `migrate` checks that the temporary folder is a mountpoint and that
`hdiutil` lists the intended image there. If either check fails, the original stays in place.

1. Quit every program using the folder.
2. `finvault init <name>`
3. `finvault migrate <name>`. The original stays at `<path>.plain`.
4. Repeat for each folder, then run `finvault archive` for a one-time encrypted copy of the originals.
5. Once you've checked everything works, delete only the originals listed by the verified archive. finvault never deletes them.

If two originals share a name, such as `one/Docs.plain` and `two/Docs.plain`, the archive can't hold
both. Make separate encrypted backups by hand and verify each copy. Renaming just a `.plain` folder
makes `finvault archive` skip it.

`migrate` refuses hard-linked files and lists their names. Replace extra names with
copies or symlinks before migrating. A hard link outside the folder would keep the
original data readable even after you removed `.plain`.

Before `migrate` or `archive`, stop programs using sockets or named pipes and remove
those entries once you know the programs can recreate them. Move device files aside.
Unlock any Finder-locked files or folders first. The read-only archive preserves file
contents but can lose creation dates. Keep the original if those dates matter for recovery.

If a copy stopped at the temporary mountpoint, run `finvault migrate <name>` again.
It warns before refreshing the unfinished copy with `rsync --delete`, which removes
stale files from the image. An image that was ever open at its real path is protected. To migrate again after
rollback, rename the old `<state_dir>/images/<name>.sparsebundle` aside while locked,
then run `finvault init <name>` to create a fresh one.

Keep programs that write to these folders closed until the checks finish. If
`migrate` or `archive` reports a mismatch (exit `4`), keep both copies and compare
the listed files. Changes in `.plain` may be newer than the image or archive.

### When a folder outgrows its image

The sweep archive shares its folder's space, and projects images can fill as transcripts grow.
Check free space on the Mac too. To raise the cap, lock the image and run `finvault resize docs 50g`,
substituting the folder name and a larger total size. Use a positive whole number followed by
`m`, `g` or `t`. The command leaves the image closed and refuses sizes below the minimum macOS
reports for its contents. The JSON fields `old_size_mb` and `new_size_mb` give the measured caps.
Editing the config affects future image creation only.

If a full archive prevents locking, quit programs using the vault and run these commands in order.
The skipped sweep leaves traces outside the vault until the final lock succeeds.

```sh
finvault lock --skip-sweep
finvault resize docs 50g
finvault unlock
finvault lock
```

If the first `migrate` ran out of room during the copy, resize the closed image, then retry
`finvault migrate docs`. The original stays at its path until the copy passes verification.

## Daily routine

```sh
finvault unlock      # one passphrase prompt
# ... work ...
finvault status      # anything still busy?
finvault lock        # refuses while busy; --force ends hc terminals in the vault
```

Both `migrate` and `unlock` keep the empty mountpoint at mode 000 during attachment.
If `lock` reports files at a closed mountpoint, those files are outside the vault and
block `unlock`. For an unmigrated folder, follow [Moving a folder into the vault](#moving-a-folder-into-the-vault).
For a migrated folder, quit the program writing there and confirm with `finvault status` that
the image is closed. Set the closed folder to mode 700 if needed and rename it to an unused
name beside it. Run `finvault unlock` to recreate the mountpoint. Compare the files in the
renamed folder with the unlocked copies and move them in without overwriting newer edits.

## The sweep

Claude Code writes some files shared by every session, so they can't live in an image.
At each lock, finvault moves the vault's part of them into `<archive folder>/<archive_subdir>/`
inside the vault:

- `history.jsonl`: lines whose `project` is a vault folder or sits under one. The remaining lines are written back atomically (temp file, fsync, rename). If the file changes before the rename, `lock` retries and skips lines already archived. A line another session appends in the instant of the rename is read back from the old file and sorted into the archive or the new history. finvault defers Ctrl-C and SIGTERM until it has saved those lines.
- `paste-cache/<hash>.txt`: files referenced only by the moved lines, or by lines already in the archive (so a paste left behind by an interrupted sweep is found again).
- `file-history/<sessionId>/` holds edit backups for vault sessions.
- `session-env/<sessionId>/` holds each vault session's environment.
- `sessions/<pid>.json` and its `<pid>.<hex>.key` files move together for vault sessions whose process has stopped. A live process's record and keys stay in place with a warning. Quit the process and sweep again.
- `~/Library/Caches/claude-cli-nodejs/<encoded project>/` holds a project's MCP server logs. Set `sweep.caches_dir` to override the cache root. The other stores default to paths under `sweep.claude_dir` (`~/.claude`).

For hard-linked backups, logs, environments, records and keys, the sweep checks that every name
is eligible to move. It copies the file once and verifies all links in the archive before removing
the sources. A link to another project's files or to a running session's record or key blocks the sweep.

finvault identifies sessions by their `<sessionId>.jsonl` transcripts in vaulted project folders.
It also checks folders whose encoded names match a vault path or start with that name and a dash.
The paths `work-a/Docs` and `work_a/Docs` encode alike, as do `Docs/sub` and `Docs-sub`. For each
matching folder, finvault checks each transcript's `cwd` even if the folder is in the vault.
If a vault session's transcript folder is outside the vault, `status` warns and `lock` sweeps
the matching stores, closes the images and exits `1`. Add the reported folder to the config,
then run `init` and `migrate` for it. The sweep leaves transcripts in place.

The sweep moves a project's entire MCP log folder only when all its transcripts identify this
vault. It leaves other projects' folders untouched. If the transcripts are missing, inconclusive
or point to projects both inside and outside the vault, `status` lists the folder under `problems`
and `lock` leaves the images open. Check the transcript paths or separate the files by project
before locking again.

Scratch folders are **deleted without a backup**. In the older layout, `scratch_globs` matches names
directly under `scratch_root`. A match that also encodes a vault path or possible subfolder must
pass the same ownership check as MCP logs. In the newer layout, the sweep reads vault session
transcripts for paths under `<scratch_root>/s/<digits>/` while unlocked. It deletes only the numbered
folders those records identify, even when no globs are set. Other numbered folders stay in place.
Only real directories are deleted. A matching file or symlink is left alone with a warning.
A symlink at `scratch_root` or at the `s` folder needed for a match blocks the sweep.
Check `status` or `sweep --dry-run` for counts.

The sweep covers the stores listed above. It leaves shell snapshots, debug logs, plans, todos and
the image cache alone. `restore-history` restores only history and pastes. See [the archive layout](docs/state.md)
for the other files.

The sweep follows symlinks when matching project paths, including a symlinked `claude_dir`.
It treats composed and decomposed Unicode names as equivalent and respects each volume's case
sensitivity. If a folder is gone, it compares the missing part of the path from the nearest
existing parent. During `lock`, it remembers the project paths it matched so it can also check
for late writes after the images close.

`status` and `sweep --dry-run` skip empty mode-000 projects mountpoints whose images are closed.
Unlock the projects folders for a complete session count and before running the sweep.

`lock` plans the sweep again after each pass and closes the images only once nothing is left to move.
The totals include work completed before a retry. If a file keeps changing, `lock` leaves the images
open and reports partial progress under `sweep`, including individual backups moved from unfinished
sessions (`file_history_files`) and individual MCP log, environment, record and key files moved
(`session_data_files`). If a source changes again after its archive copy is saved,
`copies_retained` counts the copies kept while finvault retries the move.
It also refuses to close anything while the sweep can't check everything it must move: a projects,
`file-history`, `paste-cache`, session, MCP log or scratch folder it can't read, a `file-history` session that is a symlink,
a hard-linked `history.jsonl` or paste, a file with a link outside the sweep, or a temp file a killed history rewrite or
paste restore left behind (`.history.jsonl.*.tmp`, `paste-cache/.finvault-*.tmp`). The reasons are listed under `problems`; fix them, or
use `lock --skip-sweep` to close without sweeping. After skipping, run `finvault unlock` and then
`finvault lock`. An ordinary lock with the images still closed reports the skipped sweep as `unverified`.
An unreadable archive history can hide pastes left by an interrupted sweep. It blocks the sweep,
as does a symlink in place of a paste to be moved. If a damaged history line mentions a vault path,
`lock` reports its line number under `problems`. Repair the line and lock again.
Before each pass, `lsof` checks the session backup, environment and MCP log folders to be moved,
as well as each selected session record and key. An open file stops the sweep with exit `3` and the process listed under `busy`. Quit the process and try again.
finvault copies each file privately, renames the source beside itself and checks that it still
matches the file it copied. Only then does it link the copy into the archive without following
a symlink at the destination, sync the folder and remove the renamed source.
If a move leaves a `.finvault-move-*.recover` file, the next sweep lists it under `problems`.
Compare it with the original path and the archive, recover any missing data, then retry.
If a different paste already occupies the same archive name, the sweep keeps both files in place
and asks you to resolve the conflict.
A half-written last line in the archive (from a full disk, say) is cut before the next append.
If the archive fills up while saving lines written during the history rename, those lines go back into
`history.jsonl`, so the next sweep finds them.
If the main disk fills up instead, finvault rolls back a partial append and saves the other projects'
lines in the vault for `restore-history`.
Before each rewrite of `history.jsonl` (and before `restore-history`), `lsof` checks who has it open.
A process that keeps it open, rather than opening, appending and closing, would go on appending to the
replaced file and lose those lines, so the sweep refuses with exit `3` and lists it under `busy`.
`status` shows such processes as `history_holders`.
Claude Code opens, appends and closes the file for each entry, so this doesn't block `lock` in normal use
(checked with `lsof` against 42 running sessions while the file grew).
Both the sweep and `restore-history` require a real archive folder inside the unlocked image with no symlink on the way.
If `restore-history` can't list the archived pastes, it exits `1` and reports how many lines it restored.
Fix the folder permissions and run it again. It skips lines already restored.
`migrate` refuses a folder that already holds an entry named `archive_subdir`, which is reserved for the sweep.

### Recovering a session's edit backups

`finvault restore-history` restores history lines and pastes only. Rewind checkpoints
stay in `<archive>/file-history/<session>/`, where `<archive>` is the unlocked sweep archive
folder including `archive_subdir`. To restore one session, quit Claude Code, unlock the vault
and copy that session's folder to `~/.claude/file-history/<session>/` (or the corresponding
folder under your configured `claude_dir`). Create the parent folder if needed. If the session
already has backups there, compare them and copy only missing files. These copies are
readable outside the vault until the next sweep.

## Rollback

1. **Save any changes since migration.** Run `finvault unlock` if needed and copy new or edited
   files to a safe place. The originals and the archive may predate those changes.
2. **If this is the sweep archive folder**, save its swept data while the image is open.
   To restore history lines and pastes, use `finvault restore-history`. [Copy any needed backups by hand](#recovering-a-sessions-edit-backups).
3. **Close the image.** Run `finvault lock`. If you want to leave restored history outside
   the vault, use `finvault lock --skip-sweep` instead. Confirm the image is closed with
   `finvault status`, then remove the empty mountpoint with `rmdir <path>`.
4. **Restore the original and reconcile your edits.**
   - If you kept `.plain`, rename `<path>.plain` back to `<path>`.
   - Otherwise attach the archive (`hdiutil attach -readonly -stdinpass <state_dir>/archive/plain-….dmg`),
     copy the folder back and check it. With one `.plain` folder, its contents are at the archive root.
     With several, each folder sits at the top level under its `.plain` name.
5. **Retire the folder.** While its image is closed, rename `<state_dir>/images/<name>.sparsebundle`
   aside. Keep it in case it holds newer edits. Remove that folder's `[[folders]]` entry from the config.
   If it was the sweep archive folder, set `[sweep]`'s `archive_folder` to another migrated vault folder.
   If this was the last folder, retire the config too.

**If the passphrase is lost, the data is gone.** Keep it in a password manager.

## What it protects against

- **Protected:** while locked, the images hold no plain text, and every mountpoint is an empty mode-000 folder. Other programs and agents running as you can't read the vault.
- **Not protected:** while unlocked, anything running as you can read the vault.
- **Known limits of the sweep:** a process that opens `history.jsonl` after the `lsof` check and keeps it open across the rename (a window of milliseconds) loses what it appends afterwards. A process that opens a backup or session file after its check can likewise lose writes it makes after removal.
  Lines appended during the history rename can be lost if both disks are full, or if a crash,
  power loss or SIGKILL stops finvault between the rename and saving those lines.
- The sweep copies only file contents, mode and timestamps for backups, pastes, logs and session data. Resource forks and extended attributes are lost.
- A paste that becomes shared during the history rewrite moves into the vault. When two vaults share a paste, only the vault that holds the file can restore it on its own.
- By default, finvault sizes an image from the folder's current disk usage. Sparse files and folders that grow past the cap may [need a larger image](#when-a-folder-outgrows-its-image).
- **Out of scope:** a process that can already write inside the unlocked vault can swap a folder in the sweep
  archive for a symlink while a file is being moved, and send that file outside the vault. Copies already elsewhere (cloud services, git remotes, email) are out of scope.

## Agent skill

[The finvault skill](skills/finvault/SKILL.md) helps an AI agent working on a Mac
with a vault recognise locked folders, explain status, leave unlocking and
locking to the human, and ask the human whether to lock once its vault work is done. It is for vault users, not finvault development.

To install it yourself, run the appropriate commands from this repository:

```sh
# Claude Code
mkdir -p ~/.claude/skills
cp -R skills/finvault ~/.claude/skills/
# Codex
mkdir -p ~/.codex/skills
cp -R skills/finvault ~/.codex/skills/
```

Alternatively, symlink this repository's absolute `skills/finvault` path into the
appropriate skills directory. Keep the skill outside the vault so it is available
while locked. These are human installation steps; agents must not run them.

## Development

```sh
python3 -m pip install -r requirements-dev.txt
scripts/check.sh     # ruff, ruff format, pyright, shellcheck, tests: the same gates as CI
```

- The tests build all their data in temp folders and never touch `~/.claude` or `~/.finvault`.
- `hc` is always faked in tests.
- `tests/test_hdiutil_integration.py` creates, attaches and detaches real throwaway encrypted images in a temp folder. It runs on macOS, including CI's macOS runner. Set `FINVAULT_SKIP_HDIUTIL=1` to skip it.
- State file formats are in `docs/state.md`.
- Agents working on this repo: read [AGENTS.md](AGENTS.md) first.
- For secret scanning before commits: `pip install pre-commit && pre-commit install`.

## License

Apache License 2.0. See [LICENSE](LICENSE).

# Changelog

## 0.1.26 — 2026-12-25

### Added

- `finvault resize <name> <size>` changes a closed image's size cap (finding 21 from the Codex review of 0.1.15, finding 6 from the Claude review). It checks the image's limits first and refuses a cap below what the image already holds. Errors from a full image now point to it.

### Fixed

Findings 7, 13 and 15 from the Claude review of 0.1.15. Each has a regression test that fails on the old code.

- Swept edit backups that were hard links to each other were refused even when every name was being moved. Hard links are now kept when all their names move into the vault; a link to a file outside the sweep still blocks the move.
- `status` misdescribed folders waiting to be migrated, and sweep previews warned about closed, protected project folders. Both now report only what needs action.
- Ctrl-C during `lock` could leave a closed folder's mountpoint open and drop the pending check. Closed mountpoints are now set to mode 000 first, the pending check is kept, and `lock` reports which images closed and which are still open, exiting 130.

## 0.1.25 — 2026-12-25

### Fixed

Findings 1, 2 and 18 from the Claude review of 0.1.15. Each has a regression test that fails on the old code.

- Sessions started in a vault subfolder or a worktree were missed, so their edit backups stayed outside. The sweep now also finds sessions by the working folder their transcript records. A transcript folder for such a session that isn't inside a vault is reported, and `lock` exits 1 after closing.
- Scratch folders in the numbered `s/<id>` layout were never cleaned. Those a vault transcript names are now counted and deleted; other numbered folders are left alone.
- MCP server logs, per-session environment folders and session process records were left outside. Matching ones are now archived under their keys; a record whose process is still running is warned about and left in place.
- Two project paths that Claude Code encodes to the same folder name (`/work-a/Docs` and `/work_a/Docs`) could have one project's MCP logs and scratch folders swept into the other's vault. Those stores now move only when every transcript in the folder belongs to this vault; mixed or missing evidence is a `problem` and `lock` keeps the vault open.

## 0.1.24 — 2026-12-25

### Fixed

Findings 5, 9, 10, 16 and 17 from the Claude review of 0.1.15. Each has a regression test that fails on the old code.

- During `migrate` and `unlock` the empty mountpoint was writable until the image mounted, and a file written there was hidden under the mount. The mountpoint now stays at mode 000 until the image is attached. Files left outside the vault are reported under `files_outside` even when the folder is at mode 000, with the steps to move them in.
- Special files (sockets, devices, FIFOs) and Finder- or system-locked entries are refused before `migrate` or `archive` instead of failing midway. Recovery advice is corrected for a full or protected image, a damaged checksum list, a partial unlock and an unmigrated sweep folder.
- `migrate` lost creation dates and the nanoseconds of modification times. Both are now kept, and checksum lists (schema 2) record and verify them; schema 1 lists stay readable. The README notes that the sweep archive keeps no creation dates.
- The rollback message and README now explain how to keep the image, take a rolled-back folder out of the config and pick a new sweep archive folder.
- The README said `restore-history` puts edit backups back; it restores history lines and pastes. It now explains how to copy a session's backups back by hand.
- A closed retry forgot which project folders matched the vault when a folder alias had vanished and the folder was at mode 000. Known matches are now kept until they can be checked again.

## 0.1.23 — 2026-12-25

### Fixed

Findings 1, 2, 3, 6, 7, 26 and 29 from the Codex review of 0.1.15. Each has a regression test that fails on the old code.

- `lock` and `status` ignored the vault's own images left open under the temporary mount folder (an interrupted migration, a busy sweep archive), so `lock` could report success with one still attached. Both now include them; `lock` closes them and checks the final list of attached images, including any that opened while it was closing. Images from another vault are left alone.
- A folder named in the config but not yet migrated, or initialized and still holding its files, was reported as locked. `lock` now lists it under `not_in_vault` with its path and the next step (`init`, `migrate` or `unlock`) and exits 1; a mode-000 folder with entries is not taken as locked, and a source it can't inspect fails closed.
- Entries left under the temporary mount folder by an interrupted run were ignored. They are listed under `mnt_leftovers`, never deleted, and keep `lock` from reporting a clean close.
- Pastes, backups and unreadable paths found after closing were forgotten by the next `lock`, which then reported clean. They are now saved in `pending-sweep.json` (names and paths only, mode 600) until an unlocked sweep clears them; after `--skip-sweep` the next lock asks for an unlock first. See docs/state.md.
- A session that started while the images were closing could leave edit backups outside. `lock` now compares the backups before and after, reports new ones under `written_while_locking`, and leaves any whose owner it can't tell in place.
- A detach that stayed busy after every retry exited 1. Busy-only failures now exit 3 and the text leads with the images still open; any other failure still exits 1.
- A `lock` that stopped partway through its checks after closing, or that closed a configured image attached at another path without sweeping, let the next closed `lock` report clean. `lock` now saves an `unverified` requirement before the first detach, and only an unlocked sweep that finishes its checks clears it.

## 0.1.22 — 2026-12-25

### Fixed

Findings 10 (option A), 11, 19 and 27 from the Codex review of 0.1.15 (with Claude review findings 11 and 12). Each has a regression test that fails on the old code.

- The sweep deleted a moved backup by name after checking it, so a replacement saved in between was deleted uncopied, and a writer that still had the file open lost its bytes. `lock` now refuses (exit 3) while a process has a session's backups open, and claims each source under a recovery name, confirms it is the exact file copied, and only then removes it; otherwise it renames it back and moves it again. Leftover recovery names are reported at the next run, never deleted unchecked.
- A paste that changed during its copy left the partial copy under its final name and the full one as `.1`, and `restore-history` brought back the partial one. A copy now gets its final name only once the source is confirmed unchanged.
- Ctrl-C or a termination signal between the history swap and saving the late lines lost those lines. Both signals are now held off for that stretch and delivered afterwards. The README lists a crash or power cut in that window as a known limit.
- Exit 5 said "nothing was changed" after an earlier pass had already moved lines, and a retried `lock` reported only its last pass. Totals now add up across passes, and exit 5 says what was moved before the file kept changing ("partly swept: …; run finvault lock again to finish").

## 0.1.21 — 2026-12-25

### Fixed

Findings 8, 9, 13, 14, 15 and 22 from the Codex review of 0.1.15. Each has a regression test that fails on the old code.

- An unreadable sweep archive history, paste cache or `history.jsonl` was read as empty, so `lock` could close with a paste left by an interrupted sweep still outside. Any read failure other than "doesn't exist yet" is now a `problem`: `lock` refuses before closing anything, and `status` lists it ("can't read … Fix its permissions, then lock again"). `restore-history` reports pastes it couldn't restore and exits 1.
- A history append that failed partway left a fragment that glued the next prompt onto a broken line, which the sweep skipped. A short append is now cut back, and a damaged line that mentions a vault folder's path is a `problem`, before and after closing.
- A symlinked paste was "moved" as a link while its text stayed outside; it's now refused before history is rewritten, naming the link.
- `restore-history` could trim a file through a symlinked archive folder; it now checks the whole archive path first.
- Scratch cleanup deleted any matching entry, files included, and followed a symlinked `scratch_root`. It now deletes only real directories, warns about other matches and refuses a linked root.
- The README lists three deferred limits: the sweep keeps only file contents, mode and times of backups and pastes (no resource forks or extended attributes); a paste that becomes shared in the split second of the history rewrite is moved into the vault, and two vaults can't each restore one shared paste; images are sized at `init`.

## 0.1.20 — 2026-12-25

### Fixed

Finding 5 from the Codex review of 0.1.15. Each case has a regression test that fails on the old code.

- The sweep compared history `project` paths with the vault folders as text, so a line recorded under another spelling of the same folder (different capitalization on a case-insensitive volume, the other Unicode form of an accented name, or a symlink) wasn't swept, and `lock` exited 0 with the prompt and its paste readable outside. Paths are now matched by what they point to on disk: symlinks resolved, case ignored when the volume ignores case, Unicode forms treated as equal, and folders that no longer exist compared from their nearest existing parent.
- With `~/.claude` (or its projects folder) reached through a symlink, a vault session's edit backups weren't found. Session discovery now uses the same matching.
- The after-close check uses the identities captured before closing, so an alias that disappears as the images close still counts as the vault.

## 0.1.19 — 2026-12-25

### Fixed

Finding 3 from the Codex review of 0.1.15 (parts 1 and 2). Each has a regression test that fails on the old code.

- Two finvault commands could run on one vault at once: a `lock` during a `migrate` closed the temporary image under the copy, so `rsync` wrote the files into a plain folder in `<state_dir>/mnt`, and an `unlock` racing a `lock` could leave a folder open while `lock` exited 0. Every command that changes state (`init`, `migrate`, `archive`, `unlock`, `lock`, `sweep` without `--dry-run`, `restore-history`) now holds an exclusive lock on `<state_dir>/command.lock`, or refuses with "another finvault command is running on this vault (pid N); wait for it to finish" (exit 3). `status` and `sweep --dry-run` take no lock.
- `migrate` now confirms its temporary path really is the mounted image before copying anything into it.
- `lock`'s final check covers every image of the vault that is attached when it finishes, including one that appeared while it was closing others.
- A test that simulated "no terminal" by failing every `os.open` now fails only the `/dev/tty` open `getpass` uses.

## 0.1.18 — 2026-12-25

### Fixed

Findings 20, 28 and 30 from the Codex review of 0.1.15 (with Claude review findings 8 and 14). Each has a regression test that fails on the old code.

- A disk-full or permission error ended in a Python traceback with no JSON, no hint and no word on whether a sweep had got partway. finvault now reports it like any other error: exit 1, JSON with `ok: false` and the path when known, and a hint by cause ("free up disk space on the volume containing …", "fix the permissions on …"). `lock`, `sweep` and `restore-history` add that part of the work may have finished and to run `finvault status`.
- Two warnings from failed `hc ls` and `hc get` calls printed `hc`'s text raw, so control characters reached the terminal. They now go through the same escaped warning path as everything else.
- `archive`'s refusal for two folders with the same name said to "rename one folder", which made the next run skip that folder and still say to delete the `.plain` folders. It now says to archive those folders separately by hand, and the success message names exactly the `.plain` folders it verified: "delete these .plain folders once you are sure: …".

## 0.1.17 — 2026-12-25

### Fixed

Findings 23 and 24 from the Codex review of 0.1.15. Each has a regression test that fails on the old code.

- `unlock` set every closed folder writable before asking for the passphrase, so anything writing there during the prompt wrote plain text to disk, and a cancelled prompt left such a folder writable without a word. It now asks for and checks the passphrase while every folder is still mode 000, then opens each folder only right before attaching its image. On any failure or Ctrl-C the folder is set back to 000, and files written into it meanwhile are named in a warning ("they're outside the vault"), never deleted.
- Passphrase prompts fell back to reading possibly echoed standard input when no terminal was available, so a script or agent could pipe a passphrase in. They now refuse: "the passphrase must be typed at a terminal; run finvault <command> in a terminal window".

## 0.1.16 — 2026-12-25

### Fixed

Findings from two adversarial reviews (Codex and Claude) of 0.1.15, for `migrate` and `archive`. Each has a regression test that fails on the old code.

- A second `migrate` after a rollback copied the old files over an image that held newer edits, and its check passed because it compared against the old source. `migrate` now writes a `migration-complete` marker inside the image at the very end, and refuses an image that has one (or an older image with a checksum list): "this image already holds a migrated copy; rename it aside and run finvault init for a fresh one". The checksum list's temporary file gets a unique name and is never written through a symlink.
- A retry after a failed `migrate` could never succeed: the copy never removed files the source no longer had. `migrate` now marks an image `copy-in-progress` before copying into it and clears that mark at the temporary mount, after its last checks, so an image is never live with it. `unlock` clears the mark on an unfinished copy it opens, closes it again and says to rename it aside. Only an image with the mark is refreshed on retry (with `rsync --delete`, keeping macOS volume entries and finvault's own metadata), so a refusal before handoff (a program opening the folder during the copy, a busy close) can be retried, and an image that was ever open at its real path is never overwritten, even if its checksum list failed to save.
- A file edited during `migrate`'s final check could leave the newest version only in `.plain` while `migrate` and `verify` reported success. `migrate` now records each file's identity and times while hashing, stops before the rename if anything changed during the copy (so a retry is clean), renames the original before its last check, and compares both `.plain` and the image against the first list. When either changed it keeps both, exits 4 and says which is newer, without advising deletion. `archive` rechecks every `.plain` folder after building the backup.
- `migrate` turned hard links into separate files, and an outside name for one could keep the original readable. It now refuses hard-linked files before copying, lists them, and says when a name outside the folder would stay readable.
- The README's rollback starts by copying out anything changed since migrating, and says `verify` checks contents only, not resource forks or extended attributes.

## 0.1.15 — 2026-12-24

### Fixed

- On a vault set up but not yet migrated, `status` and `lock` said to "unlock, then lock" to sweep the vault's history lines, which does nothing while no image exists. When the sweep's archive folder has no image, the hint now names that folder and says to run `finvault init` and `finvault migrate` on it, then `finvault lock`. Text output from `lock` no longer repeats the hint in its `traces_outside` heading; the warning on stderr carries it.

## 0.1.14 — 2026-11-17

### Fixed

Findings from a third adversarial Codex review, of 0.1.11 plus the text output. Each has a regression test that fails on the old code. Its two text-output findings (control characters, mixed `--json`/`--text`) shipped in 0.1.13.

- A line for another project written during the history rename was lost when only the main disk was full: the fallback covered vault lines only. Such lines are now parked inside the vault in `history-overflow.jsonl` (a half-written line there is cut before the next append), and `restore-history` merges them back.
- A vault paste put back in the paste cache while the images closed went unnoticed. The after-close check now also looks for the vault's pastes, from the final plan and from vault lines still in the shared history, and for leftover temp files. A paste cache or history folder it can't read is reported under `unreadable`, never taken as empty. A paste another project's lines use when the check runs is shared, not a vault trace; every paste the vault's lines name is kept for the check, so one whose sharing ended during the close is still caught. A folder that is itself inside the vault (a paste cache kept in a vault folder, say) is never reported as unreadable.
- `lock` on a vault that was already closed reported success without looking at anything. It now checks the shared files and reports traces it finds under `traces_outside` (exit 1, "unlock, then lock to sweep them"), unless `--skip-sweep`. `not_mode_000` now covers every closed folder whose path holds anything but a mode-000 directory (a plain file, a symlink, another mode), as well as every folder closed in that run that wasn't set to 000, even while `hdiutil info` still lists its image. `lock` no longer follows a symlink at a vault path when setting mode 000, which could have changed the mode of the folder it points to.
- With the whole Claude Code projects folder in the vault, no session was found, so every session's file-history stayed outside. Every project folder in it is now read for sessions; one that can't be read, or is a symlink, makes the sweep incomplete.
- A failure while preparing a mountpoint during `unlock` (a permission error, Ctrl-C) left mountpoints already prepared writable, and showed a traceback. Preparation now runs inside the same cleanup as the prompt and attach: a filesystem error is reported under `failed`, and every folder it touched that did not unlock goes back to mode 000.

## 0.1.13 — 2026-11-16

### Added

- Plain-text output for people. Every command prints readable text when stdout is a terminal (`src/finvault/render.py`): folders and their state, busy processes and terminals, what was swept into the vault, which scratch folders were deleted (they are not kept), what failed and what to do next, with paths under your home shown as `~`. When stdout is piped or captured, the JSON is unchanged, so scripts and agents keep working. `--json` and `--text` pick one explicitly, before or after the command.
- Text output escapes control and bidirectional characters from paths, process names, terminal labels and messages (shown as `\x1b`, `\u202e` and so on), so a hostile name can't clear the screen or forge a line. Warnings and errors on stderr are escaped the same way. `--json` and `--text` given on opposite sides of the command are refused. Both found by the third adversarial review.
- The agent skill now always runs `finvault status --json`, since an agent in a terminal would otherwise get text; `tests/test_skill.py` checks every `status` it names asks for JSON.

## 0.1.12 — 2026-11-16

### Fixed

- The real-image integration test failed now and then with "Resource busy" on detach, and longer retry budgets (0.1.8, 0.1.9) never helped. The diagnostics added in 0.1.9 showed why: a root `lsof` found nothing holding the volume when `lock` gave up, so the busy state was brief. The test built its dependencies with the fakes' no-op `sleep`, so all of `lock`'s retries ran in the same instant. The test now uses real sleeping, as `lock` does on a real Mac. No change to `finvault` itself.

## 0.1.11 — 2026-11-16

### Added

- Agent skill Step 7, "Finish work that used the vault". When an agent finishes work that read or wrote a vault folder, it leaves the vault and closes what it owns (as in Step 4), runs `finvault status`, and ends its reply by asking the human whether the vault should be locked now. It names any busy terminals, which would make `lock` refuse or be ended by `--force`. The human runs `finvault lock`; the agent never does, and never phrases the question as an offer. The router preamble names this as the one required chain. `tests/test_skill.py` now checks the chain points at that step, that the step asks rather than offers, and that every `finvault` command other than `status` appears only as the human's to run or in a never-rule.

## 0.1.10 — 2026-11-16

### Added

- An agent skill, `skills/finvault/SKILL.md`, for AI agents working on a Mac with a vault: recognise a vault folder, leave a locked one alone and ask the human to unlock it (never touching the passphrase or permissions), explain `finvault status` in plain words, leave the vault before the human locks, and relay a failed `lock` without retrying with `--force` or `--skip-sweep`. The agent runs only `finvault status` itself. `tests/test_skill.py` checks every command and flag it names against the real parser, and every JSON key it names against the code. The README says how to install it for Claude Code and Codex (issue #6).

## 0.1.9 — 2026-11-16

### Fixed

- A busy detach still failed on CI after 0.1.8's five 1 s retries (run 43905069899): something not visible to a non-root `lsof` held the freshly migrated volume for longer, most likely Spotlight indexing it (unconfirmed). `lock` now keeps trying for up to 30 s (15 tries, 2 s apart), warns once that it is waiting, and its final hint says the volume may still be being indexed. On a `lock` failure the integration test now also prints the loop cycle and the running Spotlight processes, to confirm or rule out the cause.

## 0.1.8 — 2026-11-16

### Fixed

- `lock` failed with "Resource busy" when macOS still held a volume for a moment after the last process using it had exited, even though `lsof` showed nothing open. A busy detach is now tried up to 5 times, 1 s apart, looking the device up again each time; it is never forced. This was also the cause of the mode-700 folder seen on CI after 0.1.6: that detach failed as busy, the volume unmounted moments later, and the folder was skipped. The integration test's new output (0.1.7) showed it (run 43901948034).

## 0.1.7 — 2026-11-16

### Fixed

- `lock` could leave a closed folder at mode 700 instead of 000. It set mode 000 only on folders `hdiutil info` no longer listed, and skipped the rest silently. Seen once on CI right after the 0.1.6 merge (`test_full_lifecycle`, run 43897752487) and not reproduced locally in 25 attach/detach cycles. `lock` now polls `hdiutil info` for up to 5 s until the closed images leave it, and a folder that still can't be set to 000 is listed under `not_mode_000` with exit 1. The integration test now checks `lock`'s exit code and prints its output on failure.

## 0.1.6 — 2026-11-16

### Fixed

Findings from a second adversarial Codex review, of 0.1.4. Each has a regression test.

- Lines appended during the history rename were lost when the archive was full. They now go back into `history.jsonl` for the next sweep, and the error is still reported. The history and archive writes are each tried even when the other fails, so a full main disk can't keep the vault's late lines from the archive.
- Ctrl-C while `restore-history` wrote its temp file left vault lines in `.history.jsonl.*.tmp` outside the vault. The temp is now removed on any interruption, and the sweep lists a leftover one under `problems` (a killed process can't clean up). The same goes for a paste restore's `paste-cache/.finvault-*.tmp`.
- A paste or backup with a second hard link kept its contents under the other name after the sweep. Such files are now refused, like a hard-linked `history.jsonl`.
- `lock` reported success when a backup for a vault session, or a matching scratch folder, was written while the images closed. The check after closing now covers history, backups and scratch, and reports them under `written_while_locking`; a folder it can no longer read counts as `unreadable`, not empty. `history_lines_written_while_locking` is kept.
- When an identical copy was already in the archive, the source was deleted even if that copy changed right after the comparison. The copy must now be unchanged after its folder is synced.
- A failed paste restore left a partial file that later runs skipped forever. Pastes are now restored through a temp file and a link, and a paste already there with different content is listed under `paste_files_differing`.

### Not fixed

- A process that can write inside the unlocked vault can swap an archive folder for a symlink mid-move. That needs every file operation rewritten around open folder handles; the README lists it as out of scope.

## 0.1.5 — 2026-11-16

### Fixed

- A process that kept `history.jsonl` open across a sweep went on appending to the replaced file, and those lines were lost. Before each rewrite (and before `restore-history`), `lsof` now checks the file; a holder still there after three looks 0.2 s apart makes the sweep refuse with exit 3 and the holders under `busy`. `status` lists them as `history_holders`. A sweep that doesn't rewrite history (only scratch folders, say) is not blocked. The README states the remaining window: a process that opens the file after the check and holds it across the rename.

## 0.1.4 — 2026-11-16

### Fixed

Findings from an adversarial Codex review of 0.1.3, each with a regression test.

- `lock` closed the vault after a sweep that could not read a projects, `file-history`, `paste-cache` or scratch folder, leaving those traces outside. The sweep now lists such sources under `problems`, and `lock` refuses to close anything until they are fixed (or `--skip-sweep` is used).
- A `file-history` session that was a symlink was followed, moving files from elsewhere into the vault. It is now refused, never followed.
- A `history.jsonl` with a second hard link kept its old lines under the other name after a sweep. It is now refused.
- A full disk part way through an archive append left half a line that the retry glued onto the next one. The partial line is now cut before every append and before `restore-history`.
- A failed folder sync right after the history rename lost lines appended during the rename. They are now read back and saved before the error is raised.
- Moving a paste or backup copied through a symlink placed at the destination, and deleted a source written to during the copy. Files are now copied into a new private file and linked in without replacing or following anything, and the source is deleted only if it is unchanged.
- `lock` could report success when a session wrote vault history while the images closed. It now checks again after closing and exits `1` with `history_lines_written_while_locking`.
- `init` and `archive` accepted a different passphrase when every image was unlocked. The passphrase is now checked against an unlocked image too: `hdiutil imageinfo` answers "Authentication error" for a wrong passphrase and "Resource temporarily unavailable" for the right one on an image in use.
- The checksum list skipped folders it could not read, so `verify` could pass on an incomplete copy. Unreadable folders now fail `migrate`, `archive` and `verify`.
- `lock --force` protected only the nearest terminal `finvault` runs under. Every terminal on its process ancestry is now `self`.

## 0.1.3 — 2026-11-16

### Changed

- Licensed under the Apache License 2.0 (`LICENSE`, `license = "Apache-2.0"` in `pyproject.toml`).

## 0.1.2 — 2026-11-16

### Fixed

- `lock` listed no terminal when a shell had `cd`'d into the vault after it started, so `--force` could not end it. `hc ls` reports the folder a terminal started in, not where it is now. Each busy pid is now walked up its parent chain (`ps -A -o pid=,ppid=`) to a terminal's program or foreground pid (`hc get <t> --json`). A terminal that only started in the vault and holds nothing there is no longer ended.
- `lock --force` never ends the terminal `finvault` itself runs in. It is reported with `"self": true`, and the hint says to `cd` out of the vault.
- `lock` and `status` ask `hc` nothing when no process is busy.

## 0.1.1 — 2026-11-15

### Fixed

Findings from the Codex review of PR #1, which arrived after it merged.

- Sweep no longer loses a history line another session appends while the archive is written. The stamp is checked before and after the archive write, and a line that lands on the old file during the rename is read back and sorted into the archive or the new history.
- A paste whose move failed (for example, a full disk) after its history line was archived is found again from the archive's lines. `lock` plans again after each pass and closes nothing until the plan is empty.
- Sweep refuses an archive folder, or an archive entry, that is a symlink, so swept history and pastes can't land outside the image.
- `unlock` sets every prepared mountpoint back to mode 000 when the passphrase prompt is cancelled or empty, not only on a wrong passphrase.
- `migrate` refuses a folder that already holds the sweep `archive_subdir`. `verify` leaves that folder out of the saved checksum list as well as the folder it checks, so a changed `archive_subdir` can't report false differences.

## 0.1.0 — 2026-11-15

### Added

- `finvault` CLI with `init`, `migrate`, `archive`, `unlock`, `lock`, `status`, `verify`, `sweep` and `restore-history`.
- Encrypted AES-256 APFS sparse bundles, one per folder, unlocked at the folder's own path. The passphrase goes only through `-stdinpass`.
- Several vaults per Mac. Each has its own `--config`, `state_dir` and passphrase, and a state marker that refuses a shared `state_dir`.
- Checksum lists stored inside each image, so file names never sit on disk in plain text while the vault is locked.
- Claude Code sweep of `history.jsonl`, `paste-cache`, `file-history` and scratchpad folders, with an atomic history rewrite that aborts if the file changes mid-run.
- `scripts/install.sh` builds a single-file zipapp. `scripts/check.sh` runs the CI gates locally.
- CI on a macOS runner: ruff, pyright (strict), shellcheck, unit tests and real-`hdiutil` integration tests.

### Decisions

- Images are identified by their image path from `hdiutil info -plist`, never by mountpoint or `/dev/diskN`, because device names are reused after detach.
- `hdiutil` output is decoded with `plutil -convert json`. `plistlib` is only a fallback, because it loads `pyexpat`, which fails on some Homebrew Pythons.
- The passphrase is always typed by hand. There is no Keychain option, and nothing schedules lock or unlock.

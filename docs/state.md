# finvault state files

`src/finvault/vault.py` writes the state marker. `src/finvault/manifest.py` writes
the checksum list and migration completion marker inside each image.

## State folder layout

Each vault's config sets `state_dir`. Everything the vault owns lives there:

| Path | Mode | What |
|---|---|---|
| `<state_dir>/vault.json` | 600 | State marker (below) |
| `<state_dir>/images/<name>.sparsebundle` | 700 | One encrypted image per folder |
| `<state_dir>/archive/plain-<YYYYMMDD-HHMMSS>.dmg` | 600 | Read-only encrypted archive of the `.plain` folders |
| `<state_dir>/mnt/` | 700 | Temporary mountpoints during `migrate` and `archive` |

Two vaults on one Mac use two configs with two different `state_dir`s. They
share no images, checksum lists, archives or passphrases.

## State marker: `<state_dir>/vault.json`

Claims the state folder for one config file, so a second config pointing at the
same folder is refused.

```json
{"schema_version": 1, "config_path": "/Users/example/.finvault/config.toml"}
```

- Writer: `init`, `migrate`, `archive` (created once, never rewritten).
- Readers: every command. A different `config_path` stops the command. A
  missing marker means "not claimed yet". An unknown `schema_version` stops the
  command with "update finvault".
- If you move the config file, edit `config_path` by hand.

## Checksum list: `<volume>/.finvault/manifest.json`

Written inside each image by `migrate`, so file names are encrypted with the
data. It is never stored outside the image.

```json
{
  "schema_version": 1,
  "files": {"sub/report.txt": {"sha256": "<hex>", "size": 123, "mode": 384}},
  "symlinks": {"link": "sub/report.txt"},
  "dirs": ["sub"],
  "special": []
}
```

- Paths are relative to the folder root. Volume entries (`.fseventsd`,
  `.Spotlight-V100`, `.Trashes`, `.TemporaryItems`, `.DocumentRevisions-V100`,
  `.finvault`) and the sweep archive subfolder are not listed.
- Writer: `migrate`. Readers: `verify`, `unlock` (checks it exists).
- An unknown `schema_version` stops `verify` with "update finvault".

## Migration completion marker: `<volume>/.finvault/migration-complete`

`migrate` creates this empty, mode-600 file only after renaming the original to
`.plain`, mounting the image at its real path and checking both copies. The
checksum list and marker live in a real directory inside the encrypted image.

Before copying, `migrate` checks the temporary mount for the marker. Its presence
protects the image from another migration, even after rollback. A checksum list
alone also protects an image. Older versions wrote only the list, and a failed
final check can leave an editable image with a list but no marker.

An image with neither file and no user entries is ready for its first copy.
If it has entries, `migrate` warns and refreshes the unfinished temporary copy
with `rsync --delete`. The volume entries listed above are excluded. Keep the
metadata intact. To start over, rename the locked image aside and run
`finvault init <name>` for a fresh image.

## Sweep archive: `<archive folder>/<archive_subdir>/`

Inside the configured `sweep.archive_folder`, so it is encrypted with that image.
No component of this path, and none of the entries below, may be a symlink;
the sweep refuses one rather than write outside the image. `verify` leaves this
folder out of both the checksum list and the folder it checks.

- `history.jsonl`: swept lines, byte-for-byte, appended without duplicates.
- `history-overflow.jsonl` (only after a failure): lines for other projects written during a history rewrite
  that could not go back into the shared history because its disk was full. `restore-history` merges them back.
- `paste-cache/<hash>.txt`: paste files only vaulted lines referenced.
- `file-history/<sessionId>/`: edit backups for the vault's sessions.

A file that already exists with different content is kept, and the new one is
written beside it as `<name>.1`, `<name>.2` and so on.

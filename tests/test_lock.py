"""Lock must account for every image, configured source and outstanding sweep."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock

from finvault import vault
from finvault.config import Config, Folder
from finvault.errors import EXIT_BUSY, FinvaultError
from tests.helpers import PASSPHRASE, FakePlatform, fake_deps
from tests.test_vault import VaultTestBase, mode


class LockInventoryTest(VaultTestBase):
    def test_interrupt_during_busy_retry_keeps_late_writes_for_the_next_check(self) -> None:
        cfg, platform, deps = self.setup_vault()
        line = {"project": cfg.folder("docs").path, "pastedContents": {"1": {"contentHash": "h"}}}
        self.write("claude/history.jsonl", json.dumps(line) + "\n")
        detach = platform.detach

        def busy_second(device: str) -> None:
            if len(platform.mounts) == 1:
                raise FinvaultError("busy", exit_code=EXIT_BUSY)
            detach(device)

        def cancel(_seconds: float) -> None:
            self.write("claude/paste-cache/h.txt", "late")
            raise KeyboardInterrupt

        with mock.patch.object(platform, "detach", side_effect=busy_second):
            try:
                out = vault.lock(cfg, replace(deps, sleep=cancel))
            except KeyboardInterrupt:
                self.fail("lock let KeyboardInterrupt escape")
        self.assertEqual(out.exit_code, 130)
        self.assertEqual(mode(cfg.folder("docs").path), 0)
        self.assertEqual(out.data["written_while_locking"], {"paste_files": ["h"]})
        pending = json.loads(Path(cfg.state_dir, "pending-sweep.json").read_text())
        self.assertEqual(pending["unverified"], [cfg.folder("docs").path])
        self.assertEqual(pending["paste_files"], ["h"])
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(Path(self.path("claude/paste-cache/h.txt")).exists())

    def test_interrupt_after_detach_rechecks_before_relocking(self) -> None:
        cfg, platform, deps = self.setup_vault()
        detach = platform.detach

        def detach_then_interrupt(device: str) -> None:
            detach(device)
            raise KeyboardInterrupt

        with mock.patch.object(platform, "detach", side_effect=detach_then_interrupt):
            try:
                out = vault.lock(cfg, deps)
            except KeyboardInterrupt:
                self.fail("lock let KeyboardInterrupt escape")
        self.assertEqual(out.exit_code, 130)
        self.assertEqual(out.data["closed"], ["docs"])
        self.assertEqual(out.data["still_open"], ["notes"])
        self.assertEqual(mode(cfg.folder("docs").path), 0)
        self.assertTrue(Path(cfg.folder("notes").path, "todo.md").is_file())

    def test_interrupt_reports_files_under_a_sealed_mountpoint_without_opening_it(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs")
        covered = Path(cfg.image_path(docs), "covered")
        covered.chmod(0o700)
        (covered / "stray").write_text("outside")
        covered.chmod(0)
        detach = platform.detach

        def interrupt(device: str) -> None:
            detach(device)
            raise KeyboardInterrupt

        with mock.patch.object(platform, "detach", side_effect=interrupt):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 130)
        self.assertEqual(out.data["closed"], ["docs"])
        self.assertEqual(out.data["still_open"], ["notes"])
        self.assertEqual(mode(docs.path), 0)
        self.assertEqual(out.data["files_outside"], {docs.path: 1})
        self.assertNotIn("not_mode_000", out.data)
        os.chmod(docs.path, 0o700)
        self.assertEqual(Path(docs.path, "stray").read_text(), "outside")

    def test_interrupt_after_last_detach_keeps_verification_pending(self) -> None:
        cfg, platform, deps = self.setup_vault()
        detach = platform.detach

        def interrupt_last(device: str) -> None:
            detach(device)
            if not platform.mounts:
                raise KeyboardInterrupt

        with mock.patch.object(platform, "detach", side_effect=interrupt_last):
            try:
                out = vault.lock(cfg, deps)
            except KeyboardInterrupt:
                self.fail("lock let KeyboardInterrupt escape")
        self.assertEqual(out.exit_code, 130)
        self.assertEqual(out.data["closed"], ["docs", "notes"])
        self.assertEqual(out.data["still_open"], [])
        self.assertEqual([mode(f.path) for f in cfg.folders], [0, 0])
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.exit_code, 1)
        self.assertEqual(retry.data["traces_outside"], {"unverified": [cfg.folder("docs").path]})
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_interrupt_rechecks_a_stale_listing_for_the_detach_in_flight(self) -> None:
        cfg, platform, deps = self.setup_vault()
        detach, attached = platform.detach, platform.attached_images

        def interrupt(device: str) -> None:
            stale = attached()
            detach(device)
            listing = mock.patch.object(platform, "attached_images", side_effect=[stale, attached()])
            listing.start()
            self.addCleanup(listing.stop)
            raise KeyboardInterrupt

        with mock.patch.object(platform, "detach", side_effect=interrupt):
            try:
                out = vault.lock(cfg, deps)
            except KeyboardInterrupt:
                self.fail("lock let KeyboardInterrupt escape")
        self.assertEqual(out.exit_code, 130)
        self.assertEqual(out.data["closed"], ["docs"])
        self.assertEqual(out.data["still_open"], ["notes"])
        self.assertEqual(mode(cfg.folder("docs").path), 0)
        self.assertNotEqual(mode(cfg.folder("notes").path), 0)

    def test_status_distinguishes_unmigrated_files_from_a_stray_after_migration(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        vault.init(cfg, deps, "docs")
        docs = cast(list[dict[str, object]], vault.status(cfg, deps).data["folders"])[0]
        self.assertIs(docs["migrated"], False)
        self.assertEqual(docs["next"], "finvault migrate docs")
        vault.migrate(cfg, deps, "docs")
        vault.lock(cfg, deps)
        os.chmod(cfg.folder("docs").path, 0o700)
        self.write("work-a/Docs/stray", "keep")
        status = vault.status(cfg, deps)
        docs = cast(list[dict[str, object]], status.data["folders"])[0]
        self.assertNotIn("next", docs)
        self.assertIn("holds files", str(status.data["warnings"]))

    def test_status_and_lock_find_a_busy_archive_after_every_folder_closed(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        busy = FinvaultError("still busy", exit_code=EXIT_BUSY)
        with mock.patch.object(platform, "detach", side_effect=busy) as detach:
            with self.assertRaises(FinvaultError) as ctx:
                vault.archive(cfg, deps)
            self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
            self.assertIn("finvault lock", ctx.exception.hint)
            mount = next(iter(platform.mounts.values()))
            record = Path(mount, "Docs.plain", "report.txt")
            self.assertTrue(record.is_file())
            with self.subTest(command="status"):
                self.assertIn(mount, str(vault.status(cfg, deps).data["warnings"]))
            with self.subTest(command="lock"):
                out = vault.lock(cfg, deps)
                self.assertEqual(out.exit_code, EXIT_BUSY, out.data)
                self.assertEqual(detach.call_count, 2 * vault.DETACH_ATTEMPTS)
                self.assertIn("plain-", str(out.data["failed"]))
                self.assertNotIn("mnt_leftovers", out.data)
        out = vault.lock(cfg, deps)
        self.assertEqual(platform.mounts, {})
        self.assertFalse(record.exists())
        # Even an empty temporary directory left by detach belongs to the owner.
        self.assertEqual(out.data["mnt_leftovers"], [mount])
        self.assertEqual(out.exit_code, 1)
        os.rmdir(mount)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_lock_closes_an_interrupted_migration_without_an_open_archive(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        with (
            mock.patch.object(platform, "detach", side_effect=FinvaultError("busy", exit_code=EXIT_BUSY)),
            self.assertRaises(FinvaultError),
        ):
            vault.migrate(cfg, deps, "docs")
        mount = next(iter(platform.mounts.values()))
        self.assertIn(mount, str(vault.status(cfg, deps).data["warnings"]))
        out = vault.lock(cfg, deps)
        self.assertEqual(platform.mounts, {})
        self.assertEqual(out.exit_code, 1)
        self.assertIn("docs", str(out.data["not_in_vault"]))
        self.assertTrue(Path(cfg.folder("docs").path, "report.txt").is_file())

    def test_lock_leaves_a_foreign_image_alone_even_under_mnt(self) -> None:
        cfg, platform, deps = self.setup_vault()
        other = self.vault_config("b")
        vault.init(other, deps, "docs")
        image = other.image_path(other.folder("docs"))
        mount = os.path.join(cfg.mnt_dir, "other")
        os.mkdir(mount)
        platform.attach(image, mount, PASSPHRASE)
        stray = Path(cfg.mnt_dir, "record")
        stray.write_text("original")
        out = vault.lock(cfg, deps)
        self.assertEqual(platform.mounts, {image: mount})
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["mnt_leftovers"], [str(stray)])
        stray.unlink()
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertEqual(platform.mounts, {image: mount})

    def test_lock_reports_every_unmounted_entry_and_leaves_it_intact(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        folder = Path(cfg.mnt_dir, "notes-copy")
        folder.mkdir()
        Path(folder, "note").write_text("private")
        stray = Path(cfg.mnt_dir, "record")
        stray.write_text("original")
        empty = Path(cfg.mnt_dir, "empty")
        empty.mkdir()
        for _ in range(2):
            out = vault.lock(cfg, deps)
            self.assertEqual(out.exit_code, 1)
            self.assertEqual(out.data["mnt_leftovers"], [str(empty), str(folder), str(stray)])
            self.assertEqual(Path(folder, "note").read_text(), "private")
            self.assertEqual(stray.read_text(), "original")
            self.assertTrue(empty.is_dir())

    def test_lock_checks_images_that_appeared_during_detach(self) -> None:
        cfg, platform, deps = self.setup_vault()
        notes = cfg.folder("notes")
        image = cfg.image_path(notes)
        platform.detach(platform.devices[image])
        detach = platform.detach

        def reopen(device: str) -> None:
            detach(device)
            platform.attach(image, notes.path, PASSPHRASE)

        with mock.patch.object(platform, "detach", side_effect=reopen):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn("notes", str(out.data["failed"]))
        self.assertEqual(Path(notes.path, "todo.md").read_text(), "- item\n")

    def test_lock_reports_an_unfinished_batch_before_and_after_first_migration(self) -> None:
        cfg = self.vault_config()
        cfg = replace(cfg, folders=(*cfg.folders, Folder("missing", self.path("absent"))))
        deps = fake_deps(FakePlatform())
        for names in (["docs", "notes"], ["notes"]):
            with self.subTest(names=names):
                out = vault.lock(cfg, deps)
                self.assertEqual(out.exit_code, 1)
                self.assertEqual(
                    out.data["not_in_vault"],
                    [
                        {
                            "name": name,
                            "path": cfg.folder(name).path,
                            "next": f"run finvault init {name} and finvault migrate {name}, then finvault lock",
                        }
                        for name in names
                    ],
                )
                self.assertTrue(Path(cfg.folder("notes").path, "todo.md").is_file())
            if "docs" in names:
                vault.init(cfg, deps, "docs")
                vault.migrate(cfg, deps, "docs")

    def test_initialized_but_unmigrated_archive_gets_migration_hint(self) -> None:
        cfg = self.vault_config()
        warnings: list[str] = []
        deps = replace(fake_deps(FakePlatform()), warn=warnings.append)
        vault.init(cfg, deps, "docs")
        self.write("claude/history.jsonl", json.dumps({"project": cfg.folder("docs").path}) + "\n")
        hint = "run finvault migrate docs, then finvault lock"
        status = vault.status(cfg, deps)
        self.assertIn(hint, str(status.data["warnings"]))
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn(hint, str(warnings))
        self.assertNotIn("unlock, then lock", str(warnings))
        self.assertIn(hint, str(out.data["not_in_vault"]))

    def test_busy_and_an_unprotected_folder_are_a_general_failure(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        vault.migrate(cfg, deps, "docs")
        with mock.patch.object(platform, "detach", side_effect=FinvaultError("busy", exit_code=EXIT_BUSY)):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn("notes", str(out.data.get("not_in_vault")))
        self.assertIn("docs", str(out.data["failed"]))

    def test_mode_000_does_not_hide_an_unmigrated_source_with_entries(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        vault.init(cfg, deps, "docs")
        docs = cfg.folder("docs").path
        os.chmod(docs, 0)
        out = vault.lock(cfg, deps)
        self.assertNotIn("docs", out.data["already_locked"])  # type: ignore[operator]
        self.assertIn("finvault migrate docs", str(out.data["not_in_vault"]))
        self.assertEqual(mode(docs), 0)

    def test_an_inaccessible_source_is_not_treated_as_missing(self) -> None:
        cfg = self.vault_config(sweep=False)
        os.chmod(self.path("work-a"), 0)
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, fake_deps(FakePlatform()))
        self.assertIn("restore access", ctx.exception.hint)


class LockSweepTest(VaultTestBase):
    def with_project(self) -> tuple[Config, FakePlatform, vault.Deps]:
        cfg, platform, deps = self.setup_vault()
        project = self.path("claude", "projects", "docs")
        self.write("claude/projects/docs/old.jsonl", "{}\n")
        cfg = replace(cfg, folders=(*cfg.folders, Folder("sessions", project)))
        vault.init(cfg, deps, "sessions")
        vault.migrate(cfg, deps, "sessions")
        return cfg, platform, deps

    def write_vault_paste(self, cfg: Config) -> Path:
        line = {"project": cfg.folder("docs").path, "pastedContents": {"1": {"contentHash": "h"}}}
        self.write("claude/history.jsonl", json.dumps(line) + "\n")
        return Path(self.write("claude/paste-cache/h.txt", "private paste"))

    def test_closed_retry_requires_verification_after_mount_listing_fails(self) -> None:
        cfg, platform, deps = self.setup_vault()
        paste = self.write_vault_paste(cfg)
        detach = platform.detach

        def recreate(device: str) -> None:
            detach(device)
            paste.write_text("private paste")
            os.chmod(cfg.mnt_dir, 0)

        try:
            with mock.patch.object(platform, "detach", side_effect=recreate), self.assertRaises(FinvaultError) as ctx:
                vault.lock(cfg, deps)
            self.assertIn(cfg.mnt_dir, ctx.exception.message)
            self.assertEqual(platform.mounts, {})
        finally:
            os.chmod(cfg.mnt_dir, 0o700)
        self.assertEqual(paste.read_text(), "private paste")
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.exit_code, 1, retry.data)
        self.assertEqual(retry.data["traces_outside"], {"unverified": [cfg.folder("docs").path]})
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(paste.exists())
        self.assertFalse(Path(cfg.state_dir, "pending-sweep.json").exists())

    def test_lock_requires_a_durable_verification_marker_before_detaching(self) -> None:
        cfg, platform, deps = self.setup_vault()
        mounts = platform.mounts.copy()
        with (
            mock.patch.object(vault, "write_temp_beside", side_effect=PermissionError()),
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.lock(cfg, deps)
        self.assertIn("pending-sweep.json", ctx.exception.message)
        self.assertIn("permissions", ctx.exception.hint)
        self.assertEqual(platform.mounts, mounts)

    def test_lock_requires_an_unlocked_sweep_when_archive_is_mounted_elsewhere(self) -> None:
        cfg, platform, deps = self.setup_vault()
        paste = self.write_vault_paste(cfg)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(paste.exists())
        paste.write_text("private paste")
        docs = cfg.folder("docs")
        elsewhere = self.path("elsewhere")
        os.mkdir(elsewhere)
        platform.attach(cfg.image_path(docs), elsewhere, PASSPHRASE)
        warnings: list[str] = []
        out = vault.lock(cfg, replace(deps, warn=warnings.append))
        self.assertEqual(platform.mounts, {})
        self.assertEqual(paste.read_text(), "private paste")
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(out.data["traces_outside"], {"unverified": [docs.path]})
        self.assertIn("unlock, then lock", str(warnings))
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(paste.exists())
        self.assertFalse(Path(cfg.state_dir, "pending-sweep.json").exists())

    def test_misplaced_project_needs_verification_even_with_the_archive_open(self) -> None:
        cfg, platform, deps = self.with_project()
        project = cfg.folder("sessions")
        image = cfg.image_path(project)
        platform.detach(platform.devices[image])
        elsewhere = self.path("elsewhere")
        os.mkdir(elsewhere)
        platform.attach(image, elsewhere, PASSPHRASE)
        backup = Path(self.write("claude/file-history/old/backup", "private backup"))
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(out.data["traces_outside"], {"unverified": [project.path]})
        self.assertEqual(platform.mounts, {})
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        self.assertTrue(backup.exists())
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(backup.exists())

    def test_closed_protected_project_is_quiet_only_when_its_image_is_closed(self) -> None:
        cfg, _platform, deps = self.with_project()
        project = cfg.folder("sessions")
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertEqual(mode(project.path), 0)
        for pending in (vault.status(cfg, deps).data["sweep_pending"], vault.sweep(cfg, deps, dry_run=True).data):
            self.assertEqual(pending["problems"], [])  # type: ignore[index]
            self.assertEqual(pending["unreadable_project_folders"], 0)  # type: ignore[index]
        vault.unlock(cfg, deps)
        os.chmod(project.path, 0)
        pending = vault.status(cfg, deps).data["sweep_pending"]
        self.assertIn("can't read", str(pending))

    def test_lock_archives_hard_links_between_two_vault_sessions(self) -> None:
        cfg, _platform, deps = self.with_project()
        self.write("claude/projects/docs/new.jsonl", "{}\n")
        old = Path(self.write("claude/file-history/old/f@v1", "backup"))
        new = Path(self.path("claude/file-history/new/f@v1"))
        new.parent.mkdir()
        os.link(old, new)
        pending = vault.status(cfg, deps).data["sweep_pending"]
        self.assertEqual(pending["problems"], [])  # type: ignore[index]
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(old.exists() or new.exists())
        vault.unlock(cfg, deps)
        archived = Path(cfg.folder("docs").path, ".finvault-sweep/file-history")
        first, second = archived / "old/f@v1", archived / "new/f@v1"
        self.assertEqual(first.read_text(), "backup")
        self.assertTrue(first.samefile(second))
        self.assertEqual(first.stat().st_nlink, 2)

    def test_closed_retry_remembers_pastes_and_backups_until_an_unlocked_sweep(self) -> None:
        cfg, platform, deps = self.with_project()
        paste = self.write_vault_paste(cfg)
        backup = Path(self.write("claude/file-history/old/backup", "private backup"))
        detach = platform.detach

        def recreate(device: str) -> None:
            detach(device)
            self.write("claude/paste-cache/h.txt", "private paste")
            self.write("claude/file-history/old/backup", "private backup")

        with mock.patch.object(platform, "detach", side_effect=recreate):
            first = vault.lock(cfg, deps)
        expected = {"paste_files": ["h"], "file_history_folders": ["old"]}
        self.assertEqual(first.data["written_while_locking"], expected)
        warnings: list[str] = []
        retry = vault.lock(cfg, replace(fake_deps(platform), warn=warnings.append))
        self.assertEqual(retry.exit_code, 1)
        self.assertEqual(retry.data["traces_outside"], expected)
        self.assertIn("unlock, then lock to sweep them", str(warnings))
        state = Path(cfg.state_dir, "pending-sweep.json")
        self.assertEqual(mode(str(state)), 0o600)
        self.assertEqual(json.loads(state.read_text())["schema_version"], 1)
        self.assertNotIn("private", state.read_text())
        paste.unlink()
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.data["traces_outside"], {"file_history_folders": ["old"]})
        self.assertTrue(state.is_file())
        paste.write_text("private paste")
        self.assertEqual(vault.lock(cfg, deps).data["traces_outside"], expected)
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(paste.exists())
        self.assertFalse(backup.exists())
        self.assertFalse(state.exists())

    def test_closed_retry_after_skip_requires_an_unlocked_sweep(self) -> None:
        cfg, platform, deps = self.with_project()
        backup = Path(self.write("claude/file-history/old/backup", "private backup"))
        sessions = cfg.folder("sessions")
        platform.detach(platform.devices[cfg.image_path(sessions)])
        os.chmod(sessions.path, 0)
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, deps)
        with self.subTest(check="hint"):
            self.assertIn("unlock, then lock", ctx.exception.hint)
        self.assertEqual(vault.lock(cfg, deps, skip_sweep=True).exit_code, 0)
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.exit_code, 1)
        self.assertIn("traces_outside", retry.data)
        self.assertTrue(backup.exists())
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(backup.exists())

    def test_unreadable_backups_need_an_unlocked_recheck_even_after_access_returns(self) -> None:
        cfg, platform, deps = self.with_project()
        assert cfg.sweep is not None
        detach = platform.detach
        root = cfg.sweep.file_history

        def hide_backup(device: str) -> None:
            if not os.path.exists(root):
                self.write("claude/file-history/old/backup", "private backup")
                os.chmod(root, 0)
            detach(device)

        with mock.patch.object(platform, "detach", side_effect=hide_backup):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.data["written_while_locking"], {"unreadable": [root]})
        os.chmod(root, 0o700)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(Path(root, "old").exists())

    def test_history_that_becomes_unreadable_is_saved_for_rechecking(self) -> None:
        cfg, platform, deps = self.setup_vault()
        history = self.write("claude/history.jsonl", "")
        detach = platform.detach

        def hide_history(device: str) -> None:
            os.chmod(history, 0)
            detach(device)

        with mock.patch.object(platform, "detach", side_effect=hide_history):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["written_while_locking"], {"unreadable": [history]})
        os.chmod(history, 0o600)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_new_session_during_detach_is_reported_and_then_swept(self) -> None:
        cfg, platform, deps = self.with_project()
        self.write("claude/file-history/existing/backup", "older unrelated backup")
        detach = platform.detach

        def start_session(device: str) -> None:
            if device == platform.devices.get(cfg.image_path(cfg.folder("docs"))):
                self.write("claude/projects/docs/new.jsonl", "{}\n")
                self.write("claude/file-history/new/backup", "private backup")
                self.write("claude/file-history/unknown/backup", "unknown backup")
                self.write("claude/projects/elsewhere/other.jsonl", "{}\n")
                self.write("claude/file-history/other/backup", "other backup")
            detach(device)

        with mock.patch.object(platform, "detach", side_effect=start_session):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        expected = {"file_history_folders": ["new", "unknown"]}
        self.assertEqual(out.data["written_while_locking"], expected)
        self.assertEqual(vault.lock(cfg, deps).data["traces_outside"], expected)
        self.assertTrue(Path(self.path("claude/file-history/other/backup")).is_file())
        vault.unlock(cfg, deps)
        self.write("claude/projects/elsewhere/unknown.jsonl", "{}\n")
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(os.path.exists(self.path("claude/file-history/new")))
        self.assertTrue(os.path.exists(self.path("claude/file-history/unknown/backup")))

    def test_new_transcript_for_an_existing_backup_before_project_detach(self) -> None:
        cfg, platform, deps = self.with_project()
        self.write("claude/file-history/late/backup", "private backup")
        detach = platform.detach

        def add_transcript(device: str) -> None:
            if device == platform.devices.get(cfg.image_path(cfg.folder("docs"))):
                self.write("claude/projects/docs/late.jsonl", "{}\n")
            detach(device)

        with mock.patch.object(platform, "detach", side_effect=add_transcript):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["written_while_locking"], {"file_history_folders": ["late"]})

    def test_closed_lock_records_paths_without_history_or_file_contents(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        line = {"project": cfg.folder("docs").path, "display": "private prompt"}
        history = self.write("claude/history.jsonl", json.dumps(line) + "\n")
        leftover = self.write("claude/.history.jsonl.abc.tmp", "private temp")
        scratch = self.write("scratch/work-a-test/note", "private note")
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        state = Path(cfg.state_dir, "pending-sweep.json")
        self.assertTrue(state.is_file())
        saved = state.read_text()
        for path in (history, leftover, os.path.dirname(scratch)):
            self.assertIn(path, saved)
        self.assertNotIn("private prompt", saved)
        self.assertNotIn("private temp", saved)
        self.assertNotIn("private note", saved)
        for path in (history, leftover, scratch):
            os.unlink(path)
        os.rmdir(os.path.dirname(scratch))
        vault.lock(cfg, deps)
        self.assertTrue(state.exists())
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(state.exists())

    def test_invalid_pending_state_fails_closed(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        state = Path(cfg.state_dir, "pending-sweep.json")
        for contents in ("{", '{"schema_version": 99}', '{"schema_version": 1, "paste_files": ["../x"]}'):
            state.write_text(contents)
            with self.subTest(contents=contents):
                with self.assertRaises(FinvaultError) as ctx:
                    vault.lock(cfg, deps)
                self.assertTrue(ctx.exception.hint)
                self.assertEqual(state.read_text(), contents)

"""Command behaviour against a fake platform: no real images, hc never called."""

from __future__ import annotations

import errno
import fcntl
import getpass
import io
import json
import os
import stat
import sys
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO
from unittest import mock

from finvault import cli, manifest, vault
from finvault import sweep as sw
from finvault.config import Config, Folder
from finvault.errors import EXIT_BUSY, EXIT_CONCURRENT_CHANGE, EXIT_MISMATCH, ConcurrentChangeError, FinvaultError
from finvault.platform import Attached, MacPlatform, Process, Terminal
from tests.helpers import PASSPHRASE, FakePlatform, TempDirTest, fake_deps, make_config
from tests.test_sweep import line

_real_open = os.open


def no_tty_open(path: str, *args: object, **kwargs: object) -> int:
    """Fail only the controlling-terminal open getpass tries, like a session with no terminal."""
    if path == "/dev/tty":
        raise OSError("no terminal")
    return _real_open(path, *args, **kwargs)  # type: ignore[arg-type]  # pass-through of os.open's own arguments


def mode(path: str) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class VaultTestBase(TempDirTest):
    def vault_config(self, label: str = "a", sweep: bool = True) -> Config:
        root = self.path(label)
        os.makedirs(root, exist_ok=True)
        data: dict[str, object] = {
            "state_dir": f"~/state-{label}",
            "folders": [
                {"name": "docs", "path": f"~/work-{label}/Docs"},
                {"name": "notes", "path": f"~/work-{label}/Notes"},
            ],
        }
        if sweep:
            data["sweep"] = {
                "claude_dir": "~/claude",
                "scratch_root": self.path("scratch"),
                "scratch_globs": [f"*work-{label}*"],
            }
        cfg = make_config(self.tmp, data, name=f"config-{label}.toml")
        for f in cfg.folders:
            os.makedirs(f.path, exist_ok=True)
        self.write(f"work-{label}/Docs/report.txt", f"report {label}", 0o600)
        self.write(f"work-{label}/Docs/sub/data.csv", "1,2,3\n")
        os.symlink("sub/data.csv", self.path(f"work-{label}", "Docs", "link.csv"))
        self.write(f"work-{label}/Notes/todo.md", "- item\n")
        return cfg

    def setup_vault(self, label: str = "a") -> tuple[Config, FakePlatform, vault.Deps]:
        cfg = self.vault_config(label)
        platform = FakePlatform()
        deps = fake_deps(platform)
        for f in cfg.folders:
            vault.init(cfg, deps, f.name)
            vault.migrate(cfg, deps, f.name)
        return cfg, platform, deps


class InitMigrateTest(VaultTestBase):
    def test_init_creates_image_in_mode_700_state_dir(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        out = vault.init(cfg, fake_deps(platform), "docs")
        self.assertTrue(out.data["created"])
        self.assertTrue(os.path.isdir(cfg.image_path(cfg.folder("docs"))))
        self.assertEqual(mode(cfg.images_dir), 0o700)
        self.assertEqual(mode(cfg.state_dir), 0o700)
        self.assertEqual(out.data["size_mb"], 1024)

    def test_init_twice_is_idempotent(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        vault.init(cfg, deps, "docs")
        self.assertFalse(vault.init(cfg, deps, "docs").data["created"])

    def test_resize_checks_the_image_and_size_before_prompting(self) -> None:
        cfg, platform, deps = self.setup_vault()
        prompt = mock.Mock(return_value="unexpected")
        deps = replace(deps, ask_passphrase=prompt)
        with self.assertRaises(FinvaultError) as ctx:
            vault.resize(cfg, deps, "docs", "50g")
        self.assertIn("finvault lock", ctx.exception.hint)
        vault.lock(cfg, deps)
        for bad in ("0g", "1.5g", "10gb", "1G", "1t\n", "9" * 5000 + "m"):
            with self.subTest(size=bad), self.assertRaises(FinvaultError):
                vault.resize(cfg, deps, "docs", bad)
        with self.assertRaises(FinvaultError) as ctx:
            vault.resize(self.vault_config("b"), deps, "notes", "1t")
        self.assertIn("finvault init notes", ctx.exception.hint)
        prompt.assert_not_called()
        self.assertNotIn("resize", [call[0] for call in platform.calls])

    def test_resize_refuses_below_current_use_and_wrong_passphrase(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        image = cfg.image_path(cfg.folder("docs"))
        platform.limits[image] = (65, 1024)
        with self.assertRaises(FinvaultError) as ctx:
            vault.resize(cfg, deps, "docs", "64m")
        self.assertIn("65m", ctx.exception.hint)
        with self.assertRaisesRegex(FinvaultError, "wrong passphrase"):
            vault.resize(cfg, fake_deps(platform, "wrong"), "docs", "50g")
        self.assertNotIn("resize", [call[0] for call in platform.calls])
        # A failed initial copy also needs a way to grow its still-closed image.
        self.assertEqual(vault.resize(cfg, deps, "docs", "1t").data["new_size_mb"], 1024**2)

    def test_second_image_must_use_the_same_passphrase(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        vault.init(cfg, fake_deps(platform), "docs")
        with self.assertRaises(FinvaultError) as ctx:
            vault.init(cfg, fake_deps(platform, "a different passphrase"), "notes")
        self.assertIn("wrong passphrase", ctx.exception.message)

    def test_new_image_checks_the_passphrase_even_when_every_image_is_unlocked(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        vault.migrate(cfg, deps, "docs")
        with self.assertRaises(FinvaultError) as ctx:
            vault.init(cfg, fake_deps(platform, "a different passphrase"), "notes")
        self.assertIn("wrong passphrase", ctx.exception.message)
        self.assertFalse(os.path.exists(cfg.image_path(cfg.folder("notes"))))
        self.assertTrue(vault.init(cfg, deps, "notes").data["created"])

    def test_migrate_keeps_plain_copy_and_unlocks_at_real_path(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        self.assertTrue(os.path.isdir(docs + ".plain"))
        self.assertEqual(Path(docs + ".plain", "report.txt").read_text(), "report a")
        self.assertEqual(Path(docs, "report.txt").read_text(), "report a")
        self.assertEqual(mode(os.path.join(docs, "report.txt")), 0o600)
        self.assertEqual(os.readlink(os.path.join(docs, "link.csv")), "sub/data.csv")
        self.assertTrue(os.path.exists(os.path.join(docs, ".finvault", "manifest.json")))
        self.assertEqual(set(vault.attached_by_folder(cfg, deps)), {"docs", "notes"})
        self.assertEqual(os.listdir(cfg.mnt_dir), [])

    def test_migrate_refuses_when_files_are_open(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        platform.busy[os.path.realpath(cfg.folder("docs").path)] = [Process(42, "editor", ["x"])]
        with self.assertRaises(FinvaultError) as ctx:
            vault.migrate(cfg, deps, "docs")
        self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
        self.assertFalse(os.path.exists(cfg.folder("docs").path + ".plain"))

    def test_migrate_detects_a_bad_copy_and_leaves_the_original(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")

        def bad_rsync(src: str, dst: str, name: str = "<name>") -> None:
            FakePlatform.rsync(platform, src, dst)
            Path(dst, "report.txt").write_text("corrupted")

        platform.rsync = bad_rsync  # type: ignore[method-assign]  # inject a faulty copy
        with self.assertRaises(FinvaultError) as ctx:
            vault.migrate(cfg, deps, "docs")
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertEqual(Path(cfg.folder("docs").path, "report.txt").read_text(), "report a")
        self.assertFalse(os.path.exists(cfg.folder("docs").path + ".plain"))
        self.assertEqual(platform.mounts, {})

    def test_migrate_refuses_a_folder_that_already_has_the_sweep_archive_name(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        self.write("work-a/Docs/.finvault-sweep/mine.txt", "user data")
        vault.init(cfg, deps, "docs")
        with self.assertRaises(FinvaultError) as ctx:
            vault.migrate(cfg, deps, "docs")
        self.assertIn("archive_subdir", ctx.exception.message)
        self.assertFalse(os.path.exists(cfg.folder("docs").path + ".plain"))

    def test_migrate_never_deletes_the_source(self) -> None:
        cfg, _platform, _deps = self.setup_vault()
        for f in cfg.folders:
            self.assertTrue(os.path.isdir(f.path + ".plain"))

    def test_archive_contains_every_plain_folder(self) -> None:
        cfg, platform, deps = self.setup_vault()
        out = vault.archive(cfg, deps)
        self.assertEqual(out.data["archive"], os.path.join(cfg.archive_dir, "plain-20250314-092653.dmg"))
        self.assertEqual(out.data["folders"], ["docs", "notes"])
        self.assertEqual(mode(str(out.data["archive"])), 0o600)
        archive_call = next(c for c in platform.calls if c[0] == "archive")
        self.assertEqual(archive_call[2:], tuple(f.path + ".plain" for f in cfg.folders))
        for path in archive_call[2:]:
            self.assertIn(path, str(out.data["next"]))

    def test_archive_refuses_duplicate_basenames_with_safe_instructions(self) -> None:
        cfg = replace(
            self.vault_config(),
            folders=(Folder("docs", self.path("one/Docs")), Folder("notes", self.path("two/Docs"))),
        )
        self.write("one/Docs.plain/a", "first")
        self.write("two/Docs.plain/b", "second")
        platform = FakePlatform()
        with self.assertRaises(FinvaultError) as ctx:
            vault.archive(cfg, fake_deps(platform))
        self.assertIn("Docs.plain", ctx.exception.message)
        self.assertIn("can't hold", ctx.exception.message)
        self.assertIn("by hand", ctx.exception.hint)
        self.assertIn("verify", ctx.exception.hint)
        self.assertIn("skip", ctx.exception.hint)
        self.assertEqual(platform.calls, [])


class MigrationSafetyTest(VaultTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg = self.vault_config(sweep=False)
        self.platform = FakePlatform()
        self.deps = fake_deps(self.platform)
        self.docs = Path(self.cfg.folder("docs").path)
        (self.docs / "link.csv").unlink()
        self.plain = self.docs.with_suffix(".plain")
        self.image = Path(self.cfg.image_path(self.cfg.folder("docs")))
        self.content = self.image / "content"
        vault.init(self.cfg, self.deps, "docs")

    def migrate(self) -> vault.Outcome:
        return vault.migrate(self.cfg, self.deps, "docs")

    def assert_retry_succeeds(self) -> None:
        try:
            outcome = self.migrate()
        except FinvaultError as exc:
            self.fail(f"retry exited {exc.exit_code} with {exc.details}")
        self.assertEqual(outcome.exit_code, 0)

    def test_migrate_blocks_writes_until_the_image_is_mounted(self) -> None:
        self.cfg = replace(self.cfg, folders=(self.cfg.folder("docs"),))
        self.docs.chmod(0o750)

        def attach(image: str, path: str, pw: str) -> None:
            if Path(path) == self.docs:
                self.assertEqual(mode(path), 0)
                with self.assertRaises(PermissionError):
                    (self.docs / "late").write_text("outside")
            FakePlatform.attach(self.platform, image, path, pw)

        with mock.patch.object(self.platform, "attach", side_effect=attach):
            self.migrate()
        self.assertEqual(mode(str(self.docs)), 0o750)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)

    def test_migrate_does_not_open_a_bare_folder_on_false_attach_success(self) -> None:
        def attach(image: str, path: str, pw: str) -> None:
            if Path(path) != self.docs:
                FakePlatform.attach(self.platform, image, path, pw)

        with mock.patch.object(self.platform, "attach", side_effect=attach), self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("Rollback", ctx.exception.hint)
        self.assertEqual(mode(str(self.docs)), 0)
        self.assertTrue((self.plain / "report.txt").exists())
        self.assertFalse((self.content / ".finvault/copy-in-progress").exists())

    def test_failed_final_attach_restores_original_and_explains_protected_image(self) -> None:
        def attach(image: str, path: str, pw: str) -> None:
            if Path(path) == self.docs:
                raise FinvaultError("attach failed", "check the image")
            FakePlatform.attach(self.platform, image, path, pw)

        with mock.patch.object(self.platform, "attach", side_effect=attach), self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertEqual((self.docs / "report.txt").read_text(), "report a")
        self.assertFalse(self.plain.exists())
        self.assertFalse((self.content / ".finvault/copy-in-progress").exists())
        self.assertIn("rename the closed image aside", ctx.exception.hint)

    def test_unlock_after_rollback_explains_how_to_retire_the_folder(self) -> None:
        self.migrate()
        vault.lock(self.cfg, self.deps)
        self.docs.rmdir()
        self.plain.rename(self.docs)
        out = vault.unlock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 1)
        reason = str(out.data["failed"])
        self.assertIn("remove it from the config", reason)
        self.assertIn("README: Rollback", reason)
        self.assertIn("finvault migrate docs", reason)
        self.assertEqual(self.platform.mounts, {})
        self.assertTrue(self.image.is_dir())

    def test_migrate_refuses_special_files_before_copying(self) -> None:
        pipe = self.docs / "sub/pipe"
        os.mkfifo(pipe)
        with mock.patch.object(self.platform, "rsync") as copy, self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        copy.assert_not_called()
        self.assertIn("special files", ctx.exception.message)
        self.assertIn("sub/pipe", ctx.exception.message)
        self.assertIn("remove", ctx.exception.hint)

    def test_archive_refuses_special_files_before_building(self) -> None:
        self.migrate()
        os.mkfifo(self.plain / "pipe")
        with (
            mock.patch.object(self.platform, "create_archive", side_effect=FinvaultError("unexpected build")) as build,
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.archive(self.cfg, self.deps)
        build.assert_not_called()
        self.assertIn(".plain", ctx.exception.message)
        self.assertIn("pipe", ctx.exception.message)
        self.assertIn("archive", ctx.exception.hint)

    @unittest.skipUnless(sys.platform == "darwin", "needs Finder flags")
    def test_migrate_names_finder_locked_files_before_copying(self) -> None:
        path = self.docs / "report.txt"
        os.chflags(path, stat.UF_IMMUTABLE)
        try:
            with mock.patch.object(self.platform, "rsync") as copy, self.assertRaises(FinvaultError) as ctx:
                self.migrate()
            copy.assert_not_called()
            self.assertIn("report.txt", ctx.exception.message)
            self.assertIn("chflags nouchg", ctx.exception.hint)
        finally:
            os.chflags(path, 0)

    @unittest.skipUnless(sys.platform == "darwin", "needs Finder flags")
    def test_archive_names_finder_locked_folders_before_building(self) -> None:
        self.migrate()
        path = self.plain / "sub"
        os.chflags(path, stat.UF_IMMUTABLE)
        try:
            with (
                mock.patch.object(self.platform, "create_archive", side_effect=FinvaultError("unexpected")) as build,
                self.assertRaises(FinvaultError) as ctx,
            ):
                vault.archive(self.cfg, self.deps)
            build.assert_not_called()
            self.assertIn("locked in Finder", ctx.exception.message)
            self.assertIn("sub", ctx.exception.message)
            self.assertIn("archive", ctx.exception.hint)
        finally:
            os.chflags(path, 0)

    def test_migrate_restores_file_and_folder_dates_after_a_lossy_copy(self) -> None:
        birth = 946_684_800_000_000_000
        edited = 1_672_531_200_123_456_789
        # The folder was created and edited within one second. Truncating
        # its mtime moves creation too far back for utime alone to repair.
        folder_birth = edited - 100
        for name in ("sub/data.csv", "sub"):
            os.utime(self.docs / name, ns=(edited, folder_birth if name == "sub" else birth))
            os.utime(self.docs / name, ns=(edited, edited))

        def lossy_copy(src: str, dst: str, _name: str) -> None:
            FakePlatform.rsync(self.platform, src, dst)
            for name in ("sub/data.csv", "sub"):
                os.utime(Path(dst, name), ns=(edited, edited - 123_456_789))

        with mock.patch.object(self.platform, "rsync", side_effect=lossy_copy):
            self.migrate()
        for name in ("sub/data.csv", "sub"):
            st = (self.docs / name).stat()
            self.assertEqual(st.st_mtime_ns, edited)
            if sys.platform == "darwin":
                self.assertEqual(st.st_birthtime, (self.plain / name).stat().st_birthtime)
        self.assertEqual(vault.verify(self.cfg, self.deps).exit_code, 0)

    def test_verify_detects_file_and_folder_mtime_only_changes(self) -> None:
        self.migrate()
        for name in ("sub/data.csv", "sub"):
            path = self.docs / name
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
        result = vault.verify(self.cfg, self.deps)
        self.assertEqual(result.exit_code, EXIT_MISMATCH)
        self.assertEqual(result.data["images"][0]["examples"], ["sub", "sub/data.csv"])  # type: ignore[index]

    @unittest.skipUnless(sys.platform == "darwin", "needs macOS birthtime")
    def test_verify_detects_creation_only_changes_but_archive_allows_them(self) -> None:
        self.migrate()
        path = self.docs / "report.txt"
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, 946_684_800_000_000_000))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertNotEqual(st.st_birthtime, path.stat().st_birthtime)
        self.assertEqual(vault.verify(self.cfg, self.deps).exit_code, EXIT_MISMATCH)

        def change_birth(out: str, srcfolders: Sequence[str], volname: str, passphrase: str) -> None:
            FakePlatform.create_archive(self.platform, out, srcfolders, volname, passphrase)
            archived = Path(out + ".d", "content/report.txt")
            os.utime(archived, ns=(st.st_atime_ns, 946_684_800_000_000_000))
            os.utime(archived, ns=(st.st_atime_ns, st.st_mtime_ns))

        with mock.patch.object(self.platform, "create_archive", side_effect=change_birth):
            self.assertEqual(vault.archive(self.cfg, self.deps).exit_code, 0)

    def test_archive_still_checks_modification_times(self) -> None:
        self.migrate()

        def change_mtime(out: str, srcfolders: Sequence[str], volname: str, passphrase: str) -> None:
            FakePlatform.create_archive(self.platform, out, srcfolders, volname, passphrase)
            path = Path(out + ".d", "content/report.txt")
            st = path.stat()
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1))

        with (
            mock.patch.object(self.platform, "create_archive", side_effect=change_mtime),
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.archive(self.cfg, self.deps)
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("report.txt", str(ctx.exception.details))

    def test_migrate_reports_a_timestamp_only_change_at_handoff(self) -> None:
        def attach(image: str, path: str, pw: str) -> None:
            FakePlatform.attach(self.platform, image, path, pw)
            if Path(path) == self.docs:
                folder = self.docs / "sub"
                st = folder.stat()
                os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns + 1))

        with mock.patch.object(self.platform, "attach", side_effect=attach), self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("sub", str(ctx.exception.details))
        self.assertFalse((self.docs / ".finvault/migration-complete").exists())

    def test_migrate_protects_image_edits_after_rollback(self) -> None:
        self.migrate()
        (self.docs / "report.txt").write_text("only in the image")
        vault.lock(self.cfg, self.deps)
        self.docs.rmdir()
        self.plain.rename(self.docs)
        self.assertFalse(vault.init(self.cfg, self.deps, "docs").data["created"])
        self.platform.calls.clear()
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("already holds a migrated copy", ctx.exception.message)
        self.assertIn("rename it aside", ctx.exception.hint)
        self.assertIn("finvault init docs", ctx.exception.hint)
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertEqual(self.platform.mounts, {})
        self.assertTrue((self.content / ".finvault/migration-complete").is_file())
        self.assertEqual((self.content / "report.txt").read_text(), "only in the image")
        self.assertEqual((self.docs / "report.txt").read_text(), "report a")
        self.image.rename(self.image.with_suffix(".previous"))
        self.assertTrue(vault.init(self.cfg, self.deps, "docs").data["created"])
        self.assertEqual(self.migrate().exit_code, 0)

    def test_migrate_protects_a_legacy_image_with_only_a_manifest(self) -> None:
        (self.content / "report.txt").write_text("only in the image")
        manifest.save_manifest(str(self.content), manifest.build_manifest(str(self.docs)))
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("finvault init docs", ctx.exception.hint)
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertEqual((self.content / "report.txt").read_text(), "only in the image")

    def test_completion_marker_protects_an_image_even_if_the_manifest_is_missing(self) -> None:
        (self.content / ".finvault").mkdir()
        (self.content / ".finvault/migration-complete").touch()
        (self.content / "report.txt").write_text("only in the image")
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("already holds a migrated copy", ctx.exception.message)
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertEqual((self.content / "report.txt").read_text(), "only in the image")

    def test_migrate_checks_the_metadata_directory_before_copying(self) -> None:
        outside = Path(self.tmp, "elsewhere")
        outside.mkdir()
        (self.content / ".finvault").symlink_to(outside)
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("symlink", ctx.exception.message)
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertEqual(os.listdir(outside), [])

    def test_retry_removes_a_file_renamed_after_the_first_copy(self) -> None:
        warnings: list[str] = []
        self.deps.warn = warnings.append
        (self.docs / "old").write_text("data")

        def copy_then_rename(src: str, dst: str, name: str = "<name>") -> None:
            FakePlatform.rsync(self.platform, src, dst)
            (self.docs / "old").rename(self.docs / "new")

        with (
            mock.patch.object(self.platform, "rsync", side_effect=copy_then_rename),
            self.assertRaises(FinvaultError) as ctx,
        ):
            self.migrate()
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertFalse(self.plain.exists())
        self.assertTrue((self.content / "old").exists())
        self.assertFalse((self.content / ".finvault/migration-complete").exists())
        self.assertEqual(warnings, [])
        self.assert_retry_succeeds()
        self.assertIn("unfinished", " ".join(warnings))
        self.assertFalse((self.docs / "old").exists())
        self.assertEqual((self.docs / "new").read_text(), "data")
        self.assertEqual((self.plain / "new").read_text(), "data")

    def test_an_edit_during_the_copy_stops_before_the_rename_and_a_retry_succeeds(self) -> None:
        def copy_then_edit(src: str, dst: str, name: str = "<name>", *, delete: bool = False) -> None:
            FakePlatform.rsync(self.platform, src, dst, delete=delete)
            with open(self.docs / "report.txt", "a") as fh:
                fh.write(" edited")

        with (
            mock.patch.object(self.platform, "rsync", side_effect=copy_then_edit),
            self.assertRaises(FinvaultError) as ctx,
        ):
            self.migrate()
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("changed during the copy", ctx.exception.message)
        self.assertFalse(self.plain.exists())
        self.assertFalse((self.content / ".finvault/manifest.json").exists())
        self.assert_retry_succeeds()
        self.assertEqual((self.docs / "report.txt").read_text(), "report a edited")

    @unittest.skipUnless(sys.platform == "darwin", "needs macOS rsync")
    def test_real_rsync_refreshes_an_unfinished_copy_and_keeps_volume_entries(self) -> None:
        (self.content / ".finvault").mkdir()
        (self.content / ".finvault/copy-in-progress").touch()
        (self.content / "stale").write_text("old")
        events = self.content / ".fseventsd"
        events.mkdir()
        (events / "keep").touch()
        # An earlier copy can have the same size and mtime but different contents.
        stale = self.content / "report.txt"
        stale.write_text("report b")
        stamp = (self.docs / "report.txt").stat().st_mtime_ns
        os.utime(stale, ns=(stamp, stamp))
        with mock.patch.object(self.platform, "rsync", side_effect=MacPlatform().rsync):
            self.assert_retry_succeeds()
        self.assertFalse((self.docs / "stale").exists())
        self.assertTrue((self.docs / ".fseventsd/keep").exists())
        self.assertEqual((self.docs / "report.txt").read_text(), "report a")

    def test_migrate_catches_an_edit_during_the_final_source_hash(self) -> None:
        (self.docs / "a").write_text("v1")
        (self.docs / "z").write_text("last")
        original_hash = manifest.sha256_file
        source_hashes = 0

        def edit_earlier_file(path: str) -> str:
            nonlocal source_hashes
            source = self.plain if self.plain.exists() else self.docs
            if Path(path) == source / "z":
                source_hashes += 1
                if source_hashes == 2:
                    (source / "a").write_text("v2")
            return original_hash(path)

        with (
            mock.patch.object(manifest, "sha256_file", side_effect=edit_earlier_file),
            self.assertRaises(FinvaultError) as ctx,
        ):
            self.migrate()
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("a", ctx.exception.details["diff"]["examples"])  # type: ignore[index]
        self.assertIn(".plain", str(ctx.exception))
        self.assertIn("newer", str(ctx.exception))
        self.assertNotIn("delete", str(ctx.exception))
        self.assertEqual((self.plain / "a").read_text(), "v2")
        self.assertEqual((self.docs / "a").read_text(), "v1")
        self.assertFalse((self.docs / ".finvault/migration-complete").exists())

    def test_migrate_reports_image_changes_after_the_rename(self) -> None:
        def edit_image(image: str, mountpoint: str, passphrase: str) -> None:
            FakePlatform.attach(self.platform, image, mountpoint, passphrase)
            if Path(mountpoint) == self.docs:
                (self.docs / "report.txt").write_text("live edit")

        with (
            mock.patch.object(self.platform, "attach", side_effect=edit_image),
            self.assertRaises(FinvaultError) as ctx,
        ):
            self.migrate()
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("report.txt", ctx.exception.details["diff"]["examples"])  # type: ignore[index]
        self.assertIn("image", str(ctx.exception))
        self.assertIn("newer", str(ctx.exception))
        self.assertEqual((self.plain / "report.txt").read_text(), "report a")
        self.assertEqual((self.docs / "report.txt").read_text(), "live edit")
        self.assertFalse((self.docs / ".finvault/migration-complete").exists())
        # Exposed at the real path, so a later migrate must refuse this image.
        self.assertTrue((self.docs / ".finvault/manifest.json").exists())

    def test_an_image_exposed_without_a_checksum_list_is_never_refreshed(self) -> None:
        with (
            mock.patch.object(vault.mf, "save_manifest", side_effect=OSError(errno.ENOSPC, "No space left on device")),
            self.assertRaises(FinvaultError),
        ):
            self.migrate()
        (self.docs / "edit-only-in-image").write_text("keep me")
        vault.lock(self.cfg, self.deps)
        self.docs.rmdir()
        self.plain.rename(self.docs)
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("rename it aside", ctx.exception.hint)
        self.assertEqual((self.content / "edit-only-in-image").read_text(), "keep me")

    def test_a_failure_clearing_the_mark_happens_before_the_image_goes_live(self) -> None:
        mounted_at: list[str] = []

        def record(image: str, mountpoint: str, passphrase: str) -> None:
            mounted_at.append(mountpoint)
            FakePlatform.attach(self.platform, image, mountpoint, passphrase)

        with (
            mock.patch.object(self.platform, "attach", side_effect=record),
            mock.patch.object(vault.mf, "clear_copy_in_progress", side_effect=OSError(errno.EIO, "I/O error")),
            self.assertRaises(FinvaultError),
        ):
            self.migrate()
        self.assertNotIn(str(self.docs), mounted_at)
        self.assertFalse(self.plain.exists())
        self.assertTrue((self.content / ".finvault/copy-in-progress").exists())
        self.assert_retry_succeeds()
        self.assertFalse((self.docs / ".finvault/copy-in-progress").exists())

    def test_unlock_never_leaves_an_unfinished_copy_live_and_disposable(self) -> None:
        with (
            mock.patch.object(vault, "_require_idle", side_effect=[None, FinvaultError("busy", "close it", EXIT_BUSY)]),
            self.assertRaises(FinvaultError),
        ):
            self.migrate()
        self.assertTrue((self.content / ".finvault/copy-in-progress").exists())
        aside = self.docs.with_name("Docs-aside")
        self.docs.rename(aside)
        out = vault.unlock(self.cfg, self.deps)
        self.assertNotIn("docs", out.data["unlocked"])  # type: ignore[operator]
        self.assertIn("unfinished migrate copy", str(out.data["failed"]))
        self.assertFalse((self.content / ".finvault/copy-in-progress").exists())
        self.assertNotIn("docs", vault.attached_by_folder(self.cfg, self.deps))
        aside.rename(self.docs.with_name("Docs-restored"))
        self.docs.rmdir()
        self.docs.with_name("Docs-restored").rename(self.docs)
        (self.content / "edit-only-in-image").write_text("keep me")
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("rename it aside", ctx.exception.hint)
        self.assertEqual((self.content / "edit-only-in-image").read_text(), "keep me")

    def test_files_in_an_image_without_the_unfinished_mark_are_refused(self) -> None:
        (self.content / "unknown").write_text("not ours to delete")
        self.platform.calls.clear()
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("didn't mark as an unfinished copy", ctx.exception.message)
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertEqual((self.content / "unknown").read_text(), "not ours to delete")

    def test_a_busy_refusal_after_the_copy_leaves_the_image_retryable(self) -> None:
        def copy_then_open(src: str, dst: str, name: str = "<name>", *, delete: bool = False) -> None:
            FakePlatform.rsync(self.platform, src, dst, delete=delete)
            self.platform.busy[os.path.realpath(src)] = [Process(77, "editor", [src])]

        with (
            mock.patch.object(self.platform, "rsync", side_effect=copy_then_open),
            self.assertRaises(FinvaultError) as ctx,
        ):
            self.migrate()
        self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
        self.assertFalse(self.plain.exists())
        self.assertFalse((self.content / ".finvault/manifest.json").exists())
        self.platform.busy.clear()
        self.assert_retry_succeeds()
        self.assertTrue((self.docs / ".finvault/migration-complete").exists())

    def test_archive_rechecks_the_originals_after_copying(self) -> None:
        self.migrate()

        def copy_then_edit(out: str, srcfolders: Sequence[str], volname: str, passphrase: str) -> None:
            FakePlatform.create_archive(self.platform, out, srcfolders, volname, passphrase)
            (self.plain / "report.txt").write_text("last update")

        with (
            mock.patch.object(self.platform, "create_archive", side_effect=copy_then_edit),
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.archive(self.cfg, self.deps)
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("report.txt", ctx.exception.details["diff"]["examples"])  # type: ignore[index]
        self.assertIn(".plain", str(ctx.exception))
        self.assertNotIn("delete", str(ctx.exception))
        self.assertEqual((self.plain / "report.txt").read_text(), "last update")
        self.assertEqual((self.docs / "report.txt").read_text(), "report a")
        self.assertEqual(os.listdir(self.cfg.mnt_dir), [])

    def test_archive_catches_an_edit_while_rechecking_a_later_folder(self) -> None:
        self.migrate()
        vault.init(self.cfg, self.deps, "notes")
        vault.migrate(self.cfg, self.deps, "notes")
        notes = Path(self.cfg.folder("notes").path + ".plain", "todo.md")
        original_hash = manifest.sha256_file
        hashes = 0

        def edit_first_folder(path: str) -> str:
            nonlocal hashes
            if Path(path) == notes:
                hashes += 1
                if hashes == 2:
                    (self.plain / "report.txt").write_text("last update")
            return original_hash(path)

        with (
            mock.patch.object(manifest, "sha256_file", side_effect=edit_first_folder),
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.archive(self.cfg, self.deps)
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn("report.txt", ctx.exception.details["diff"]["examples"])  # type: ignore[index]
        self.assertIn(str(self.plain), ctx.exception.message)

    def test_archive_refuses_if_a_plain_folder_disappears(self) -> None:
        self.migrate()

        def move_original(device: str) -> None:
            FakePlatform.detach(self.platform, device)
            self.plain.rename(self.plain.with_suffix(".aside"))

        with (
            mock.patch.object(self.platform, "detach", side_effect=move_original),
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.archive(self.cfg, self.deps)
        self.assertEqual(ctx.exception.exit_code, EXIT_MISMATCH)
        self.assertIn(str(self.plain), ctx.exception.message)
        self.assertIn("finvault archive", ctx.exception.hint)
        self.assertNotIn("delete", str(ctx.exception))

    def test_migrate_refuses_internal_hard_links_before_copying(self) -> None:
        (self.docs / "sub/second").hardlink_to(self.docs / "report.txt")
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("hard-linked", ctx.exception.message)
        self.assertIn("report.txt", ctx.exception.message)
        self.assertIn("sub/second", ctx.exception.message)
        self.assertNotIn("outside", str(ctx.exception))
        self.assertIn("copies", ctx.exception.hint)
        self.assertIn("symlinks", ctx.exception.hint)
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertFalse(self.plain.exists())

    def test_migrate_flags_a_hard_link_outside_the_source(self) -> None:
        (self.docs / "second").hardlink_to(self.docs / "report.txt")
        outside = Path(self.tmp, "elsewhere")
        outside.hardlink_to(self.docs / "report.txt")
        with self.assertRaises(FinvaultError) as ctx:
            self.migrate()
        self.assertIn("report.txt", ctx.exception.message)
        self.assertIn("second", ctx.exception.message)
        self.assertIn("outside", str(ctx.exception))
        self.assertIn("readable", str(ctx.exception))
        self.assertFalse(any(call[0] == "rsync" for call in self.platform.calls))
        self.assertTrue(outside.samefile(self.docs / "report.txt"))


class LockUnlockTest(VaultTestBase):
    def test_fake_attach_hides_plain_files_until_detach(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        docs = cfg.folder("docs")
        platform.attach(cfg.image_path(docs), docs.path, PASSPHRASE)
        self.assertFalse(Path(docs.path, "report.txt").exists())
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(Path(docs.path, "report.txt").read_text(), "report a")
        self.assertEqual(out.data.get("files_outside"), {docs.path: 3})

    def test_unlock_blocks_writes_to_existing_and_new_mountpoints(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        os.rmdir(cfg.folder("notes").path)

        def attach(image: str, path: str, pw: str) -> None:
            self.assertEqual(mode(path), 0)
            with self.assertRaises(PermissionError):
                Path(path, "late").write_text("outside")
            FakePlatform.attach(platform, image, path, pw)

        with mock.patch.object(platform, "attach", side_effect=attach):
            self.assertEqual(vault.unlock(cfg, deps).data["unlocked"], ["docs", "notes"])
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_lock_and_unlock_find_plain_files_even_under_mode_zero(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs = cfg.folder("docs").path
        os.chmod(docs, 0o700)
        Path(docs, "stray").touch()
        os.chmod(docs, 0)
        warnings: list[str] = []
        deps.warn = warnings.append
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["files_outside"], {docs: 1})
        self.assertIn(f"1 file was written into {docs}", warnings[0])
        self.assertIn("Move them aside", warnings[0])
        self.assertNotIn("run finvault lock again", " ".join(warnings))
        out = vault.unlock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn("Move them aside", str(out.data["failed"]))
        self.assertNotIn(docs, platform.mounts.values())
        self.assertEqual(mode(docs), 0)

    def test_unreadable_mountpoint_count_prevents_attach_and_a_clean_lock(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        platform.calls.clear()
        with mock.patch.object(vault, "macattrs", create=True) as attrs:
            attrs.entry_count.side_effect = PermissionError("cannot count entries")
            out = vault.unlock(cfg, deps)
            self.assertEqual(out.exit_code, 1)
            self.assertIn("permissions", str(out.data["failed"]))
            self.assertEqual(platform.calls, [])
            with self.assertRaises(FinvaultError) as ctx:
                vault.lock(cfg, deps)
            self.assertIn("permissions", ctx.exception.hint)
        self.assertTrue(all(mode(f.path) == 0 for f in cfg.folders))

    def test_sweep_hints_after_init_explain_migration(self) -> None:
        cfg = self.vault_config()
        self._vault_history_line(cfg)
        warnings: list[str] = []
        deps = replace(fake_deps(FakePlatform()), warn=warnings.append)
        vault.init(cfg, deps, "docs")
        self.assertIn("finvault migrate docs", str(vault.status(cfg, deps).data["warnings"]))
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        self.assertIn("finvault migrate docs", warnings[-1])
        self.assertNotIn("unlock, then lock", warnings[-1])
        vault.init(cfg, deps, "notes")
        vault.migrate(cfg, deps, "notes")
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, deps)
        self.assertIn("finvault migrate docs", ctx.exception.hint)

    def test_five_lock_unlock_cycles(self) -> None:
        cfg, platform, deps = self.setup_vault()
        for _ in range(5):
            locked = vault.lock(cfg, deps)
            self.assertEqual(sorted(locked.data["locked"]), ["docs", "notes"])  # type: ignore[arg-type]
            for f in cfg.folders:
                self.assertEqual(mode(f.path), 0o000)
            self.assertEqual(platform.mounts, {})
            unlocked = vault.unlock(cfg, deps)
            self.assertEqual(unlocked.exit_code, 0)
            self.assertEqual(sorted(unlocked.data["unlocked"]), ["docs", "notes"])  # type: ignore[arg-type]
            self.assertEqual(Path(cfg.folder("docs").path, "report.txt").read_text(), "report a")

    def test_lock_and_unlock_are_idempotent(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        self.assertEqual(vault.unlock(cfg, deps).data["already_unlocked"], ["docs", "notes"])
        vault.lock(cfg, deps)
        again = vault.lock(cfg, deps)
        self.assertEqual(again.data["already_locked"], ["docs", "notes"])

    def test_lock_finds_busy_terminals_by_process_ancestry_not_cwd(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        # t1 started elsewhere and cd'd into the vault: its zsh (500) runs vim (77).
        # t2 started in the vault but holds nothing there now.
        platform.busy[os.path.realpath(docs)] = [Process(500, "zsh", [docs]), Process(77, "vim", [docs + "/x"])]
        platform.parents = {77: 500, 500: 400, 400: 1, 600: 400}
        platform.terminals = [
            Terminal("t2", docs, "zsh", "Other", pids=(600,)),
            Terminal("t1", self.path("elsewhere"), "zsh", "Work / shell", pids=(400, 500)),
        ]
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, deps)
        self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
        terms = ctx.exception.details["terminals"]
        self.assertEqual(
            terms,
            [
                {
                    "address": "t1",
                    "cwd": self.path("elsewhere"),
                    "where": "Work / shell",
                    "busy_pids": [77, 500],
                    "self": False,
                }
            ],
        )
        self.assertEqual(platform.killed, [])
        self.assertEqual(set(platform.mounts), {os.path.realpath(cfg.image_path(f)) for f in cfg.folders})

    def test_force_ends_only_vault_terminals_then_locks(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        platform.busy[os.path.realpath(docs)] = [Process(77, "claude", [docs])]
        platform.parents = {77: 70, 70: 1, 80: 1}
        platform.terminals = [
            Terminal("t2", docs, "zsh", pids=(80,)),
            Terminal("t1", self.path("elsewhere"), "claude-code", pids=(70,)),
        ]
        out = vault.lock(cfg, deps, force=True)
        self.assertEqual(platform.killed, ["t1"])
        self.assertEqual(out.data["killed"], ["t1"])
        self.assertEqual(platform.mounts, {})

    def test_force_still_refuses_when_a_non_hc_process_holds_files(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        platform.busy[os.path.realpath(docs)] = [Process(88, "Preview", [docs])]
        platform.parents = {88: 1, 70: 1}
        platform.terminals = [Terminal("t1", docs, pids=(70,))]
        platform.kill_clears = False
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, deps, force=True)
        self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
        self.assertEqual(platform.killed, [])
        self.assertEqual(ctx.exception.details["terminals"], [])
        self.assertNotEqual(platform.mounts, {})

    def test_force_never_ends_the_terminal_finvault_runs_in(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        platform.busy[os.path.realpath(docs)] = [Process(70, "zsh", [docs])]
        platform.parents = {os.getpid(): 70, 70: 1}
        platform.terminals = [Terminal("t1", docs, pids=(70,))]
        platform.kill_clears = False
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, deps, force=True)
        self.assertEqual(platform.killed, [])
        self.assertIn("cd out of the vault", ctx.exception.hint)
        self.assertTrue(ctx.exception.details["terminals"][0]["self"])  # type: ignore[index]

    def test_lock_asks_hc_nothing_when_nothing_is_busy(self) -> None:
        cfg, platform, deps = self.setup_vault()
        platform.terminals = None  # hc missing would make this None; idle lock must not need it
        out = vault.lock(cfg, deps)
        self.assertEqual(out.data["terminals"], [])
        self.assertEqual(platform.mounts, {})

    def test_wrong_passphrase_unlocks_nothing_and_relocks_mountpoints(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        platform.calls.clear()
        with self.assertRaises(FinvaultError):
            vault.unlock(cfg, fake_deps(platform, "wrong wrong wrong"))
        self.assertEqual(platform.calls, [])
        self.assertEqual(platform.mounts, {})
        for f in cfg.folders:
            self.assertEqual(mode(f.path), 0o000)

    def test_cancelled_passphrase_prompt_leaves_mountpoints_locked(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)

        def no_passphrase() -> str:
            raise FinvaultError("no passphrase entered")

        def interrupted() -> str:
            self.assertEqual([mode(f.path) for f in cfg.folders], [0, 0])
            raise KeyboardInterrupt

        for prompt in (no_passphrase, interrupted):
            with self.subTest(prompt=prompt.__name__), self.assertRaises((FinvaultError, KeyboardInterrupt)):
                vault.unlock(cfg, replace(deps, ask_passphrase=prompt))
            self.assertEqual(platform.mounts, {})
            for f in cfg.folders:
                self.assertEqual(mode(f.path), 0o000)

    def test_unlock_checks_the_passphrase_before_opening_one_mountpoint_at_a_time(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        events: list[tuple[str, int, int]] = []
        docs, notes = cfg.vault_paths()

        def check(image: str, pw: str) -> bool:
            events.append(("check", mode(docs), mode(notes)))
            return FakePlatform.check_passphrase(platform, image, pw)

        def attach(image: str, path: str, pw: str) -> None:
            events.append((path, mode(docs), mode(notes)))
            FakePlatform.attach(platform, image, path, pw)

        with (
            mock.patch.object(platform, "check_passphrase", side_effect=check),
            mock.patch.object(platform, "attach", side_effect=attach),
        ):
            self.assertEqual(vault.unlock(cfg, deps).exit_code, 0)
        self.assertEqual(events, [("check", 0, 0), (docs, 0, 0), (notes, mode(docs), 0)])

    def test_cancelled_attach_warns_about_plaintext_and_relocks_without_deleting_it(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs, notes = cfg.vault_paths()
        warned: list[str] = []
        late = Path(docs, "late.jsonl")

        def interrupt(_image: str, path: str, _pw: str) -> None:
            os.chmod(path, 0o700)  # another program deliberately opens the mountpoint
            Path(path, late.name).write_text("PRIVATE")
            raise KeyboardInterrupt

        with mock.patch.object(platform, "attach", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            vault.unlock(cfg, replace(deps, warn=warned.append))
        self.assertEqual(platform.mounts, {})
        self.assertEqual([mode(docs), mode(notes)], [0, 0])
        os.chmod(docs, 0o700)
        self.assertEqual(late.read_text(), "PRIVATE")
        self.assertEqual(len(warned), 1)
        self.assertIn(f"1 file was written into {docs}", warned[0])
        self.assertIn("outside the vault", warned[0])
        self.assertIn("Move them aside", warned[0])

    def test_unlock_rechecks_a_new_mountpoint_before_attach(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs, notes = cfg.vault_paths()
        os.rmdir(docs)
        warned: list[str] = []
        mkdir = os.mkdir

        def mkdir_then_write(path: str, mode: int) -> None:
            mkdir(path, mode)
            os.chmod(path, 0o700)  # simulate a program changing permissions too
            Path(path, "first").touch()
            Path(path, "second").touch()

        platform.calls.clear()
        with mock.patch("os.mkdir", side_effect=mkdir_then_write):
            out = vault.unlock(cfg, replace(deps, warn=warned.append))
        self.assertEqual(out.exit_code, 1)
        self.assertEqual([c[2] for c in platform.calls if c[0] == "attach"], [notes])
        self.assertEqual(mode(docs), 0)
        self.assertIn(f"2 files were written into {docs}", warned[0])
        os.chmod(docs, 0o700)
        self.assertEqual(set(os.listdir(docs)), {"first", "second"})

    def test_unlock_warns_and_relocks_when_attach_fails_or_leaves_no_mount(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs, notes = cfg.vault_paths()
        warned: list[str] = []

        def no_mount(_image: str, path: str, _pw: str) -> None:
            os.chmod(path, 0o700)
            Path(path, "late.jsonl").write_text("PRIVATE")
            if path == docs:
                raise FinvaultError("attach failed", "try again")
            # The second attach reports success, but the image isn't at its path.

        with mock.patch.object(platform, "attach", side_effect=no_mount):
            out = vault.unlock(cfg, replace(deps, warn=warned.append))
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["unlocked"], [])
        self.assertEqual(len(warned), 2)
        for path, warning in zip((docs, notes), warned, strict=True):
            self.assertIn(f"1 file was written into {path}", warning)
            self.assertEqual(mode(path), 0)
            os.chmod(path, 0o700)
            self.assertEqual(Path(path, "late.jsonl").read_text(), "PRIVATE")

    def test_unlock_refuses_a_folder_that_still_has_plain_files(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        docs = cfg.folder("docs").path
        original_mode = mode(docs)
        out = vault.unlock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn("holds files", out.data["failed"][0]["reason"])  # type: ignore[index]
        self.assertEqual(platform.mounts, {})
        self.assertEqual(mode(docs), original_mode)

    def test_lock_never_sets_000_on_a_folder_with_files(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        vault.init(cfg, deps, "docs")
        vault.lock(cfg, deps)
        self.assertNotEqual(mode(cfg.folder("docs").path), 0o000)

    def test_lock_runs_the_sweep_before_closing(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        docs = cfg.folder("docs").path
        entry: dict[str, object] = {
            "display": "x",
            "pastedContents": {},
            "timestamp": 1,
            "project": docs,
            "sessionId": "s",
        }
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        out = vault.lock(cfg, deps)
        self.assertEqual(out.data["sweep"]["history_lines"], 1)  # type: ignore[index]
        self.assertEqual(Path(cfg.sweep.history).read_text(), "")
        vault.unlock(cfg, deps)
        archived = Path(docs, ".finvault-sweep", "history.jsonl").read_text()
        self.assertIn('"timestamp": 1', archived)

    def test_lock_refuses_when_the_sweep_cant_read_a_source(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        backup = self.write("claude/file-history/s/backup", "SECRET")
        os.chmod(cfg.sweep.file_history, 0o000)
        try:
            with self.assertRaises(FinvaultError) as ctx:
                vault.lock(cfg, deps)
        finally:
            os.chmod(cfg.sweep.file_history, 0o700)
        self.assertIn("nothing was closed", ctx.exception.message)
        self.assertEqual(len(platform.mounts), 2)
        self.assertEqual(Path(backup).read_text(), "SECRET")

    def _setup_session_backup(self) -> tuple[Config, FakePlatform, vault.Deps, str]:
        cfg, platform, deps = self.setup_vault()
        project = self.path("claude", "projects", "docs")
        self.write("claude/projects/docs/session.jsonl", "{}\n")
        cfg = replace(cfg, folders=(*cfg.folders, Folder("sessions", project)))
        vault.init(cfg, deps, "sessions")
        vault.migrate(cfg, deps, "sessions")
        backup = self.write("claude/file-history/session/sub/backup", "head")
        return cfg, platform, deps, backup

    def test_lock_refuses_an_open_session_backup_before_sweeping(self) -> None:
        cfg, platform, deps, backup = self._setup_session_backup()
        session = self.path("claude", "file-history", "session")
        pending = line(cfg.folder("docs").path, 1)
        history = self.write("claude/history.jsonl", pending)
        platform.busy[session] = [Process(4242, "editor", [backup])]
        with (
            open(backup, "a") as writer,
            mock.patch.object(platform, "open_files", wraps=platform.open_files) as check,
            self.assertRaises(FinvaultError) as ctx,
        ):
            try:
                vault.lock(cfg, deps)
            finally:
                writer.write(" tail")
        self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
        self.assertEqual(ctx.exception.details["busy"], [{"pid": 4242, "command": "editor", "files": [backup]}])
        check.assert_any_call(session, recursive=True)
        self.assertEqual(Path(history).read_bytes(), pending)
        self.assertEqual(Path(backup).read_text(), "head tail")
        self.assertTrue(platform.mounts)

    def test_lock_replans_when_an_editor_recreates_the_backup_at_unlink(self) -> None:
        cfg, _platform, deps, backup = self._setup_session_backup()
        real_unlink = os.unlink
        replacement = self.write("replacement", "new version")

        def save_then_unlink(path: str) -> None:
            if os.path.dirname(path) == os.path.dirname(backup) and os.path.exists(replacement):
                os.replace(replacement, backup)
            real_unlink(path)

        with mock.patch.object(sw.os, "unlink", side_effect=save_then_unlink):
            result = vault.lock(cfg, deps)
        self.assertEqual(result.exit_code, 0)
        vault.unlock(cfg, deps)
        folder = Path(cfg.folder("docs").path, ".finvault-sweep", "file-history", "session", "sub")
        self.assertEqual({p.read_text() for p in folder.iterdir()}, {"head", "new version"})
        self.assertEqual(result.data["sweep"]["file_history_folders"], 1)  # type: ignore[index]

    def test_sweep_reports_files_moved_from_an_unfinished_backup_folder(self) -> None:
        cfg, _platform, deps, backup = self._setup_session_backup()
        stable = self.write("claude/file-history/session/stable", "stable")
        real_copy = sw.shutil.copyfileobj

        def keep_writing(fsrc: BinaryIO, fdst: BinaryIO, length: int = 0) -> None:
            real_copy(fsrc, fdst, length)
            if os.path.samestat(os.fstat(fsrc.fileno()), os.stat(backup)):
                with open(backup, "a") as writer:
                    writer.write(" more")

        with (
            mock.patch.object(sw.shutil, "copyfileobj", side_effect=keep_writing),
            self.assertRaises(ConcurrentChangeError) as ctx,
        ):
            vault.sweep(cfg, deps, dry_run=False)
        self.assertFalse(os.path.exists(stable))
        self.assertNotIn("nothing was changed", str(ctx.exception))
        self.assertIn("run finvault sweep again", ctx.exception.hint)
        counts = ctx.exception.details["sweep"]
        assert isinstance(counts, dict)
        self.assertEqual(counts["file_history_files"], 1)
        self.assertEqual(counts["file_history_folders"], 0)

    def test_lock_never_claims_no_change_after_syncing_backup_copies(self) -> None:
        cfg, _platform, deps, backup = self._setup_session_backup()
        real_sync = sw.fsync_dir
        folder = Path(cfg.folder("docs").path, ".finvault-sweep", "file-history", "session", "sub")

        # A writer that opened after the holder check can still write through its descriptor.
        with open(backup, "ab", buffering=0) as writer:

            def sync_then_write(path: str) -> None:
                real_sync(path)
                if path == str(folder):
                    writer.write(b" more")

            with (
                mock.patch.object(sw, "fsync_dir", side_effect=sync_then_write),
                self.assertRaises(ConcurrentChangeError) as ctx,
            ):
                vault.lock(cfg, deps)
        self.assertTrue(any(folder.iterdir()))
        self.assertEqual(Path(backup).read_text(), "head" + " more" * vault.SWEEP_ATTEMPTS)
        self.assertNotIn("nothing was changed", str(ctx.exception))
        self.assertEqual(ctx.exception.details["sweep"]["copies_retained"], vault.SWEEP_ATTEMPTS)  # type: ignore[index]
        self.assertIn("run finvault lock again to finish", ctx.exception.hint)

    def _changing_paste(self, cfg: Config) -> Path:
        hashes = {"1": {"contentHash": "a"}, "2": {"contentHash": "h"}}
        self.write("claude/history.jsonl", line(cfg.folder("docs").path, 1, pastes=hashes))
        self.write("claude/paste-cache/a.txt", "stable")
        return Path(self.write("claude/paste-cache/h.txt", "partial"))

    def test_lock_restores_only_the_verified_paste_after_a_retry(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        paste = self._changing_paste(cfg)
        real_copy = sw.shutil.copyfileobj

        def finish_paste(fsrc: BinaryIO, fdst: BinaryIO, length: int = 0) -> None:
            real_copy(fsrc, fdst, length)
            if os.path.samestat(os.fstat(fsrc.fileno()), paste.stat()) and paste.read_text() == "partial":
                paste.write_text("partial finished")

        with mock.patch.object(sw.shutil, "copyfileobj", side_effect=finish_paste):
            result = vault.lock(cfg, deps)
        self.assertEqual(result.exit_code, 0)
        with self.subTest(check="totals across passes"):
            counts = result.data["sweep"]
            assert isinstance(counts, dict)
            self.assertEqual(counts["history_lines"], 1)
            self.assertEqual(counts["history_lines_archived"], 1)
            self.assertEqual(counts["paste_files"], 2)
        vault.unlock(cfg, deps)
        cache = Path(cfg.folder("docs").path, ".finvault-sweep", "paste-cache")
        with self.subTest(check="only canonical names"):
            self.assertEqual(sorted(os.listdir(cache)), ["a.txt", "h.txt"])
        self.assertEqual(vault.restore_history(cfg, deps).data["paste_files_restored"], 2)
        self.assertEqual(paste.read_text(), "partial finished")

    def test_lock_counts_an_archive_append_before_a_history_retry_once(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        history = self.write("claude/history.jsonl", line(cfg.folder("docs").path, 1))
        real_append = sw.append_fsync

        def append_then_race(path: str, data: bytes, mode: int = 0o600) -> None:
            real_append(path, data, mode)
            with open(history, "ab") as writer:
                writer.write(line("/elsewhere", 2))

        with mock.patch.object(sw, "append_fsync", side_effect=append_then_race):
            counts = vault.lock(cfg, deps).data["sweep"]
        assert isinstance(counts, dict)
        self.assertEqual(counts["history_lines"], 1)
        self.assertEqual(counts["history_lines_archived"], 1)
        self.assertEqual(Path(history).read_bytes(), line("/elsewhere", 2))

    def test_lock_can_assure_no_change_when_the_plan_keeps_failing(self) -> None:
        cfg, platform, deps = self.setup_vault()
        history = self.write("claude/history.jsonl", line(cfg.folder("docs").path, 1))
        with (
            mock.patch.object(sw, "plan_sweep", side_effect=ConcurrentChangeError(history)),
            self.assertRaises(ConcurrentChangeError) as ctx,
        ):
            vault.lock(cfg, deps)
        self.assertIn("nothing was changed", ctx.exception.message)
        self.assertNotIn("sweep", ctx.exception.details)
        self.assertTrue(platform.mounts)

    def test_lock_reports_partial_progress_when_paste_keeps_changing(self) -> None:
        cfg, platform, deps = self.setup_vault()
        paste = self._changing_paste(cfg)
        real_copy = sw.shutil.copyfileobj

        def keep_writing(fsrc: BinaryIO, fdst: BinaryIO, length: int = 0) -> None:
            real_copy(fsrc, fdst, length)
            if os.path.samestat(os.fstat(fsrc.fileno()), paste.stat()):
                with paste.open("a") as writer:
                    writer.write(" more")

        with (
            mock.patch.object(sw.shutil, "copyfileobj", side_effect=keep_writing),
            self.assertRaises(ConcurrentChangeError) as ctx,
        ):
            vault.lock(cfg, deps)
        error = ctx.exception
        self.assertEqual(error.exit_code, EXIT_CONCURRENT_CHANGE)
        self.assertIn(f"partly swept: moved 1 line and 1 paste before {paste} kept changing", error.message)
        self.assertIn("run finvault lock again to finish", error.hint)
        self.assertNotIn("nothing was changed", str(error))
        self.assertEqual(error.details["path"], str(paste))
        self.assertEqual(error.details["sweep"]["paste_files"], 1)  # type: ignore[index]
        self.assertTrue(platform.mounts)
        self.assertEqual(paste.read_text(), "partial" + " more" * vault.SWEEP_ATTEMPTS)
        cache = Path(cfg.folder("docs").path, ".finvault-sweep", "paste-cache")
        self.assertEqual(os.listdir(cache), ["a.txt"])
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_lock_reports_history_written_while_it_closed_the_images(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        docs = cfg.folder("docs").path
        late: dict[str, object] = {
            "display": "x",
            "pastedContents": {},
            "timestamp": 9,
            "project": docs,
            "sessionId": "s",
        }
        real_detach = platform.detach

        def write_then_detach(device: str) -> None:
            self.write("claude/history.jsonl", json.dumps(late) + "\n")
            real_detach(device)

        platform.detach = write_then_detach  # type: ignore[method-assign]  # a writer races the close
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["history_lines_written_while_locking"], 1)
        self.assertEqual(platform.mounts, {})

    def test_lock_refuses_to_sweep_while_a_process_holds_history_open(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        docs = cfg.folder("docs").path
        entry: dict[str, object] = {"display": "x", "pastedContents": {}, "timestamp": 1, "project": docs}
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        before = Path(cfg.sweep.history).read_bytes()
        platform.busy[os.path.realpath(cfg.sweep.history)] = [Process(4242, "claude", [cfg.sweep.history])]
        status = vault.status(cfg, deps).data
        self.assertEqual(status["history_holders"], [{"pid": 4242, "command": "claude", "files": [cfg.sweep.history]}])
        with self.assertRaises(FinvaultError) as ctx:
            vault.lock(cfg, deps)
        self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
        self.assertEqual(ctx.exception.details["busy"], status["history_holders"])
        self.assertEqual(len(platform.mounts), 2)
        self.assertEqual(Path(cfg.sweep.history).read_bytes(), before)
        with self.assertRaises(FinvaultError):
            vault.restore_history(cfg, deps)
        del platform.busy[os.path.realpath(cfg.sweep.history)]
        self.assertEqual(vault.lock(cfg, deps).data["sweep"]["history_lines"], 1)  # type: ignore[index]

    def test_a_history_holder_does_not_block_a_sweep_that_leaves_history_alone(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        entry: dict[str, object] = {
            "display": "x",
            "pastedContents": {},
            "timestamp": 1,
            "project": self.path("unrelated"),
        }
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        scratch = self.path("scratch", "-x-work-a-Docs")
        os.makedirs(scratch)
        platform.busy[os.path.realpath(cfg.sweep.history)] = [Process(4242, "claude", [cfg.sweep.history])]
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 0)
        self.assertFalse(os.path.exists(scratch))
        self.assertEqual(json.loads(Path(cfg.sweep.history).read_text()), entry)

    def test_a_brief_history_append_does_not_block_lock(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        docs = cfg.folder("docs").path
        entry: dict[str, object] = {"display": "x", "pastedContents": {}, "timestamp": 1, "project": docs}
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        key = os.path.realpath(cfg.sweep.history)
        platform.busy[key] = [Process(4242, "claude", [cfg.sweep.history])]
        real_open = platform.open_files
        checks: list[str] = []

        def closes_after_first_look(path: str, *, recursive: bool = False) -> list[Process]:
            found = real_open(path, recursive=recursive)
            if os.path.realpath(path) == key:
                checks.append(path)
                platform.busy.pop(key, None)
            return found

        platform.open_files = closes_after_first_look  # type: ignore[method-assign]  # the append finishes
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(len(checks), 2)
        self.assertEqual(Path(cfg.sweep.history).read_text(), "")

    def test_lock_reports_a_backup_written_while_it_closed_the_images(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        proj = self.path("claude", "projects", "session-vault")
        self.write("claude/projects/session-vault/sess-a.jsonl", "{}\n")
        cfg = replace(cfg, folders=(*cfg.folders, Folder("sessions", proj)))
        vault.init(cfg, deps, "sessions")
        vault.migrate(cfg, deps, "sessions")
        real_detach = platform.detach

        def write_then_detach(device: str) -> None:
            self.write("claude/file-history/sess-a/backup", "LATE BACKUP")
            real_detach(device)

        platform.detach = write_then_detach  # type: ignore[method-assign]  # a writer races the close
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["written_while_locking"], {"file_history_folders": ["sess-a"]})
        self.assertEqual(platform.mounts, {})

    def test_lock_is_not_clean_when_it_cant_check_backups_after_closing(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep is not None
        file_history = cfg.sweep.file_history
        os.makedirs(file_history, exist_ok=True)
        real_detach = platform.detach

        def lock_backups_then_detach(device: str) -> None:
            os.chmod(file_history, 0o000)
            real_detach(device)

        platform.detach = lock_backups_then_detach  # type: ignore[method-assign]  # inspection fails after close
        try:
            out = vault.lock(cfg, deps)
        finally:
            os.chmod(file_history, 0o700)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["written_while_locking"], {"unreadable": [file_history]})

    def test_lock_waits_for_hdiutil_info_to_drop_a_closed_image(self) -> None:
        cfg, platform, deps = self.setup_vault()
        real_attached = platform.attached_images
        stale: list[Attached] = []
        real_detach = platform.detach

        def detach_and_lag(device: str) -> None:
            stale.extend(a for a in real_attached() if a.device == device)
            real_detach(device)

        def lagging_list() -> list[Attached]:
            out = real_attached() + stale[:]
            stale.clear()  # the next look is current
            return out

        platform.detach = detach_and_lag  # type: ignore[method-assign]  # hdiutil info lags a detach
        platform.attached_images = lagging_list  # type: ignore[method-assign]
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 0, out.data)
        self.assertEqual(sorted(out.data["mode_000"]), ["docs", "notes"])  # type: ignore[arg-type]
        for f in cfg.folders:
            self.assertEqual(mode(f.path), 0o000)

    def test_lock_fails_when_hdiutil_keeps_listing_a_closed_image(self) -> None:
        cfg, platform, deps = self.setup_vault()
        stale = platform.attached_images()

        def stale_after_detach() -> list[Attached]:
            return stale  # every image still listed, however long lock waits

        real_detach = platform.detach

        def detach_then_stale(device: str) -> None:
            real_detach(device)
            platform.attached_images = stale_after_detach  # type: ignore[method-assign]  # hdiutil info never catches up

        platform.detach = detach_then_stale  # type: ignore[method-assign]
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(sorted(out.data["not_mode_000"]), ["docs", "notes"])  # type: ignore[arg-type]

    def test_lock_fails_when_a_mountpoint_is_replaced_by_a_file_during_the_close(self) -> None:
        cfg, platform, deps = self.setup_vault()
        real_detach = platform.detach

        def detach_then_plant_file(device: str) -> None:
            real_detach(device)
            for f in cfg.folders:
                if os.path.isdir(f.path) and f.path not in platform.mounts.values():
                    os.rmdir(f.path)
                    Path(f.path).write_text("PLAINTEXT")

        platform.detach = detach_then_plant_file  # type: ignore[method-assign]  # something swaps the mountpoint
        out = vault.lock(cfg, deps, skip_sweep=True)
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(sorted(out.data["not_mode_000"]), ["docs", "notes"])  # type: ignore[arg-type]
        again = vault.lock(cfg, deps, skip_sweep=True)
        self.assertEqual(again.exit_code, 1, again.data)
        self.assertEqual(sorted(again.data["not_mode_000"]), ["docs", "notes"])  # type: ignore[arg-type]

    def test_lock_never_chmods_the_target_of_a_symlinked_mountpoint(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs = cfg.folder("docs").path
        elsewhere = self.path("elsewhere")
        os.mkdir(elsewhere, 0o755)
        os.chmod(docs, 0o700)
        os.rmdir(docs)
        os.symlink(elsewhere, docs)
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(out.data["not_mode_000"], ["docs"])
        self.assertEqual(mode(elsewhere), 0o755)

    def test_lock_fails_when_a_closed_folder_cant_be_set_to_000(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        real_detach = platform.detach

        def detach_then_drop_a_file(device: str) -> None:
            real_detach(device)
            if docs not in platform.mounts.values():
                os.chmod(docs, 0o700)
                Path(docs, ".stray").write_text("x")

        platform.detach = detach_then_drop_a_file  # type: ignore[method-assign]  # something writes into the mountpoint
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["not_mode_000"], ["docs"])

    def busy_for(self, platform: FakePlatform, times: int) -> list[str]:
        """Make ``platform.detach`` fail as busy ``times`` times per device, then work."""
        real_detach = platform.detach
        tries: list[str] = []

        def busy_then_detach(device: str) -> None:
            tries.append(device)
            if tries.count(device) <= times:
                raise FinvaultError(f"closing {device} failed: Resource busy", "", EXIT_BUSY)
            real_detach(device)

        platform.detach = busy_then_detach  # type: ignore[method-assign]  # macOS holds the volume briefly
        return tries

    def test_lock_retries_a_detach_that_is_briefly_busy(self) -> None:
        cfg, platform, deps = self.setup_vault()
        tries = self.busy_for(platform, 2)
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 0, out.data)
        self.assertEqual(len(tries), 6)
        self.assertEqual(platform.mounts, {})
        for f in cfg.folders:
            self.assertEqual(mode(f.path), 0o000)

    def test_lock_reports_a_detach_that_stays_busy(self) -> None:
        cfg, platform, deps = self.setup_vault()
        tries = self.busy_for(platform, 99)
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, EXIT_BUSY)
        self.assertEqual(len(tries), 2 * vault.DETACH_ATTEMPTS)
        self.assertEqual(sorted(f["name"] for f in out.data["failed"]), ["docs", "notes"])  # type: ignore[union-attr, index]

    def test_lock_reports_a_paste_recreated_while_it_closed_the_images(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        paste = self.write("claude/paste-cache/vault01.txt", "PRIVATE PASTE")
        entry: dict[str, object] = {
            "display": "x",
            "timestamp": 1,
            "project": docs,
            "pastedContents": {"1": {"contentHash": "vault01"}},
        }
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        real_detach = platform.detach

        def detach_then_recreate(device: str) -> None:
            real_detach(device)
            Path(paste).write_text("PRIVATE PASTE")

        platform.detach = detach_then_recreate  # type: ignore[method-assign]  # a writer races the close
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["written_while_locking"], {"paste_files": ["vault01"]})

    def test_lock_on_a_closed_vault_reports_history_left_outside(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        entry: dict[str, object] = {
            "display": "x",
            "pastedContents": {},
            "timestamp": 2,
            "project": cfg.folder("docs").path,
        }
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["traces_outside"], {"history_lines": 1})
        self.assertEqual(vault.lock(cfg, deps, skip_sweep=True).exit_code, 0)

    def _vault_history_line(self, cfg: Config) -> None:
        entry: dict[str, object] = {
            "display": "x",
            "pastedContents": {},
            "timestamp": 2,
            "project": cfg.folder("docs").path,
        }
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")

    def test_a_vault_never_migrated_is_told_to_init_the_archive_folder(self) -> None:
        cfg = self.vault_config()
        self._vault_history_line(cfg)
        warned: list[str] = []
        deps = replace(fake_deps(FakePlatform()), warn=warned.append)
        hint = "run finvault init docs and finvault migrate docs, then finvault lock"
        st = vault.status(cfg, deps)
        self.assertEqual(len(st.data["warnings"]), 1)  # type: ignore[arg-type]
        self.assertIn(hint, st.data["warnings"][0])  # type: ignore[index]
        self.assertNotIn("unlock", st.data["warnings"][0])  # type: ignore[index]
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["traces_outside"], {"history_lines": 1})
        self.assertEqual(len(warned), 1)
        self.assertIn(hint, warned[0])

    def test_a_closed_vault_with_an_archive_image_is_told_to_unlock(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        self._vault_history_line(cfg)
        warned: list[str] = []
        deps = replace(deps, warn=warned.append)
        st = vault.status(cfg, deps)
        self.assertEqual(
            st.data["warnings"], ["vault history lines are waiting outside the vault; unlock, then lock to sweep them"]
        )
        self.assertEqual(vault.lock(cfg, deps).exit_code, 1)
        self.assertEqual(len(warned), 1)
        self.assertTrue(warned[0].endswith("; unlock, then lock to sweep them"))

    def test_lock_on_a_closed_vault_reports_a_folder_not_at_000(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs = cfg.folder("docs").path
        os.chmod(docs, 0o700)
        Path(docs, "stray").write_text("PRIVATE")
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["not_mode_000"], ["docs"])
        self.assertEqual(out.data["already_locked"], ["notes"])

    def test_whole_projects_folder_in_the_vault_sweeps_every_backup(self) -> None:
        cfg = self.vault_config()
        projects = self.path("claude", "projects")
        self.write("claude/projects/project-one/sess-a.jsonl", "{}\n")
        backup = self.write("claude/file-history/sess-a/backup", "PRIVATE BACKUP")
        cfg = replace(cfg, folders=(cfg.folder("docs"), Folder("sessions", projects)))
        platform = FakePlatform()
        deps = fake_deps(platform)
        for f in cfg.folders:
            vault.init(cfg, deps, f.name)
            vault.migrate(cfg, deps, f.name)
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 0, out.data)
        self.assertFalse(os.path.exists(backup))

    def test_unlock_reports_a_folder_it_cant_prepare_and_unlocks_the_rest(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        notes = cfg.folder("notes").path
        os.rmdir(notes)
        # Only the missing mountpoint needs mkdir. Renaming the fake image
        # into the other mountpoint needs a writable parent.
        with mock.patch("os.mkdir", side_effect=PermissionError("cannot create mountpoint")):
            out = vault.unlock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["unlocked"], ["docs"])
        self.assertEqual([f["name"] for f in out.data["failed"]], ["notes"])  # type: ignore[union-attr, index]
        self.assertIn(os.path.realpath(cfg.image_path(cfg.folder("docs"))), platform.mounts)

    def test_an_interrupted_unlock_relocks_every_folder_it_prepared(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        docs, notes = cfg.vault_paths()
        real_prepare = vault._prepare_mountpoint  # pyright: ignore[reportPrivateUsage]  # inject a Ctrl-C mid-way

        def prepare_then_interrupt(path: str) -> None:
            real_prepare(path)
            if path == notes:
                self.assertEqual(mode(docs), 0o000)
                raise KeyboardInterrupt

        # Fail the first attach so both folders are closed when the second preparation is interrupted.
        with (
            mock.patch.object(platform, "attach", side_effect=FinvaultError("attach failed")) as attach,
            mock.patch.object(vault, "_prepare_mountpoint", side_effect=prepare_then_interrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            vault.unlock(cfg, deps)
        attach.assert_called_once()
        for f in cfg.folders:
            self.assertEqual(mode(f.path), 0o000)

    def test_verify_ignores_the_sweep_archive_written_after_migrate(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        entry: dict[str, object] = {
            "display": "x",
            "pastedContents": {},
            "timestamp": 1,
            "project": docs,
            "sessionId": "s",
        }
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        vault.lock(cfg, deps)
        vault.unlock(cfg, deps)
        self.assertTrue(os.path.isdir(os.path.join(docs, ".finvault-sweep")))
        self.assertEqual(vault.verify(cfg, deps).exit_code, 0)

    def test_status_and_verify(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        st = vault.status(cfg, deps)
        self.assertTrue(all(f["unlocked"] for f in st.data["folders"]))  # type: ignore[union-attr, index]
        self.assertEqual(vault.verify(cfg, deps).exit_code, 0)
        Path(cfg.folder("docs").path, "report.txt").write_text("edited")
        self.assertEqual(vault.verify(cfg, deps).exit_code, EXIT_MISMATCH)
        vault.lock(cfg, deps)
        st = vault.status(cfg, deps)
        self.assertEqual([f["mountpoint_mode"] for f in st.data["folders"]], ["0o0", "0o0"])  # type: ignore[index, union-attr]
        with self.assertRaises(FinvaultError):
            vault.verify(cfg, deps)


class CommandOverlapTest(VaultTestBase):
    def test_only_writers_to_the_same_vault_refuse_a_busy_lock(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        other = self.vault_config("b")
        path = Path(cfg.state_dir, "command.lock")
        with path.open("w+") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            holder.write("4321\n")
            holder.flush()
            self.assertEqual(vault.status(cfg, deps).exit_code, 0)
            self.assertEqual(vault.verify(cfg, deps).exit_code, 0)
            self.assertEqual(vault.sweep(cfg, deps, dry_run=True).exit_code, 0)
            self.assertTrue(vault.init(other, deps, "docs").data["created"])
            for name, command in (
                ("init", lambda: vault.init(cfg, deps, "docs")),
                ("resize", lambda: vault.resize(cfg, deps, "docs", "50g")),
                ("migrate", lambda: vault.migrate(cfg, deps, "notes")),
                ("archive", lambda: vault.archive(cfg, deps)),
                ("unlock", lambda: vault.unlock(cfg, deps)),
                ("sweep", lambda: vault.sweep(cfg, deps, dry_run=False)),
                ("restore-history", lambda: vault.restore_history(cfg, deps)),
                ("lock", lambda: vault.lock(cfg, deps, force=True, skip_sweep=True)),
            ):
                with self.subTest(command=name):
                    with self.assertRaises(FinvaultError) as ctx:
                        command()
                    self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
                    self.assertEqual(
                        ctx.exception.message, "another finvault command is running on this vault (pid 4321)"
                    )
                    self.assertIn("wait for it to finish", ctx.exception.hint)
            self.assertEqual(path.read_text(), "4321\n")
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertEqual(mode(str(path)), 0o600)

    def test_lock_cannot_detach_images_during_migration(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        vault.migrate(cfg, deps, "docs")
        vault.init(cfg, deps, "notes")

        def try_lock_then_copy(src: str, dst: str, name: str = "<name>") -> None:
            with self.assertRaises(FinvaultError) as ctx:
                vault.lock(cfg, deps)
            self.assertEqual(ctx.exception.exit_code, EXIT_BUSY)
            self.assertIn(f"(pid {os.getpid()})", ctx.exception.message)
            self.assertEqual(set(vault.attached_by_folder(cfg, deps)), {"docs", "notes"})
            FakePlatform.rsync(platform, src, dst)

        with mock.patch.object(platform, "rsync", side_effect=try_lock_then_copy):
            self.assertEqual(vault.migrate(cfg, deps, "notes").exit_code, 0)
        self.assertEqual(os.listdir(cfg.mnt_dir), [])
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_command_lock_preserves_unexpected_files_and_link_targets(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        os.mkdir(cfg.state_dir)
        path = Path(cfg.state_dir, "command.lock")
        target = self.write("elsewhere", "keep")
        for link in (os.symlink, os.link):
            with self.subTest(link=link):
                link(target, path)
                with self.assertRaises(FinvaultError) as ctx:
                    vault.init(cfg, deps, "docs")
                self.assertTrue(ctx.exception.hint)
                self.assertEqual(Path(target).read_text(), "keep")
            path.unlink()
        path.write_text("keep")
        with self.assertRaises(FinvaultError):
            vault.init(cfg, deps, "docs")
        self.assertEqual(path.read_text(), "keep")

    def test_interrupted_init_releases_the_lock_without_replacing_the_file(self) -> None:
        cfg = self.vault_config()
        deps = fake_deps(FakePlatform())
        path = Path(cfg.state_dir, "command.lock")

        def cancel() -> str:
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_text(), f"{os.getpid()}\n")
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            vault.init(cfg, replace(deps, ask_new_passphrase=cancel), "docs")
        inode = path.stat().st_ino
        self.assertTrue(vault.init(cfg, deps, "docs").data["created"])
        self.assertEqual(path.stat().st_ino, inode)

    def test_migrate_refuses_if_the_temporary_mountpoint_disappears(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")

        def lose_mount(_image: str, mountpoint: str, _passphrase: str) -> None:
            os.rmdir(mountpoint)

        with mock.patch.object(platform, "attach", side_effect=lose_mount), self.assertRaises(FinvaultError) as ctx:
            vault.migrate(cfg, deps, "docs")
        self.assertIn("migrate", ctx.exception.hint)
        self.assertFalse(any(call[0] == "rsync" for call in platform.calls))
        self.assertEqual(os.listdir(cfg.mnt_dir), [])
        self.assertEqual(Path(cfg.folder("docs").path, "report.txt").read_text(), "report a")

    def test_migrate_requires_a_real_mount_despite_a_matching_image_record(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")
        with mock.patch.object(platform, "is_mount", return_value=False), self.assertRaises(FinvaultError) as ctx:
            vault.migrate(cfg, deps, "docs")
        self.assertIn("migrate", ctx.exception.hint)
        self.assertFalse(any(call[0] == "rsync" for call in platform.calls))
        self.assertEqual(Path(cfg.folder("docs").path, "report.txt").read_text(), "report a")
        self.assertEqual(os.listdir(cfg.mnt_dir), [])
        self.assertEqual(platform.mounts, {})

    def test_migrate_refuses_a_mount_belonging_to_a_different_image(self) -> None:
        cfg = self.vault_config()
        platform = FakePlatform()
        deps = fake_deps(platform)
        vault.init(cfg, deps, "docs")

        def swapped_mounts() -> list[Attached]:
            attached = FakePlatform.attached_images(platform)
            if not attached:
                return []
            return [
                replace(attached[0], mount_points=(self.path("elsewhere"),)),
                replace(attached[0], image_path=cfg.image_path(cfg.folder("notes"))),
            ]

        with (
            mock.patch.object(platform, "attached_images", side_effect=swapped_mounts),
            self.assertRaises(FinvaultError) as ctx,
        ):
            vault.migrate(cfg, deps, "docs")
        self.assertIn("migrate", ctx.exception.hint)
        self.assertFalse(any(call[0] == "rsync" for call in platform.calls))
        self.assertFalse(os.path.exists(cfg.folder("docs").path + ".plain"))
        self.assertEqual(os.listdir(cfg.mnt_dir), [])

    def test_lock_reports_an_image_attached_during_detach(self) -> None:
        cfg, platform, deps = self.setup_vault()
        notes = cfg.folder("notes")
        image = cfg.image_path(notes)
        platform.detach(platform.devices[os.path.realpath(image)])

        def detach_then_attach_notes(device: str) -> None:
            FakePlatform.detach(platform, device)
            platform.attach(image, notes.path, deps.ask_passphrase())

        with mock.patch.object(platform, "detach", side_effect=detach_then_attach_notes):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(out.data["not_mode_000"], ["notes"])
        self.assertEqual(out.data["mode_000"], ["docs"])
        self.assertEqual(Path(notes.path, "todo.md").read_text(), "- item\n")

    def test_lock_rechecks_an_initially_empty_inventory(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        notes = cfg.folder("notes")
        elsewhere = self.path("elsewhere")
        os.mkdir(elsewhere)
        platform.attach(cfg.image_path(notes), elsewhere, deps.ask_passphrase())
        with mock.patch.object(platform, "attached_images", side_effect=[[], platform.attached_images()]):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1, out.data)
        self.assertEqual(out.data["not_mode_000"], ["notes"])
        self.assertEqual(out.data["already_locked"], ["docs"])


class TwoVaultsTest(VaultTestBase):
    def test_two_vaults_keep_separate_state_and_passphrases(self) -> None:
        cfg_a = self.vault_config("a")
        cfg_b = self.vault_config("b")
        platform = FakePlatform()
        deps_a = fake_deps(platform, "passphrase for vault a")
        deps_b = fake_deps(platform, "passphrase for vault b")
        for cfg, deps in ((cfg_a, deps_a), (cfg_b, deps_b)):
            for f in cfg.folders:
                vault.init(cfg, deps, f.name)
                vault.migrate(cfg, deps, f.name)
        self.assertNotEqual(cfg_a.state_dir, cfg_b.state_dir)
        self.assertEqual(sorted(os.listdir(cfg_a.images_dir)), ["docs.sparsebundle", "notes.sparsebundle"])
        self.assertEqual(sorted(os.listdir(cfg_b.images_dir)), ["docs.sparsebundle", "notes.sparsebundle"])

        # Locking vault a leaves vault b's images attached.
        vault.lock(cfg_a, deps_a)
        self.assertEqual(vault.attached_by_folder(cfg_a, deps_a), {})
        self.assertEqual(set(vault.attached_by_folder(cfg_b, deps_b)), {"docs", "notes"})

        # Vault b's passphrase does not open vault a.
        with self.assertRaises(FinvaultError):
            vault.unlock(cfg_a, deps_b)
        self.assertEqual(vault.unlock(cfg_a, deps_a).data["unlocked"], ["docs", "notes"])

        # Each vault's checksum lists live in its own images.
        self.assertEqual(Path(cfg_a.folder("docs").path, "report.txt").read_text(), "report a")
        self.assertEqual(Path(cfg_b.folder("docs").path, "report.txt").read_text(), "report b")

    def test_a_state_dir_cannot_be_shared_by_two_configs(self) -> None:
        cfg_a = self.vault_config("a")
        deps = fake_deps(FakePlatform())
        vault.init(cfg_a, deps, "docs")
        clash = make_config(
            self.tmp,
            {"state_dir": "~/state-a", "folders": [{"name": "x", "path": "~/work-x/X"}]},
            name="config-other.toml",
        )
        with self.assertRaises(FinvaultError) as ctx:
            vault.init(clash, deps, "x")
        self.assertIn("belongs to another vault", ctx.exception.message)


class CliTest(VaultTestBase):
    def test_passphrase_prompts_refuse_getpass_fallback_before_reading_stdin(self) -> None:
        for prompt, command, confirm in (
            (cli.ask_passphrase, "unlock", False),
            (cli.ask_new_passphrase, "init", False),
            (cli.ask_new_passphrase, "init", True),
        ):
            stdin = io.StringIO((PASSPHRASE + "\n") * 2)
            stderr = io.StringIO()
            # For confirmation only, let the first prompt succeed before the terminal goes away.
            replies = [PASSPHRASE, mock.DEFAULT] if confirm else None
            with (
                self.subTest(command=command, confirm=confirm),
                mock.patch("sys.stdin", stdin),
                redirect_stderr(stderr),
                mock.patch("getpass.os.open", side_effect=no_tty_open),
                mock.patch("getpass.getpass", wraps=getpass.getpass, side_effect=replies),
            ):
                with self.assertRaises(FinvaultError) as ctx:
                    prompt()
                self.assertEqual(stdin.tell(), 0)
                self.assertEqual(ctx.exception.message, "the passphrase must be typed at a terminal")
                self.assertEqual(ctx.exception.hint, f"run finvault {command} in a terminal window")
                self.assertNotIn(PASSPHRASE, stderr.getvalue())

    def test_terminal_refusal_names_the_command_that_prompted(self) -> None:
        cfg, platform, _deps = self.setup_vault()
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "load_config", return_value=cfg),
            mock.patch.object(cli, "MacPlatform", return_value=platform),
            mock.patch("getpass.os.open", side_effect=no_tty_open),
            mock.patch("sys.stdin", io.StringIO("redirected input\n")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(cli.main(["archive"]), 1)
        self.assertEqual(json.loads(out.getvalue())["hint"], "run finvault archive in a terminal window")
        self.assertIn("the passphrase must be typed at a terminal", err.getvalue())

    def run_cli(self, argv: list[str], deps: vault.Deps) -> tuple[int, dict[str, object], str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv, deps)
        return code, json.loads(out.getvalue()), err.getvalue()

    def test_cli_prints_json_and_actionable_errors(self) -> None:
        deps = fake_deps(FakePlatform())
        code, payload, err = self.run_cli(["--config", self.path("missing.toml"), "status"], deps)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("config.example.toml", str(payload["hint"]))
        self.assertIn("what to do", err)

    def test_resize_reports_the_actual_caps_and_stays_locked(self) -> None:
        cfg, platform, deps = self.setup_vault()
        vault.lock(cfg, deps)
        folder = cfg.folder("docs")
        image = cfg.image_path(folder)
        platform.limits[image] = (16, 4096)
        prompt = mock.Mock(wraps=deps.ask_passphrase)
        with mock.patch.object(cli, "load_config", return_value=cfg):
            code, payload, err = self.run_cli(["resize", "docs", "50g"], replace(deps, ask_passphrase=prompt))
        self.assertEqual((code, err), (0, ""))
        prompt.assert_called_once_with()
        self.assertEqual(payload["name"], "docs")
        self.assertEqual(payload["old_size_mb"], 4096)
        self.assertEqual(payload["new_size_mb"], 51200)
        self.assertIn(("resize", image, "50g"), platform.calls)
        self.assertEqual(mode(folder.path), 0)
        self.assertEqual(platform.mounts, {})
        vault.unlock(cfg, deps)
        self.assertEqual(vault.verify(cfg, deps).exit_code, 0)

    def test_interrupted_lock_reports_closed_and_open_images(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep
        cfg = replace(cfg, sweep=replace(cfg.sweep, archive_folder="notes"))
        detach = platform.detach

        def interrupt_second(device: str) -> None:
            if len(platform.mounts) == 1:
                raise KeyboardInterrupt
            detach(device)

        with (
            mock.patch.object(cli, "load_config", return_value=cfg),
            mock.patch.object(platform, "detach", side_effect=interrupt_second),
        ):
            try:
                code, payload, err = self.run_cli(["lock", "--json"], deps)
            except KeyboardInterrupt:
                self.fail("lock let KeyboardInterrupt escape")
        self.assertEqual(code, 130)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["interrupted"])
        self.assertEqual(payload["closed"], ["docs"])
        self.assertEqual(payload["still_open"], ["notes"])
        self.assertNotIn("Traceback", err)
        self.assertEqual(mode(cfg.folder("docs").path), 0)
        self.assertNotEqual(mode(cfg.folder("notes").path), 0)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)

    def test_archive_only_recommends_deleting_verified_originals(self) -> None:
        # A comma in a path must not make it look like two separate deletion targets.
        cfg = replace(
            self.vault_config(),
            folders=(Folder("docs", self.path("one.plain, /Docs")), Folder("notes", self.path("two/Docs"))),
        )
        original = cfg.folder("docs").path + ".plain"
        self.write("one.plain, /Docs.plain/a", "first")
        self.write("two/Docs.plain/b", "second")
        renamed = self.path("two/Renamed.plain")
        os.rename(cfg.folder("notes").path + ".plain", renamed)
        with mock.patch.object(cli, "load_config", return_value=cfg):
            code, payload, _err = self.run_cli(["archive", "--json"], fake_deps(FakePlatform()))
        self.assertEqual(code, 0)
        self.assertEqual(payload["folders"], ["docs"])
        self.assertEqual(payload["next"], f"delete these .plain folders once you are sure: {original!r}")
        self.assertTrue(os.path.isdir(renamed))

    def test_lock_reports_disk_full_at_first_archive_append(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        line = json.dumps({"project": docs}) + "\n"
        history = self.write("claude/history.jsonl", line)
        archive = os.path.join(docs, ".finvault-sweep", "history.jsonl")
        with (
            mock.patch.object(cli, "load_config", return_value=cfg),
            mock.patch("finvault.sweep.append_fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")),
        ):
            code, payload, err = self.run_cli(["lock", "--json"], deps)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["command"], "lock")
        self.assertEqual(payload["path"], archive)
        self.assertIn("No space left", str(payload["error"]))
        self.assertIn("the image for docs is full", str(payload["hint"]))
        self.assertIn("finvault resize docs", str(payload["hint"]))
        self.assertIn("free up disk space on", str(payload["hint"]))
        self.assertIn("part of the work may have finished", str(payload["hint"]))
        self.assertIn("run finvault status", str(payload["hint"]))
        self.assertIn(str(payload["hint"]), err)
        self.assertEqual(Path(history).read_text(), line)
        self.assertEqual(len(platform.mounts), 2)

    def test_full_archive_copy_names_the_image_even_without_an_error_path(self) -> None:
        cfg, platform, deps = self.setup_vault()
        assert cfg.sweep
        cfg = replace(cfg, sweep=replace(cfg.sweep, archive_folder="notes"))
        entry = {"project": cfg.folder("docs").path, "pastedContents": {"1": {"contentHash": "h"}}}
        self.write("claude/history.jsonl", json.dumps(entry) + "\n")
        paste = Path(self.write("claude/paste-cache/h.txt", "private"))
        for command in ("sweep", "lock"):
            with (
                self.subTest(command=command),
                mock.patch.object(cli, "load_config", return_value=cfg),
                mock.patch("finvault.sweep.shutil.copyfileobj", side_effect=OSError(errno.ENOSPC, "full")),
            ):
                code, payload, err = self.run_cli([command], deps)
                self.assertEqual(code, 1)
                self.assertIn("the image for notes is full", str(payload["hint"]))
                self.assertIn("finvault resize notes <bigger size>", err)
                self.assertIn("lock --skip-sweep", err)
                self.assertIn(cfg.folder("notes").path, str(payload["path"]))
                self.assertEqual(paste.read_text(), "private")
                self.assertEqual(len(platform.mounts), 2)

    def test_disk_full_outside_the_vault_does_not_suggest_resize(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        path = cfg.folder("docs").path + ".plain/note"
        with (
            mock.patch.object(cli, "load_config", return_value=cfg),
            mock.patch.object(vault, "sweep", side_effect=OSError(errno.ENOSPC, "full", path)),
        ):
            code, payload, _err = self.run_cli(["sweep"], deps)
        self.assertEqual(code, 1)
        self.assertIn("free up disk space", str(payload["hint"]))
        self.assertNotIn("resize", str(payload["hint"]))

    def test_full_image_when_creating_the_archive_points_to_resize(self) -> None:
        cfg, platform, deps = self.setup_vault()
        self.write("claude/history.jsonl", line(cfg.folder("docs").path, 1))
        with (
            mock.patch.object(cli, "load_config", return_value=cfg),
            mock.patch.object(sw, "ensure_dir_inside", side_effect=OSError(errno.ENOSPC, "full")),
        ):
            code, payload, _err = self.run_cli(["lock"], deps)
        self.assertEqual(code, 1)
        self.assertEqual(payload["path"], cfg.sweep_archive_dir())
        self.assertIn("finvault resize docs", str(payload["hint"]))
        self.assertEqual(len(platform.mounts), 2)

    def test_sweep_reports_a_sync_failure_after_history_was_archived(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        line = json.dumps({"project": docs}) + "\n"
        history = self.write("claude/history.jsonl", line)
        with (
            mock.patch.object(cli, "load_config", return_value=cfg),
            mock.patch("finvault.sweep.fsync_dir", side_effect=OSError(errno.EIO, "Input/output error")),
        ):
            code, payload, err = self.run_cli(["sweep"], deps)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["path"], os.path.dirname(history))
        self.assertIn("part of the work may have finished", str(payload["hint"]))
        self.assertIn("run finvault status", err)
        self.assertEqual(Path(history).read_text(), "")
        self.assertEqual(Path(docs, ".finvault-sweep", "history.jsonl").read_text(), line)

    def test_unreadable_history_reports_permissions_and_when_to_check_progress(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        history = self.write("claude/history.jsonl", "", mode=0o000)
        with mock.patch.object(cli, "load_config", return_value=cfg):
            code, payload, err = self.run_cli(["restore-history"], deps)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["path"], history)
        self.assertIn(f"fix the permissions on {history}", str(payload["hint"]))
        self.assertIn(str(payload["hint"]), err)
        self.assertIn("run finvault status", err)
        # The sweep plan reports an unreadable history as a problem rather than failing on it.
        problem = f"can't read {history}. Fix its permissions, then lock again"
        with mock.patch.object(cli, "load_config", return_value=cfg):
            code, payload, _err = self.run_cli(["sweep"], deps)
        self.assertEqual(code, 1)
        self.assertIn(problem, payload["problems"])  # type: ignore[operator]
        with mock.patch.object(cli, "load_config", return_value=cfg):
            code, payload, _err = self.run_cli(["status"], deps)
        self.assertEqual(code, 0)
        self.assertIn(problem, payload["sweep_pending"]["problems"])  # type: ignore[index]

    def test_filesystem_error_without_a_filename_still_gives_a_next_step(self) -> None:
        with mock.patch.object(cli, "load_config", side_effect=OSError(errno.EIO, "Input/output error")):
            code, payload, err = self.run_cli(["status"], fake_deps(FakePlatform()))
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("Input/output error", str(payload["error"]))
        self.assertTrue(payload["hint"])
        self.assertIn("what to do", err)

    def test_cli_status_reads_the_given_config(self) -> None:
        cfg = self.vault_config()
        config_text = f'state_dir = "{cfg.state_dir}"\n' + "".join(
            f'[[folders]]\nname = "{f.name}"\npath = "{f.path}"\n' for f in cfg.folders
        )
        self.write("cli.toml", config_text)
        code, payload, _err = self.run_cli(["status", "--config", self.path("cli.toml")], fake_deps(FakePlatform()))
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual([f["name"] for f in payload["folders"]], ["docs", "notes"])  # type: ignore[union-attr, index]


if __name__ == "__main__":
    unittest.main()

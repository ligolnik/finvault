"""Sweep refusals and recovery across lock and restore, using only fake images."""

from __future__ import annotations

import errno
import os
from dataclasses import replace
from pathlib import Path
from unittest import mock

from finvault import sweep as sw
from finvault import vault
from finvault.errors import FinvaultError
from tests.test_sweep import line
from tests.test_vault import VaultTestBase


class SweepSafetyTest(VaultTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg, self.platform, self.deps = self.setup_vault()
        assert self.cfg.sweep is not None
        self.settings = self.cfg.sweep
        self.docs = self.cfg.folder("docs").path
        self.archive = Path(self.docs, self.settings.archive_subdir)
        self.history = Path(self.settings.history)
        self.paste = Path(self.settings.paste_cache, "h.txt")
        self.entry = line(self.docs, 10, "private prompt", {"1": {"contentHash": "h"}})

    def refused_lock(self) -> str:
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertEqual(len(self.platform.mounts), 2)
        self.assertTrue(caught.exception.hint)
        return str(caught.exception.details["problems"])

    def test_unreadable_archive_blocks_lock_until_the_paste_can_be_found(self) -> None:
        self.archive.mkdir()
        index = self.archive / sw.ARCHIVE_HISTORY
        index.write_bytes(self.entry)
        self.write("claude/paste-cache/h.txt", "paste")
        index.chmod(0)
        problems = self.refused_lock()
        self.assertIn(f"can't read the sweep archive {index}", problems)
        self.assertIn("permissions", problems)
        self.assertTrue(self.paste.exists())
        index.chmod(0o600)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(self.paste.exists())

    def test_unreadable_cache_blocks_lock_even_without_hashes(self) -> None:
        self.write("claude/paste-cache/.finvault-interrupted.tmp", "paste")
        cache = self.paste.parent
        cache.chmod(0)
        try:
            self.assertIn(str(cache), self.refused_lock())
        finally:
            cache.chmod(0o700)

    def test_unreadable_history_folder_blocks_the_temp_scan(self) -> None:
        self.write("claude/.history.jsonl.interrupted.tmp", self.entry)
        self.history.parent.chmod(0o300)
        try:
            self.assertIn(str(self.history.parent), self.refused_lock())
        finally:
            self.history.parent.chmod(0o700)

    def test_inaccessible_history_folder_is_reported_before_close(self) -> None:
        self.write("claude/.history.jsonl.interrupted.tmp", self.entry)
        self.history.parent.chmod(0)
        try:
            self.assertIn(str(self.history.parent), self.refused_lock())
        finally:
            self.history.parent.chmod(0o700)

    def test_restore_reports_unreadable_pastes_and_can_retry(self) -> None:
        cache = self.archive / sw.ARCHIVE_PASTE_CACHE
        cache.mkdir(parents=True)
        (self.archive / sw.ARCHIVE_HISTORY).write_bytes(self.entry)
        (cache / "h.txt").write_text("paste")
        cache.chmod(0)
        try:
            with self.assertRaises(FinvaultError) as caught:
                vault.restore_history(self.cfg, self.deps)
        finally:
            cache.chmod(0o700)
        self.assertEqual(caught.exception.exit_code, 1)
        self.assertIn(f"can't read {cache}", caught.exception.message)
        self.assertIn("restored 1 line but no pastes", caught.exception.message)
        self.assertIn("restore-history", caught.exception.hint)
        self.assertEqual(self.history.read_bytes(), self.entry)
        self.assertFalse(self.paste.exists())
        retry = vault.restore_history(self.cfg, self.deps)
        self.assertEqual(retry.data, {"history_lines_restored": 0, "paste_files_restored": 1})
        self.assertEqual(self.paste.read_text(), "paste")

    def short_append(self, following: bytes = b"") -> bytes:
        kept = line("/elsewhere", 1)
        self.write("claude/history.jsonl", kept + line(self.docs, 2))
        late = line("/elsewhere", 3)
        real_replace, real_append = os.replace, sw.append_fsync

        def append_then_replace(src: str, dst: str) -> None:
            if dst == str(self.history):
                real_append(dst, late)
            real_replace(src, dst)

        def short_write(path: str, data: bytes, mode: int) -> None:
            if path == str(self.history):
                real_append(path, data[:11], mode)
                if following:
                    real_append(path, following, mode)
                raise OSError(errno.ENOSPC, "disk full")
            real_append(path, data, mode)

        with (
            mock.patch.object(sw.os, "replace", side_effect=append_then_replace),
            mock.patch.object(sw, "append_fsync", side_effect=short_write),
            self.assertRaises(OSError),
        ):
            vault.lock(self.cfg, self.deps)
        self.assertEqual((self.archive / sw.ARCHIVE_OVERFLOW).read_bytes(), late)
        return kept

    def test_short_append_leaves_the_next_prompt_and_paste_sweepable(self) -> None:
        kept = self.short_append()
        self.assertEqual(self.history.read_bytes(), kept)
        sw.append_fsync(str(self.history), self.entry)
        self.write("claude/paste-cache/h.txt", "paste")
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertEqual(self.history.read_bytes(), kept)
        self.assertFalse(self.paste.exists())

    def test_short_append_preserves_a_concurrent_writer_and_blocks_lock(self) -> None:
        kept = self.short_append(following=self.entry)
        self.assertEqual(self.history.read_bytes(), kept + b'{"display":' + self.entry)
        self.assertIn("damaged line", self.refused_lock())

    def test_lock_reports_only_damaged_lines_mentioning_the_vault(self) -> None:
        other = b"broken\n" + line("/elsewhere", 1, self.docs)
        self.write("claude/history.jsonl", other + b'{"display":' + self.entry)
        problems = self.refused_lock()
        self.assertIn("history.jsonl has a damaged line that mentions the vault (line 3)", problems)
        self.assertNotIn("private prompt", problems)
        self.history.write_bytes(other)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertEqual(self.history.read_bytes(), other)

    def test_damaged_vault_line_is_reported_during_and_after_close(self) -> None:
        real_detach = self.platform.detach

        def write_then_detach(device: str) -> None:
            self.write("claude/history.jsonl", b'{"display":' + self.entry)
            real_detach(device)

        with mock.patch.object(self.platform, "detach", side_effect=write_then_detach):
            out = vault.lock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn("damaged line", str(out.data["written_while_locking"]))
        again = vault.lock(self.cfg, self.deps)
        self.assertEqual(again.exit_code, 1)
        self.assertIn("damaged line", str(again.data["traces_outside"]))

    def test_symlinked_paste_blocks_lock_before_the_rewrite(self) -> None:
        self.write("claude/history.jsonl", self.entry)
        target = self.write("claude/paste-cache/original.txt", "paste")
        self.paste.symlink_to(target)
        problems = self.refused_lock()
        self.assertIn(f"{self.paste} is a symlink", problems)
        self.assertIn("replace it", problems)
        self.assertEqual(self.history.read_bytes(), self.entry)
        self.assertTrue(self.paste.is_symlink())
        self.assertFalse(self.archive.exists())

    def test_restore_rejects_a_linked_archive_before_trimming_either_file(self) -> None:
        first = vault.restore_history(self.cfg, self.deps)
        self.assertEqual(first.data, {"history_lines_restored": 0, "paste_files_restored": 0})
        self.assertFalse(self.archive.exists())
        elsewhere = Path(self.tmp, "elsewhere")
        elsewhere.mkdir()
        self.archive.symlink_to(elsewhere)
        for name in (sw.ARCHIVE_HISTORY, sw.ARCHIVE_OVERFLOW):
            (elsewhere / name).write_bytes(b'{"display":"hi"}')
        with self.assertRaises(FinvaultError) as caught:
            vault.restore_history(self.cfg, self.deps)
        self.assertIn("symlink", caught.exception.message)
        self.assertTrue(caught.exception.hint)
        for name in (sw.ARCHIVE_HISTORY, sw.ARCHIVE_OVERFLOW):
            self.assertEqual((elsewhere / name).read_bytes(), b'{"display":"hi"}')
        self.assertFalse(self.history.exists())

    def test_restore_rejects_a_linked_paste_folder_before_restoring_lines(self) -> None:
        self.archive.mkdir()
        (self.archive / sw.ARCHIVE_HISTORY).write_bytes(self.entry)
        self.write("elsewhere/h.txt", "unrelated")
        (self.archive / sw.ARCHIVE_PASTE_CACHE).symlink_to(self.path("elsewhere"))
        with self.assertRaises(FinvaultError):
            vault.restore_history(self.cfg, self.deps)
        self.assertFalse(self.history.exists())
        self.assertFalse(self.paste.exists())

    def test_scratch_files_and_links_are_warned_about_and_never_counted_or_deleted(self) -> None:
        notes = Path(self.write("scratch/work-a-notes.txt", "notes"))
        target = Path(self.write("elsewhere/notes", "keep"))
        link = notes.with_name("work-a-link")
        link.symlink_to(target.parent)
        folder = notes.with_name("work-a-docs")
        folder.mkdir()
        warnings: list[str] = []
        deps = replace(self.deps, warn=warnings.append)
        dry = vault.sweep(self.cfg, deps, dry_run=True)
        self.assertEqual(dry.data["scratch_folders"], 1)
        self.assertEqual(len(warnings), 2)
        warnings.clear()
        out = vault.lock(self.cfg, deps)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any(str(notes) in w for w in warnings))
        self.assertTrue(any(str(link) in w for w in warnings))
        self.assertFalse(folder.exists())
        self.assertEqual(notes.read_text(), "notes")
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "keep")

    def test_symlinked_scratch_root_blocks_lock_before_deletion(self) -> None:
        target = self.write("elsewhere/work-a-docs/notes", "keep")
        os.symlink(self.path("elsewhere"), self.settings.scratch_root)
        problems = self.refused_lock()
        self.assertIn(self.settings.scratch_root, problems)
        self.assertIn("symlink", problems)
        self.assertEqual(Path(target).read_text(), "keep")

    def test_scratch_root_is_rechecked_at_deletion(self) -> None:
        target = self.write("elsewhere/work-a-docs/notes", "keep")
        folder = Path(self.settings.scratch_root, "work-a-docs")
        folder.mkdir(parents=True)
        roots = self.cfg.vault_paths()
        plan = sw.plan_sweep(self.settings, roots)
        folder.parent.rename(self.path("original"))
        folder.parent.symlink_to(self.path("elsewhere"))
        with self.assertRaises(FinvaultError):
            sw.apply_sweep(plan, self.settings, str(self.archive), self.docs, roots)
        self.assertEqual(Path(target).read_text(), "keep")

    def test_scratch_folder_replaced_by_a_file_is_never_unlinked(self) -> None:
        folder = Path(self.settings.scratch_root, "work-a-docs")
        folder.mkdir(parents=True)
        roots = self.cfg.vault_paths()
        plan = sw.plan_sweep(self.settings, roots)
        folder.rmdir()
        folder.write_text("keep")
        with self.assertRaises(FinvaultError):
            sw.apply_sweep(plan, self.settings, str(self.archive), self.docs, roots)
        self.assertEqual(folder.read_text(), "keep")

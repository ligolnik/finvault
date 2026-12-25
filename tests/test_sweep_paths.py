"""Sweep matches for different names of the same project."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from unittest import mock

from finvault import sweep as sw
from finvault import vault
from finvault.errors import FinvaultError
from tests.test_sweep import line
from tests.test_vault import VaultTestBase


class SweepPathTest(VaultTestBase):
    def test_case_variant_follows_the_volume_for_existing_and_missing_roots(self) -> None:
        cfg = self.vault_config()
        assert cfg.sweep is not None
        docs = cfg.folder("docs").path
        variant = self.path("work-a", "docs")
        insensitive = os.path.exists(variant) and os.path.samefile(variant, docs)
        entry = line(variant + "/gone", 1, pastes={"1": {"contentHash": "paste"}})
        other = line(variant + "-other", 2)
        self.write("claude/history.jsonl", entry + other)
        self.write("claude/paste-cache/paste.txt", "private")
        for existing in (True, False):
            if not existing:
                os.rename(docs, docs + ".saved")
            with self.subTest(existing=existing):
                plan = sw.plan_sweep(cfg.sweep, (docs,))
                self.assertEqual(plan.vaulted, [entry] if insensitive else [])
                self.assertEqual(plan.pastes, ["paste"] if insensitive else [])
                self.assertIn(other, plan.kept)

    def test_missing_names_use_the_case_rules_of_their_own_parent(self) -> None:
        cfg = self.vault_config()
        assert cfg.sweep is not None
        first, second = self.path("first"), self.path("second")
        os.mkdir(first)
        os.mkdir(second)
        roots = (os.path.join(first, "Docs"), os.path.join(second, "Docs"))
        keep = line(os.path.join(first, "docs"), 1)
        move = line(os.path.join(second, "docs"), 2)
        self.write("claude/history.jsonl", keep + move)

        def case_sensitive(folder: Path, _key: int) -> int:
            return int(folder != Path(second))

        with (
            mock.patch.dict(os.pathconf_names, PC_CASE_SENSITIVE=11),
            mock.patch.object(os, "pathconf", side_effect=case_sensitive),
        ):
            plan = sw.plan_sweep(cfg.sweep, roots)
        self.assertEqual(plan.kept, [keep])
        self.assertEqual(plan.vaulted, [move])

    def test_symlink_to_a_project_subfolder_sweeps_history_and_paste(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        docs = cfg.folder("docs").path
        alias = self.path("alias")
        os.symlink(os.path.join(docs, "sub"), alias)
        entry = line(alias + "/gone", 1, pastes={"1": {"contentHash": "paste"}})
        other = line(self.path("alias-other"), 2)
        history = self.write("claude/history.jsonl", entry + other)
        paste = self.write("claude/paste-cache/paste.txt", "private")
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertEqual(Path(history).read_bytes(), other)
        self.assertFalse(os.path.exists(paste))
        vault.unlock(cfg, deps)
        archive = Path(docs, ".finvault-sweep")
        self.assertEqual((archive / "history.jsonl").read_bytes(), entry)
        self.assertEqual((archive / "paste-cache" / "paste.txt").read_text(), "private")

    def test_unicode_variants_match_even_after_the_folder_is_removed(self) -> None:
        cfg = self.vault_config()
        assert cfg.sweep is not None
        root = self.path("caf\u00e9")
        variant = self.path("cafe\u0301")
        entry = line(variant + "/notes", 1)
        other = line(variant + "s", 2)
        self.write("claude/history.jsonl", entry + other)
        os.mkdir(root)
        for existing in (True, False):
            if not existing:
                os.rmdir(root)
            with self.subTest(existing=existing):
                plan = sw.plan_sweep(cfg.sweep, (root,))
                self.assertEqual(plan.vaulted, [entry])
                self.assertEqual(plan.kept, [other])

    def test_symlinked_claude_dir_finds_one_project_or_all_projects(self) -> None:
        cfg = self.vault_config()
        assert cfg.sweep is not None
        self.write("shared/projects/docs/session.jsonl", "{}\n")
        self.write("shared/projects/notes/other.jsonl", "{}\n")
        self.write("shared/file-history/session/x@v1", "private")
        self.write("shared/file-history/other/x@v1", "other")
        os.symlink(self.path("shared"), self.path("claude"))
        projects = self.path("shared", "projects")
        for root, expected in ((os.path.join(projects, "docs"), ["session"]), (projects, ["other", "session"])):
            with self.subTest(root=root):
                plan = sw.plan_sweep(cfg.sweep, (root,))
                self.assertEqual(plan.file_history, expected)
                self.assertEqual(plan.session_ids, set(expected))

    def test_lock_remembers_a_project_alias_that_disappears_during_close(self) -> None:
        cfg, platform, deps = self.setup_vault()
        alias = self.path("alias")
        os.symlink(cfg.folder("docs").path, alias)
        self.write("claude/history.jsonl", line(alias, 1))
        detach = platform.detach

        def write_during_close(device: str) -> None:
            if os.path.islink(alias):
                os.unlink(alias)
                self.write("claude/history.jsonl", line(alias, 2, pastes={"1": {"contentHash": "late"}}))
                self.write("claude/paste-cache/late.txt", "private")
            detach(device)

        with mock.patch.object(platform, "detach", side_effect=write_during_close):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["written_while_locking"], {"history_lines": 1, "paste_files": ["late"]})
        # Removing the paste doesn't resolve the history line whose alias vanished.
        os.unlink(self.path("claude/paste-cache/late.txt"))
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.exit_code, 1, retry.data)
        self.assertEqual(retry.data["traces_outside"], {"history_lines": 1})
        os.symlink(cfg.folder("docs").path, alias)
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(Path(cfg.state_dir, "pending-sweep.json").exists())

    def test_closed_retry_recognizes_a_damaged_line_with_a_vanished_alias(self) -> None:
        cfg, platform, deps = self.setup_vault()
        alias = self.path("alias")
        os.symlink(cfg.folder("docs").path, alias)
        self.write("claude/history.jsonl", line(alias, 1))
        detach = platform.detach

        def write_during_close(device: str) -> None:
            if os.path.islink(alias):
                os.unlink(alias)
                self.write("claude/history.jsonl", b'{"display":' + line(alias, 2, "private prompt"))
            detach(device)

        with mock.patch.object(platform, "detach", side_effect=write_during_close):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertIn("damaged line", str(out.data["written_while_locking"]))
        self.assertNotIn("private prompt", Path(cfg.state_dir, "pending-sweep.json").read_text())
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.exit_code, 1, retry.data)
        self.assertIn("damaged line", str(retry.data["traces_outside"]))

    def test_closed_vault_checks_an_alias_below_a_locked_mountpoint(self) -> None:
        cfg, _platform, deps = self.setup_vault()
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        alias = self.path("alias")
        os.symlink(os.path.join(cfg.folder("docs").path, "sub"), alias)
        self.write("claude/history.jsonl", line(alias, 1))
        out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data["traces_outside"], {"history_lines": 1})

    def test_after_close_uses_the_resolved_root_even_if_its_parent_symlink_vanishes(self) -> None:
        cfg, platform, deps = self.setup_vault()
        docs = cfg.folder("docs")
        alias = self.path("alias")
        os.symlink(os.path.dirname(docs.path), alias)
        cfg = replace(cfg, folders=(replace(docs, path=os.path.join(alias, "Docs")), cfg.folder("notes")))
        detach = platform.detach

        def write_during_close(device: str) -> None:
            detach(device)
            if os.path.islink(alias):
                os.unlink(alias)
                self.write("claude/history.jsonl", line(docs.path + "/sub", 1))

        with mock.patch.object(platform, "detach", side_effect=write_during_close):
            out = vault.lock(cfg, deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(out.data.get("written_while_locking"), {"history_lines": 1})
        retry = vault.lock(cfg, deps)
        self.assertEqual(retry.exit_code, 1)
        self.assertEqual(retry.data.get("traces_outside"), {"history_lines": 1})
        os.symlink(os.path.dirname(docs.path), alias)
        vault.unlock(cfg, deps)
        self.assertEqual(vault.lock(cfg, deps).exit_code, 0)
        self.assertFalse(Path(cfg.state_dir, "pending-sweep.json").exists())

    def test_after_close_recognizes_a_locked_claude_dir_through_its_symlink(self) -> None:
        cfg = self.vault_config()
        assert cfg.sweep is not None
        shared = self.path("shared")
        os.mkdir(shared)
        os.symlink(shared, self.path("claude"))
        os.chmod(shared, 0o000)
        try:
            self.assertEqual(sw.traces_left(cfg.sweep, (shared,), set(), set()), {})
        finally:
            os.chmod(shared, 0o700)

    def test_resolution_failure_preserves_the_only_copy_of_late_lines(self) -> None:
        cfg = self.vault_config()
        assert cfg.sweep is not None
        docs = cfg.folder("docs").path
        history = self.write("claude/history.jsonl", line(docs, 1))
        loop = self.path("loop")
        os.symlink(loop, loop)
        late = line(loop, 2)
        archive = os.path.join(docs, ".finvault-sweep")
        plan = sw.plan_sweep(cfg.sweep, (docs,))
        replace_file = os.replace

        def append_then_replace(src: str, dst: str) -> None:
            with open(history, "ab") as fh:
                fh.write(late)
            replace_file(src, dst)

        with mock.patch.object(os, "replace", side_effect=append_then_replace), self.assertRaises(FinvaultError) as ctx:
            sw.apply_sweep(plan, cfg.sweep, archive, docs, (docs,))
        self.assertTrue(ctx.exception.hint)
        self.assertEqual(Path(history).read_bytes(), late)

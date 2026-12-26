"""Claude Code stores, using only temporary folders and a fake process table."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO
from unittest import mock

from finvault import sweep as sw
from finvault import vault
from finvault.config import Folder
from finvault.errors import EXIT_BUSY, ConcurrentChangeError, FinvaultError
from finvault.jsonutil import as_dict
from finvault.platform import Process
from tests.test_sweep import line
from tests.test_vault import VaultTestBase


class SweepCoverageTest(VaultTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.cfg, self.platform, self.deps = self.setup_vault()
        assert self.cfg.sweep is not None
        self.settings = self.cfg.sweep
        self.warnings: list[str] = []
        self.deps = replace(self.deps, warn=self.warnings.append)
        self.docs = self.cfg.folder("docs").path
        self.encoded = re.sub("[^a-zA-Z0-9]", "-", self.docs)
        self.projects = Path(self.settings.projects_dir)
        self.cache = Path(self.tmp, "Library", "Caches", "claude-cli-nodejs")
        self.archive = Path(self.docs, self.settings.archive_subdir)
        self.scratch = Path(self.settings.scratch_root, "s")

    def transcript(self, project: str, sid: str, cwd: str, message: str = "") -> Path:
        path = self.projects / project / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"message": {"content": message}}) + "\n" + json.dumps({"cwd": cwd}) + "\n")
        return path

    def vault_project(self, project: str) -> None:
        folder = Folder("sessions", str(self.projects / project))
        self.cfg = replace(self.cfg, folders=(*self.cfg.folders, folder))
        vault.init(self.cfg, self.deps, folder.name)
        vault.migrate(self.cfg, self.deps, folder.name)

    def pending(self) -> dict[str, object]:
        pending = as_dict(vault.status(self.cfg, self.deps).data["sweep_pending"])
        assert pending is not None
        return pending

    def test_subfolder_and_worktree_sessions_are_swept_and_unvaulted_transcripts_reported(self) -> None:
        self.transcript(self.encoded, "main", self.docs)
        self.vault_project(self.encoded)
        self.write("claude/file-history/main/edit", "main")
        for sub, sid in (("sub-2025", "sub"), (".claude/worktrees/notes", "worktree")):
            name = self.encoded + "-" + re.sub("[^a-zA-Z0-9]", "-", sub)
            self.transcript(name, sid, f"{self.docs}/{sub}")
            self.write(f"claude/file-history/{sid}/edit", sid)
        self.write("claude/history.jsonl", line(self.docs + "/sub-2025", 1, sid="sub"))
        log = self.cache / (self.encoded + "-sub-2025") / "mcp-logs-server" / "log"
        log.parent.mkdir(parents=True)
        log.write_text("subfolder log")
        self.assertEqual(self.pending()["file_history_folders"], 3)
        warnings = vault.status(self.cfg, self.deps).data["warnings"]
        self.assertIn(
            f"{self.projects / (self.encoded + '-sub-2025')} holds sessions for {self.docs} "
            "but isn't in the vault; add it to the config, then init and migrate it",
            str(warnings),
        )
        out = vault.lock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 1)
        self.assertEqual(self.platform.mounts, {})
        self.assertEqual(len(self.warnings), 2)
        self.assertIn("worktrees-notes", str(out.data["traces_outside"]))
        self.assertNotIn("written_while_locking", out.data)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 1)
        vault.unlock(self.cfg, self.deps)
        self.assertFalse(log.exists())
        self.assertEqual(
            (self.archive / "session-data/mcp-logs" / log.relative_to(self.cache)).read_text(), "subfolder log"
        )
        for sid in ("main", "sub", "worktree"):
            self.assertEqual((self.archive / "file-history" / sid / "edit").read_text(), sid)

    def test_encoded_sibling_collision_uses_each_cwd_and_resolves_aliases(self) -> None:
        alias = self.path("alias")
        os.symlink(self.docs + "/sub", alias)
        self.transcript(self.encoded + "-sub", "inside", alias)
        self.transcript(self.encoded + "-sub", "outside", self.docs + "-sub")
        keep = Path(self.write("claude/file-history/outside/edit", "keep"))
        self.write("claude/file-history/inside/edit", "move")
        self.assertEqual(self.pending()["file_history_folders"], 1)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 1)
        self.assertEqual(keep.read_text(), "keep")
        self.assertFalse(Path(self.settings.file_history, "inside").exists())

    def test_sibling_project_and_its_logs_and_scratch_are_left_alone(self) -> None:
        scratch = self.write("scratch/s/120/notes", "notes")
        name = self.encoded + "-notes"
        self.transcript(name, "other", self.docs + "-notes", scratch)
        log = self.cache / name / "mcp-logs-server" / "log"
        log.parent.mkdir(parents=True)
        log.write_text("other")
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertEqual(self.warnings, [])
        self.assertEqual(log.read_text(), "other")
        self.assertTrue(Path(scratch).exists())

    def test_encoded_root_collision_leaves_the_other_projects_logs_and_scratch_alone(self) -> None:
        other = self.path("work_a", "Docs")
        self.assertEqual(re.sub("[^a-zA-Z0-9]", "-", other), self.encoded)
        self.transcript(self.encoded, "other", other)
        log = self.cache / self.encoded / "mcp-logs-server" / "log"
        log.parent.mkdir(parents=True)
        log.write_text("other")
        scratch = Path(self.write(f"scratch/{self.encoded}/notes", "keep"))
        plan = sw.plan_sweep(self.settings, self.cfg.vault_paths())
        self.assertEqual(plan.session_ids, set())
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertTrue(log.is_file())
        self.assertEqual(log.read_text(), "other")
        self.assertEqual(scratch.read_text(), "keep")
        self.assertEqual(plan.mcp_logs, [])
        self.assertEqual(plan.scratch, [])

    def test_mixed_project_logs_block_lock_before_any_moves(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.transcript(self.encoded, "other", self.path("work_a", "Docs"))
        self.vault_project(self.encoded)
        log = self.cache / self.encoded / "mcp-logs-server" / "log"
        log.parent.mkdir(parents=True)
        log.write_text("mixed")
        history = Path(self.write("claude/history.jsonl", line(self.docs, 1)))
        pending = self.pending()
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertEqual(pending["mcp_log_folders"], 0)
        self.assertIn(str(self.cache / self.encoded), str(pending["problems"]))
        self.assertIn(str(self.cache / self.encoded), str(caught.exception.details["problems"]))
        self.assertTrue(caught.exception.hint)
        self.assertTrue(self.platform.mounts)
        self.assertFalse(self.archive.exists())
        self.assertEqual(log.read_text(), "mixed")
        self.assertEqual(history.read_bytes(), line(self.docs, 1))

    def test_mixed_subfolder_blocks_log_moves_and_scratch_deletion(self) -> None:
        name = self.encoded + "-sub"
        self.transcript(name, "inside", self.docs + "/sub")
        self.transcript(name, "outside", self.docs + "-sub")
        logs = self.cache / name
        logs.mkdir(parents=True)
        scratch = Path(self.write(f"scratch/{name}/notes", "keep"))
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        problems = str(caught.exception.details["problems"])
        self.assertIn(str(logs), problems)
        self.assertIn(str(scratch.parent), problems)
        self.assertTrue(logs.exists())
        self.assertEqual(scratch.read_text(), "keep")

    def test_vaulting_all_projects_does_not_resolve_conflicting_cwds_in_one_transcript(self) -> None:
        transcript = self.transcript(self.encoded, "session", self.docs)
        with transcript.open("a") as writer:
            writer.write(json.dumps({"cwd": self.path("work_a", "Docs")}) + "\n")
        self.vault_project(".")
        logs = self.cache / self.encoded
        logs.mkdir(parents=True)
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertIn(str(logs), str(caught.exception.details["problems"]))
        self.assertTrue(logs.is_dir())

    def test_cache_without_transcript_evidence_blocks_lock(self) -> None:
        folders = [self.cache / self.encoded, self.cache / (self.encoded + "-sub")]
        for folder in folders:
            folder.mkdir(parents=True)
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        for folder in folders:
            self.assertIn(str(folder), str(caught.exception.details["problems"]))
            self.assertTrue(folder.is_dir())
        self.assertTrue(caught.exception.hint)
        self.assertEqual(self.pending()["mcp_log_folders"], 0)

    def test_configured_collision_uses_each_cwd_for_session_stores(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        scratch = Path(self.write("scratch/s/45/notes", "keep"))
        self.transcript(self.encoded, "outside", self.path("work_a", "Docs"), str(scratch))
        self.vault_project(self.encoded)
        outside = [scratch, *self.record(42, "outside")]
        inside = list(self.record(43, "inside"))
        for store in ("file-history", "session-env"):
            outside.append(Path(self.write(f"claude/{store}/outside/data", "keep")))
            inside.append(Path(self.write(f"claude/{store}/inside/data", "move")))
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        for path in outside:
            self.assertTrue(path.is_file(), path)
        for path in inside:
            self.assertFalse(path.exists(), path)

    def test_confirmed_project_scratch_still_requires_a_matching_glob(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        scratch = Path(self.write(f"scratch/{self.encoded}/notes", "delete"))
        no_globs = replace(self.settings, scratch_globs=())
        self.assertEqual(sw.plan_sweep(no_globs, self.cfg.vault_paths()).scratch, [])
        self.assertEqual(self.pending()["scratch_folders"], 1)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(scratch.exists())

    def test_unreadable_candidate_blocks_lock_before_changes(self) -> None:
        transcript = self.transcript(self.encoded + "-sub", "inside", self.docs + "/sub")
        transcript.chmod(0)
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertIn(str(transcript), str(caught.exception.details))
        self.assertTrue(caught.exception.hint)
        self.assertEqual(len(self.platform.mounts), 2)

    def test_numbered_scratch_is_counted_once_and_only_exact_references_are_deleted(self) -> None:
        target = self.write("scratch/s/00123/scratchpad/notes", "delete")
        other = self.write("scratch/s/123/scratchpad/other", "keep")
        unknown = self.write("scratch/s/99/scratchpad/notes", "keep")
        self.transcript(
            self.encoded,
            "inside",
            self.docs,
            f"read\n{target} and\n{target} /elsewhere{other} {unknown.replace('/99/', '/99a/')}",
        )
        self.vault_project(self.encoded)
        self.assertEqual(self.pending()["scratch_folders"], 1)
        self.assertEqual(vault.sweep(self.cfg, self.deps, dry_run=True).data["scratch_folders"], 1)
        self.assertTrue(Path(target).exists())
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse((self.scratch / "00123").exists())
        self.assertTrue(Path(other).exists())
        self.assertTrue(Path(unknown).exists())

    def test_numbered_scratch_links_and_files_are_never_deleted(self) -> None:
        target = Path(self.write("elsewhere/notes", "keep"))
        regular = Path(self.write("scratch/s/2", "keep"))
        link = self.scratch / "1"
        link.symlink_to(target.parent)
        self.transcript(self.encoded, "inside", self.docs, f"{link}/notes {regular}/notes")
        self.vault_project(self.encoded)
        self.assertEqual(self.pending()["scratch_folders"], 0)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertEqual(len(self.warnings), 2)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "keep")
        self.assertEqual(regular.read_text(), "keep")

    def test_scratch_session_parent_cannot_be_a_link_even_after_the_plan_is_made(self) -> None:
        target = Path(self.write("elsewhere/123/notes", "keep"))
        source = self.write("scratch/s/123/notes", "delete")
        self.transcript(self.encoded, "inside", self.docs, source)
        self.vault_project(self.encoded)
        roots = self.cfg.vault_paths()
        plan = sw.plan_sweep(self.settings, roots)
        self.scratch.rename(self.path("original"))
        self.scratch.symlink_to(target.parent.parent)
        with self.assertRaises(FinvaultError):
            sw.apply_sweep(plan, self.settings, str(self.archive), self.docs, roots)
        with self.assertRaises(FinvaultError):
            vault.lock(self.cfg, self.deps)
        self.assertEqual(target.read_text(), "keep")

    def record(self, pid: int, sid: str) -> tuple[Path, Path]:
        record = json.dumps({"pid": pid, "sessionId": sid, "name": "private title"})
        return (
            Path(self.write(f"claude/sessions/{pid}.json", record)),
            Path(self.write(f"claude/sessions/{pid}.a1B2.key", "key")),
        )

    def test_preserves_links_across_owned_stores_and_moves_keys_before_records(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        record, key = self.record(42, "inside")
        backup = Path(self.settings.file_history, "inside/edit")
        env = Path(self.settings.session_env, "inside/vars")
        log = self.cache / self.encoded / "mcp-logs-server/log"
        for path in (backup, env, log):
            path.parent.mkdir(parents=True)
            os.link(key, path)
        os.link(record, env.parent / "record")
        self.assertEqual(self.pending()["problems"], [])
        rename = os.rename

        def check_order(src: str, dst: str) -> None:
            if src == str(record):
                self.assertFalse(key.exists())
                self.assertTrue((self.archive / "session-data/sessions" / key.name).exists())
            rename(src, dst)

        with mock.patch.object(sw.os, "rename", side_effect=check_order):
            out = vault.sweep(self.cfg, self.deps, dry_run=False)
        for field in ("file_history_folders", "mcp_log_folders", "session_env_folders", "session_records"):
            self.assertEqual(out.data[field], 1)
        self.assertFalse(any(p.exists() for p in (backup, env, log, key, record)))
        data = self.archive / "session-data"
        saved = data / "sessions" / key.name
        self.assertEqual(saved.read_text(), "key")
        self.assertEqual(saved.stat().st_nlink, 4)
        self.assertTrue(saved.samefile(self.archive / "file-history/inside/edit"))
        self.assertTrue(saved.samefile(data / "session-env/inside/vars"))
        self.assertTrue(saved.samefile(data / "mcp-logs" / log.relative_to(self.cache)))
        self.assertTrue((data / "sessions" / record.name).samefile(data / "session-env/inside/record"))

    def test_live_or_other_project_links_cannot_authorize_a_move(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.transcript(self.encoded, "other", self.path("work_a", "Docs"))
        self.vault_project(self.encoded)
        record, key = self.record(42, "inside")
        env = Path(self.settings.session_env, "inside/vars")
        env.parent.mkdir(parents=True)
        os.link(key, env)
        self.platform.parents[42] = 1
        with self.assertRaises(FinvaultError):
            vault.lock(self.cfg, self.deps)
        self.assertTrue(key.samefile(env))
        self.platform.parents.clear()
        outside = Path(self.settings.file_history, "other/edit")
        outside.parent.mkdir(parents=True)
        os.link(key, outside)
        self.assertIn("only 2 in the sweep", str(self.pending()["problems"]))
        with self.assertRaises(FinvaultError):
            vault.lock(self.cfg, self.deps)
        self.assertTrue(record.exists())
        self.assertTrue(key.samefile(outside))
        self.assertTrue(key.samefile(env))
        self.assertFalse(self.archive.exists())

    def test_linked_key_rechecks_pid_before_claiming_any_name(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        record, key = self.record(42, "inside")
        backup = Path(self.settings.file_history, "inside/edit")
        backup.parent.mkdir(parents=True)
        os.link(key, backup)
        roots = self.cfg.vault_paths()
        plan = sw.plan_sweep(self.settings, roots, process_table=self.platform.process_parents)
        self.assertTrue(plan.is_complete(), plan.problems)
        self.platform.parents[42] = 1
        with self.assertRaises(ConcurrentChangeError):
            sw.apply_sweep(plan, self.settings, str(self.archive), self.docs, roots)
        self.assertTrue(record.is_file())
        self.assertTrue(key.samefile(backup))

    def test_circular_record_links_cannot_move_keys_before_their_records(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        first, first_key = self.record(42, "inside")
        second, second_key = self.record(43, "inside")
        first_key.unlink()
        second_key.unlink()
        os.link(first, second_key)
        os.link(second, first_key)
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertIn("Replace those links with copies", str(caught.exception.details["problems"]))
        self.assertTrue(first.samefile(second_key))
        self.assertTrue(second.samefile(first_key))
        self.assertFalse(self.archive.exists())

    def test_numbered_scratch_link_is_not_an_archived_name(self) -> None:
        scratch = Path(self.write("scratch/s/123/scratchpad/notes", "keep"))
        self.transcript(self.encoded, "inside", self.docs, str(scratch))
        self.vault_project(self.encoded)
        env = Path(self.settings.session_env, "inside/vars")
        env.parent.mkdir(parents=True)
        os.link(scratch, env)
        self.assertEqual(self.pending()["scratch_folders"], 1)
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertIn("only 1 in the sweep", str(caught.exception.details["problems"]))
        self.assertTrue(scratch.samefile(env))
        self.assertFalse(self.archive.exists())

    def test_archives_only_vault_logs_environments_and_stale_session_records(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        log = self.cache / self.encoded / "mcp-logs-server" / "log"
        log.parent.mkdir(parents=True)
        log.write_text("log")
        env = Path(self.write("claude/session-env/inside/vars", "environment"))
        other = Path(self.write("claude/session-env/other/vars", "keep"))
        stale, key = self.record(42, "inside")
        live, live_key = self.record(43, "inside")
        other_record, other_key = self.record(420, "other")
        odd_key = Path(self.write("claude/sessions/42.notes.key", "keep"))
        self.platform.parents[43] = 1
        pending = self.pending()
        self.assertEqual(pending.get("mcp_log_folders"), 1)
        self.assertEqual(pending.get("session_env_folders"), 1)
        self.assertEqual(pending.get("session_records"), 1)
        self.assertIn("43", str(vault.status(self.cfg, self.deps).data["warnings"]))
        out = vault.lock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 0)
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("43", self.warnings[0])
        self.assertNotIn("private title", str(self.warnings))
        for source in (log, env, stale, key):
            self.assertFalse(source.exists())
        for source in (other, live, live_key, other_record, other_key, odd_key):
            self.assertTrue(source.exists())
        vault.unlock(self.cfg, self.deps)
        archive = self.archive / "session-data"
        self.assertEqual((archive / "mcp-logs" / self.encoded / "mcp-logs-server/log").read_text(), "log")
        self.assertEqual((archive / "session-env/inside/vars").read_text(), "environment")
        self.assertIn("private title", (archive / "sessions/42.json").read_text())
        self.assertEqual((archive / "sessions/42.a1B2.key").read_text(), "key")

    def test_subfolder_cache_with_custom_root_and_empty_environment_are_archived(self) -> None:
        name = self.encoded + "-sub"
        self.transcript(name, "inside", self.docs + "/sub")
        self.vault_project(name)
        self.cfg = replace(self.cfg, sweep=replace(self.settings, caches_dir=self.path("cache")))
        log = Path(self.write(f"cache/{name}/mcp-logs-server/log", "log"))
        Path(self.tmp, "claude/session-env/inside").mkdir(parents=True)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(log.exists())
        vault.unlock(self.cfg, self.deps)
        self.assertTrue((self.archive / "session-data/session-env/inside").is_dir())
        self.assertEqual((self.archive / "session-data/mcp-logs" / name / "mcp-logs-server/log").read_text(), "log")

    def test_symlinks_in_session_stores_block_moves_without_following_them(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        target = Path(self.write("elsewhere/notes", "keep"))
        record, key = self.record(42, "inside")
        key.unlink()
        key.symlink_to(target)
        env = Path(self.tmp, "claude/session-env/inside")
        env.parent.mkdir()
        env.symlink_to(target.parent)
        log = self.cache / self.encoded / "mcp-logs-server"
        log.parent.mkdir(parents=True)
        log.symlink_to(target.parent)
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        for path in (key, log, env):
            self.assertIn(str(path), str(caught.exception.details["problems"]))
            self.assertTrue(path.is_symlink())
        self.assertTrue(record.exists())
        self.assertEqual(target.read_text(), "keep")
        self.assertFalse(self.archive.exists())

    def test_pid_reused_between_plan_and_move_leaves_record_and_key_together(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        record, key = self.record(42, "inside")
        with mock.patch.object(self.platform, "process_parents", side_effect=[{}, {42: 1}, {42: 1}, {42: 1}]):
            out = vault.lock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 0)
        self.assertIn("pid 42 is running", str(self.warnings))
        self.assertTrue(record.exists())
        self.assertTrue(key.exists())

    def test_session_stores_and_numbered_scratch_written_during_close_are_reported(self) -> None:
        self.transcript(self.encoded, "inside", self.docs, f"{self.scratch}/123/scratchpad")
        self.vault_project(self.encoded)
        detach = self.platform.detach

        def write_then_detach(device: str) -> None:
            self.write("scratch/s/123/scratchpad/notes", "late")
            self.write("claude/session-env/inside/vars", "late")
            self.record(42, "inside")
            self.record(43, "inside")
            self.platform.parents[43] = 1
            (self.cache / self.encoded / "mcp-logs-server").mkdir(parents=True, exist_ok=True)
            detach(device)

        with mock.patch.object(self.platform, "detach", side_effect=write_then_detach):
            out = vault.lock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 1)
        late = as_dict(out.data["written_while_locking"])
        assert late is not None
        self.assertEqual(late["scratch_folders"], [str(self.scratch / "123")])
        self.assertEqual(late["session_env_folders"], ["inside"])
        self.assertEqual(late["session_records"], ["42.json", "43.json"])
        self.assertEqual(late["mcp_log_folders"], [self.encoded])
        state = Path(self.cfg.state_dir, "pending-sweep.json")
        self.assertNotIn("private title", state.read_text())
        self.assertEqual(json.loads(state.read_text()), {"schema_version": 1, **late})
        retry = vault.lock(self.cfg, self.deps)
        self.assertEqual(retry.exit_code, 1)
        self.assertEqual(retry.data["traces_outside"], late)
        self.platform.parents.clear()
        vault.unlock(self.cfg, self.deps)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(state.exists())

    def test_interrupt_after_project_detach_keeps_pending_stores_and_sealed_mountpoints(self) -> None:
        self.transcript(self.encoded, "inside", self.docs, f"{self.scratch}/123/scratchpad")
        self.vault_project(self.encoded)
        detach = self.platform.detach

        def interrupt_last(device: str) -> None:
            detach(device)
            if not self.platform.mounts:
                self.write("scratch/s/123/scratchpad/notes", "late")
                self.write("claude/session-env/inside/vars", "late")
                self.record(42, "inside")
                (self.cache / self.encoded / "mcp-logs-server").mkdir(parents=True)
                raise KeyboardInterrupt

        with mock.patch.object(self.platform, "detach", side_effect=interrupt_last):
            out = vault.lock(self.cfg, self.deps)
        self.assertEqual(out.exit_code, 130)
        self.assertEqual(out.data["still_open"], [])
        self.assertEqual(out.data["closed"], ["docs", "notes", "sessions"])
        self.assertTrue(all(os.stat(f.path).st_mode & 0o777 == 0 for f in self.cfg.folders))
        late = {
            "scratch_folders": [str(self.scratch / "123")],
            "session_env_folders": ["inside"],
            "session_records": ["42.json"],
            "mcp_log_folders": [self.encoded],
        }
        self.assertEqual(out.data["written_while_locking"], late)
        state = Path(self.cfg.state_dir, "pending-sweep.json")
        pending = {**late, "unverified": [self.docs]}
        self.assertEqual(json.loads(state.read_text()), {"schema_version": 1, **pending})
        self.assertEqual(vault.lock(self.cfg, self.deps).data["traces_outside"], pending)
        vault.unlock(self.cfg, self.deps)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(state.exists())
        self.assertEqual(self.pending()["problems"], [])

    def test_refresh_before_project_detach_finds_scratch_and_session_stores(self) -> None:
        (self.projects / self.encoded).mkdir(parents=True)
        self.vault_project(self.encoded)
        scratch = self.write("scratch/s/123/notes", "notes")
        self.write("claude/session-env/late/vars", "env")
        self.record(42, "late")
        detach = self.platform.detach
        docs_device = self.platform.devices[self.cfg.image_path(self.cfg.folder("docs"))]

        def start_session(device: str) -> None:
            if device == docs_device:
                self.transcript(self.encoded, "late", self.docs, scratch)
                (self.cache / self.encoded / "mcp-logs-server").mkdir(parents=True)
            detach(device)

        with mock.patch.object(self.platform, "detach", side_effect=start_session):
            result = vault.lock(self.cfg, self.deps)
        expected = {
            "scratch_folders": [str(self.scratch / "123")],
            "session_env_folders": ["late"],
            "session_records": ["42.json"],
            "mcp_log_folders": [self.encoded],
        }
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.data["written_while_locking"], expected)
        self.assertEqual(vault.lock(self.cfg, self.deps).data["traces_outside"], expected)
        vault.unlock(self.cfg, self.deps)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(Path(scratch).exists())

    def test_new_session_stores_inside_final_detach_need_verification(self) -> None:
        self.transcript(self.encoded, "old", self.docs)
        self.vault_project(self.encoded)
        self.record(44, "existing")
        self.write("claude/session-env/existing/vars", "existing")
        detach = self.platform.detach
        session_device = self.platform.devices[self.cfg.image_path(self.cfg.folder("sessions"))]

        def start_session(device: str) -> None:
            if device == session_device:
                self.transcript(self.encoded, "late", self.docs)
                self.transcript("elsewhere", "other", self.path("elsewhere"))
                for pid, sid in ((41, "late"), (42, "unknown"), (43, "other")):
                    self.record(pid, sid)
                    self.write(f"claude/session-env/{sid}/vars", "env")
            detach(device)

        with mock.patch.object(self.platform, "detach", side_effect=start_session):
            result = vault.lock(self.cfg, self.deps)
        expected = {"session_env_folders": ["late", "unknown"], "session_records": ["41.json", "42.json"]}
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.data["written_while_locking"], expected)
        self.assertEqual(vault.lock(self.cfg, self.deps).data["traces_outside"], expected)
        vault.unlock(self.cfg, self.deps)
        self.transcript("elsewhere", "unknown", self.path("elsewhere"))
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse(Path(self.settings.sessions_dir, "41.json").exists())
        self.assertFalse(Path(self.settings.session_env, "late").exists())
        for pid, sid in ((42, "unknown"), (43, "other"), (44, "existing")):
            self.assertTrue(Path(self.settings.sessions_dir, f"{pid}.json").is_file())
            self.assertTrue(Path(self.settings.session_env, sid, "vars").is_file())

    def test_unreadable_session_store_needs_unlocked_verification(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        root = Path(self.settings.session_env)
        detach = self.platform.detach

        def hide_environment(device: str) -> None:
            if not root.exists():
                self.write("claude/session-env/inside/vars", "env")
                root.chmod(0)
            detach(device)

        try:
            with mock.patch.object(self.platform, "detach", side_effect=hide_environment):
                result = vault.lock(self.cfg, self.deps)
            self.assertEqual(result.exit_code, 1)
            self.assertIn(str(root), str(result.data["written_while_locking"]))
        finally:
            root.chmod(0o700)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 1)
        vault.unlock(self.cfg, self.deps)
        self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 0)
        self.assertFalse((root / "inside").exists())

    def test_pending_cache_name_cannot_authorize_a_move_after_a_collision(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        logs = self.cache / self.encoded
        detach = self.platform.detach

        def write_logs(device: str) -> None:
            logs.mkdir(parents=True, exist_ok=True)
            detach(device)

        with mock.patch.object(self.platform, "detach", side_effect=write_logs):
            self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 1)
        vault.unlock(self.cfg, self.deps)
        self.transcript(self.encoded, "outside", self.path("work_a", "Docs"))
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        self.assertIn(str(logs), str(caught.exception.details["problems"]))
        self.assertTrue(logs.is_dir())
        self.assertTrue(Path(self.cfg.state_dir, "pending-sweep.json").is_file())

    def test_closed_retry_remembers_an_unvaulted_transcript_alias_lost_during_detach(self) -> None:
        alias = Path(self.tmp, "alias")
        alias.symlink_to(Path(self.docs, "sub"))
        self.transcript(self.encoded + "-sub", "inside", str(alias), "private prompt")
        detach = self.platform.detach

        def remove_alias(device: str) -> None:
            alias.unlink(missing_ok=True)
            detach(device)

        with mock.patch.object(self.platform, "detach", side_effect=remove_alias):
            self.assertEqual(vault.lock(self.cfg, self.deps).exit_code, 1)
        retry = vault.lock(self.cfg, self.deps)
        self.assertEqual(retry.exit_code, 1)
        self.assertIn(self.encoded + "-sub", str(retry.data["traces_outside"]))
        state = Path(self.cfg.state_dir, "pending-sweep.json")
        self.assertNotIn("private prompt", state.read_text())

    def test_open_session_sources_refuse_before_history_moves(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        history = Path(self.write("claude/history.jsonl", line(self.docs, 1)))
        record, key = self.record(42, "inside")
        env = Path(self.write("claude/session-env/inside/vars", "env"))
        logs = self.cache / self.encoded
        logs.mkdir(parents=True)
        (logs / "log").write_text("log")
        for path in (logs, env.parent, record, key):
            with self.subTest(source=path.name):
                self.platform.busy = {str(path): [Process(999, "editor", [str(path)])]}
                with self.assertRaises(FinvaultError) as caught:
                    vault.lock(self.cfg, self.deps)
                self.assertEqual(caught.exception.exit_code, EXIT_BUSY)
                self.assertEqual(history.read_bytes(), line(self.docs, 1))
                self.assertTrue(path.exists())
                self.assertFalse(self.archive.exists())

    def test_recovery_files_in_session_stores_block_sweeping(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        leftovers = [
            Path(self.tmp, "claude/sessions/.finvault-move-a.42.json.recover"),
            Path(self.tmp, "claude/session-env/inside/.finvault-move-b.vars.recover"),
            self.cache / self.encoded / "mcp-logs-server/.finvault-move-c.log.recover",
        ]
        for path in leftovers:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("pending recovery")
        with self.assertRaises(FinvaultError) as caught:
            vault.lock(self.cfg, self.deps)
        for path in leftovers:
            self.assertIn(str(path), str(caught.exception.details["problems"]))
            self.assertEqual(path.read_text(), "pending recovery")
        self.assertTrue(self.platform.mounts)

    def test_session_retry_totals_include_only_completed_moves(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        (self.cache / self.encoded).mkdir(parents=True)
        self.write("claude/session-env/inside/vars", "env")
        record, key = self.record(42, "inside")
        real_copy = sw.shutil.copyfileobj

        def change_once(src: BinaryIO, dst: BinaryIO, length: int = 0) -> None:
            real_copy(src, dst, length)
            if os.path.samestat(os.fstat(src.fileno()), record.stat()) and "updated" not in record.read_text():
                record.write_text(json.dumps({"pid": 42, "sessionId": "inside", "name": "updated"}))

        with mock.patch.object(sw.shutil, "copyfileobj", side_effect=change_once):
            result = vault.sweep(self.cfg, self.deps, dry_run=False)
        self.assertEqual(result.data.get("mcp_log_folders"), 1)
        self.assertEqual(result.data.get("session_env_folders"), 1)
        self.assertEqual(result.data.get("session_records"), 1)
        self.assertFalse(key.exists())
        archived = self.archive / "session-data/sessions"
        self.assertEqual(sorted(p.name for p in archived.iterdir()), [key.name, record.name])
        self.assertIn("updated", (archived / record.name).read_text())

    def test_partial_session_move_reports_key_without_counting_it_as_a_backup(self) -> None:
        self.transcript(self.encoded, "inside", self.docs)
        self.vault_project(self.encoded)
        record, key = self.record(42, "inside")
        real_copy = sw.shutil.copyfileobj

        def change_record(src: BinaryIO, dst: BinaryIO, length: int = 0) -> None:
            real_copy(src, dst, length)
            if os.path.samestat(os.fstat(src.fileno()), record.stat()):
                with record.open("a") as writer:
                    writer.write(" ")

        with (
            mock.patch.object(sw.shutil, "copyfileobj", side_effect=change_record),
            self.assertRaises(ConcurrentChangeError) as caught,
        ):
            vault.sweep(self.cfg, self.deps, dry_run=False)
        partial = as_dict(caught.exception.details["sweep"])
        assert partial is not None
        self.assertEqual(partial["session_data_files"], 1)
        self.assertNotIn("file_history_files", partial)
        self.assertEqual(partial["session_records"], 0)
        self.assertTrue(record.exists())
        self.assertFalse(key.exists())
        self.assertEqual((self.archive / "session-data/sessions" / key.name).read_text(), "key")

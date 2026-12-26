"""Plain-text output, built from fixed payloads shaped like each command's JSON."""

from __future__ import annotations

import errno
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from finvault import cli, render

HOME = "/Users/example"


def text(payload: dict[str, object]) -> str:
    return render.render(payload, HOME)


class RenderTest(unittest.TestCase):
    def test_session_stores_are_counted_and_late_writes_named(self) -> None:
        counts = {"mcp_log_folders": 1, "session_env_folders": 2, "session_records": 3}
        expected = "1 MCP log folder, 2 session-env folders, 3 session records"
        status = text({"command": "status", "sweep_pending": counts})
        self.assertIn("Waiting to be swept: " + expected, status)
        traces = {"mcp_log_folders": ["-docs"], "session_env_folders": ["notes"], "session_records": ["42.json"]}
        lock = text({"command": "lock", "sweep": counts, "written_while_locking": traces})
        self.assertIn("Swept into the vault: " + expected, lock)
        self.assertIn("MCP log folders: -docs", lock)
        self.assertIn("session-env folders: notes", lock)
        self.assertIn("session records: 42.json", lock)

    def test_session_files_in_a_partial_sweep_are_separate_from_backups(self) -> None:
        payload: dict[str, object] = {
            "ok": False,
            "command": "sweep",
            "error": "changed",
            "sweep": {"file_history_files": 1, "session_data_files": 2},
        }
        self.assertIn("Swept before stopping: 1 backup file, 2 session data files", text(payload))

    def test_resize_shows_both_caps(self) -> None:
        out = text({"command": "resize", "name": "docs", "old_size_mb": 1024, "new_size_mb": 51200})
        self.assertEqual(out, "Resized the image for docs from 1024 MB to 51200 MB\n")

    def test_interrupted_lock_names_closed_and_open_images(self) -> None:
        out = text({"ok": False, "command": "lock", "interrupted": True, "closed": ["docs"], "still_open": ["notes"]})
        self.assertEqual(out, "interrupted: closed docs; still open: notes. Run finvault lock again to finish\n")

    def test_status_names_the_next_step_for_plain_files_with_an_image(self) -> None:
        folder = {
            "name": "docs",
            "path": f"{HOME}/Docs",
            "image": True,
            "migrated": False,
            "next": "finvault migrate docs",
        }
        out = text({"command": "status", "folders": [folder]})
        self.assertIn("not migrated (image exists, files still plain)", out)
        self.assertIn("finvault migrate docs", out)
        self.assertNotIn("locked", out)

    def test_status_shows_each_folder_terminals_holders_and_pending_sweep(self) -> None:
        out = text(
            {
                "ok": True,
                "command": "status",
                "folders": [
                    {
                        "name": "docs",
                        "path": f"{HOME}/Docs",
                        "image": True,
                        "unlocked": True,
                        "busy_processes": 2,
                        "mountpoint_mode": "0o700",
                        "plain_copy": True,
                    },
                    {
                        "name": "notes",
                        "path": f"{HOME}/Notes",
                        "image": True,
                        "unlocked": False,
                        "mountpoint_mode": "0o0",
                        "plain_copy": False,
                    },
                    {
                        "name": "new",
                        "path": "/elsewhere/New",
                        "image": False,
                        "unlocked": False,
                        "mountpoint_mode": "0o755",
                        "plain_copy": False,
                    },
                ],
                "terminals": [
                    {"address": "t9", "where": "Work / 1", "busy_pids": [41, 42], "self": False},
                    {"address": "t1", "where": "", "busy_pids": [7], "self": True},
                ],
                "history_holders": [{"pid": 4242, "command": "claude", "files": []}],
                "sweep_pending": {
                    "history_lines": 2,
                    "paste_files": 1,
                    "file_history_folders": 0,
                    "scratch_folders": 0,
                    "unreadable_project_folders": 0,
                    "problems": ["can't read /x"],
                },
                "warnings": ["something to look at"],
            }
        )
        self.assertEqual(
            out.splitlines(),
            [
                "Vault: 3 folders",
                "  docs   UNLOCKED, 2 processes busy  ~/Docs",
                "         plain copy still at ~/Docs.plain",
                "  notes  locked (mode 000)  ~/Notes",
                "  new    no image yet (run finvault init)  /elsewhere/New",
                "Terminals working in the vault:",
                "  t9 (Work / 1), busy pids 41, 42",
                "  t1, busy pids 7  <- this terminal; lock --force never ends it",
                "Holding the shared history open (a sweep would refuse):",
                "  pid 4242 claude",
                "Waiting to be swept: 2 history lines, 1 paste file",
                "The sweep can't check everything it must move:",
                "  - can't read /x",
                "Warning: something to look at",
            ],
        )

    def test_status_with_nothing_pending_and_no_sweep_section(self) -> None:
        base: dict[str, object] = {
            "ok": True,
            "command": "status",
            "folders": [],
            "terminals": None,
            "history_holders": None,
            "warnings": [],
        }
        self.assertEqual(text({**base, "sweep_pending": None}), "Vault: 0 folders\n")
        empty: dict[str, object] = {"history_lines": 0, "paste_files": 0, "problems": []}
        self.assertIn("Sweep: nothing waiting", text({**base, "sweep_pending": empty}))
        self.assertIn("Sweep: history changed", text({**base, "sweep_pending": {"error": "history changed"}}))

    def test_lock_reports_what_closed_what_moved_and_what_needs_another_lock(self) -> None:
        out = text(
            {
                "ok": False,
                "command": "lock",
                "locked": ["docs"],
                "mode_000": ["docs"],
                "failed": [{"name": "notes", "reason": "Resource busy"}],
                "sweep": {"history_lines": 3, "paste_files": 0, "file_history_folders": 1, "scratch_folders": 0},
                "killed": ["t9"],
                "terminals": [],
                "written_while_locking": {"history_lines": 1},
                "not_mode_000": ["notes"],
            }
        )
        self.assertEqual(
            out.splitlines(),
            [
                "Locked: docs",
                "Swept into the vault: 3 history lines, 1 file-history folder",
                "Ended terminals: t9",
                "Could not close:",
                "  notes: Resource busy",
                "Written while locking, still outside the vault (unlock and lock again):",
                "  history lines: 1",
                "Still attached or not set to mode 000: notes (run finvault lock again)",
            ],
        )

    def test_lock_on_a_closed_vault_lists_traces_outside_by_name(self) -> None:
        out = text(
            {
                "ok": False,
                "command": "lock",
                "locked": [],
                "already_locked": ["docs"],
                "sweep": None,
                "traces_outside": {"history_lines": 2, "paste_files": ["abc"], "leftover_temps": [f"{HOME}/.t.tmp"]},
                "not_mode_000": ["notes"],
            }
        )
        self.assertEqual(
            out.splitlines(),
            [
                "Already locked: docs",
                "Vault traces outside the vault:",
                "  history lines: 2",
                "  leftover temp files: ~/.t.tmp",
                "  paste files: abc",
                "Still attached or not set to mode 000: notes (run finvault lock again)",
            ],
        )

    def test_lock_lists_damaged_history_problems_after_close(self) -> None:
        issue = "history.jsonl has a damaged line that mentions the vault (line 3). Repair that line, then lock again"
        for field in ("written_while_locking", "traces_outside"):
            out = text({"ok": False, "command": "lock", field: {"problems": [issue]}})
            self.assertIn(f"  - {issue}", out.splitlines())

    def test_lock_distinguishes_incomplete_verification_from_known_traces(self) -> None:
        out = text({"command": "lock", "ok": False, "traces_outside": {"unverified": [f"{HOME}/Docs"]}})
        self.assertEqual(out.splitlines(), ["Sweep verification incomplete:", "  needs an unlocked sweep: ~/Docs"])

    def test_lock_explains_files_outside_the_image(self) -> None:
        out = text({"command": "lock", "files_outside": {f"{HOME}/Docs": 2}, "not_mode_000": ["docs"]})
        self.assertIn("Still attached or not set to mode 000: docs (check finvault status and the folder paths)", out)
        self.assertIn("2 files outside the vault at ~/Docs", out)
        self.assertIn("Move these files aside, unlock, then move them into the folder", out)
        self.assertNotIn("run finvault lock again", out)

    def test_lock_keeps_recovery_steps_with_their_own_folder(self) -> None:
        step = "run finvault migrate docs, then finvault lock"
        out = text(
            {
                "command": "lock",
                "failed": [{"name": "notes", "reason": "image is still open. Run finvault lock again"}],
                "not_in_vault": [{"name": "docs", "path": f"{HOME}/Docs", "next": step}],
                "files_outside": {f"{HOME}/Docs": 1},
                "not_mode_000": ["docs", "notes"],
            }
        )
        self.assertIn("notes: image is still open", out)
        self.assertIn("Still attached or not set to mode 000: docs, notes", out)
        self.assertIn("1 file outside the vault at ~/Docs", out)
        self.assertIn(step, out)
        self.assertNotIn("Move these files aside", out)

    def test_lock_when_already_locked(self) -> None:
        out = text({"ok": True, "command": "lock", "locked": [], "already_locked": ["docs"], "sweep": None})
        self.assertEqual(out, "Already locked: docs\n")

    def test_lock_leads_with_images_still_open_when_busy(self) -> None:
        failed = [{"name": name, "reason": "Resource busy", "busy": True} for name in ("docs", "notes")]
        out = text({"command": "lock", "ok": False, "locked": [], "failed": failed})
        self.assertEqual(
            out.splitlines()[0], "Still open (busy): docs, notes. Wait a minute, then run finvault lock again."
        )
        self.assertNotIn("Nothing to lock", out)
        other = text({"command": "lock", "failed": [{"name": "notes", "reason": "try again"}]})
        self.assertTrue(other.startswith("Could not close:"))

    def test_lock_names_unprotected_sources_and_temporary_entries(self) -> None:
        step = "run finvault init docs and finvault migrate docs, then finvault lock"
        out = text(
            {
                "command": "lock",
                "ok": False,
                "not_in_vault": [{"name": "docs", "path": f"{HOME}/Docs", "next": step}],
                "mnt_leftovers": [f"{HOME}/state/mnt/notes-copy"],
                "traces_outside": {"unverified": [f"{HOME}/Docs"]},
            }
        )
        self.assertIn(f"Not in the vault: docs (~/Docs) — {step}", out)
        self.assertIn("~/state/mnt/notes-copy", out)
        self.assertIn("move", out)
        self.assertIn("needs an unlocked sweep: ~/Docs", out)
        self.assertNotIn("Nothing to lock", out)

    def test_unlock_init_migrate_archive(self) -> None:
        self.assertEqual(
            text(
                {
                    "ok": False,
                    "command": "unlock",
                    "unlocked": ["docs"],
                    "already_unlocked": [],
                    "skipped": [{"name": "new", "reason": "no image yet"}],
                    "failed": [],
                }
            ).splitlines(),
            ["Unlocked: docs", "Skipped:", "  new: no image yet"],
        )
        self.assertEqual(
            text(
                {
                    "ok": True,
                    "command": "init",
                    "name": "docs",
                    "created": True,
                    "size_mb": 1024,
                    "image": f"{HOME}/.finvault/images/docs.sparsebundle",
                }
            ).splitlines(),
            ["Created the encrypted image for docs (1024 MB)", "  ~/.finvault/images/docs.sparsebundle"],
        )
        self.assertIn(
            "docs: image already exists",
            text(
                {
                    "ok": True,
                    "command": "init",
                    "name": "docs",
                    "created": False,
                    "reason": "image already exists",
                    "image": "/i",
                }
            ),
        )
        migrate = text(
            {
                "ok": True,
                "command": "migrate",
                "name": "docs",
                "files": 1,
                "path": f"{HOME}/Docs",
                "plain_copy": f"{HOME}/Docs.plain",
                "image": "/i",
                "next": "run finvault archive",
            }
        )
        self.assertEqual(
            migrate.splitlines(),
            [
                "Moved docs into its image: 1 file",
                "  unlocked at ~/Docs",
                "  original kept at ~/Docs.plain",
                "Next: run finvault archive",
            ],
        )
        archive = text(
            {
                "ok": True,
                "command": "archive",
                "files": 12,
                "folders": ["docs", "notes"],
                "archive": f"{HOME}/.finvault/archive/plain.dmg",
                "next": "delete these .plain folders once you are sure: '/one/Docs.plain', '/two/Notes.plain'",
            }
        )
        self.assertIn("Archived 12 files from docs, notes", archive)
        self.assertIn("~/.finvault/archive/plain.dmg", archive)
        self.assertIn(
            "Next: delete these .plain folders once you are sure: '/one/Docs.plain', '/two/Notes.plain'", archive
        )

    def test_verify_sweep_and_restore(self) -> None:
        verify = text(
            {
                "ok": False,
                "command": "verify",
                "images": [
                    {"name": "docs", "result": "ok"},
                    {
                        "name": "notes",
                        "result": "differs",
                        "missing": 1,
                        "changed": 0,
                        "added": 2,
                        "examples": ["gone.txt", "new.txt"],
                    },
                    {"name": "more", "result": "locked, not checked"},
                ],
            }
        )
        self.assertEqual(
            verify.splitlines(),
            [
                "docs: ok",
                "notes: differs from its checksum list:",
                "  1 missing, 0 changed, 2 added",
                "    gone.txt",
                "    new.txt",
                "more: locked, not checked",
            ],
        )
        dry: dict[str, object] = {
            "ok": True,
            "command": "sweep",
            "dry_run": True,
            "history_lines": 1,
            "paste_files": 2,
            "problems": [],
        }
        self.assertEqual(text(dry), "Would move into the vault: 1 history line, 2 paste files\n")
        self.assertEqual(text({**dry, "dry_run": False, "history_lines": 0, "paste_files": 0}), "Nothing to sweep\n")
        restore = text(
            {
                "ok": True,
                "command": "restore-history",
                "history_lines_restored": 2,
                "paste_files_restored": 0,
                "paste_files_differing": [f"{HOME}/.claude/paste-cache/a.txt"],
            }
        )
        self.assertEqual(
            restore.splitlines(),
            [
                "Restored 2 history lines and 0 paste files",
                "Left alone, content differs from the vault's copy:",
                "  ~/.claude/paste-cache/a.txt",
            ],
        )

    def test_scratch_folders_are_reported_as_deleted_not_moved(self) -> None:
        counts: dict[str, object] = {
            "history_lines": 1,
            "paste_files": 0,
            "file_history_folders": 0,
            "scratch_folders": 2,
            "problems": [],
        }
        dry = text({"ok": True, "command": "sweep", "dry_run": True, **counts}).splitlines()
        self.assertEqual(
            dry, ["Would move into the vault: 1 history line", "Would delete: 2 scratch folders (not kept)"]
        )
        only_scratch = {**counts, "history_lines": 0}
        done = text({"ok": True, "command": "sweep", "dry_run": False, **only_scratch}).splitlines()
        self.assertEqual(done, ["Deleted: 2 scratch folders (not kept)"])
        lock = text({"ok": True, "command": "lock", "locked": ["docs"], "sweep": only_scratch, "failed": []})
        self.assertIn("Deleted: 2 scratch folders (not kept)", lock)
        self.assertNotIn("into the vault", lock)
        status = text(
            {
                "ok": True,
                "command": "status",
                "folders": [],
                "terminals": None,
                "history_holders": None,
                "warnings": [],
                "sweep_pending": only_scratch,
            }
        )
        self.assertIn("Waiting to be deleted: 2 scratch folders (not kept)", status)
        self.assertNotIn("Waiting to be swept", status)

    def test_partial_sweep_error_shows_completed_moves(self) -> None:
        payload: dict[str, object] = {
            "ok": False,
            "command": "lock",
            "error": "partly swept",
            "sweep": {"history_lines": 1, "paste_files": 2, "file_history_files": 3},
        }
        self.assertEqual(text(payload), "Swept before stopping: 1 history line, 2 paste files, 3 backup files\n")
        payload["sweep"] = {"copies_retained": 3}
        self.assertEqual(text(payload), "Archive copies kept after further writes: 3\n")

    def test_errors_show_only_the_details_stderr_lacks(self) -> None:
        busy = text(
            {
                "ok": False,
                "command": "lock",
                "error": "2 process(es) still have files open",
                "hint": "quit them",
                "busy": [{"pid": 41, "command": "zsh", "files": [f"{HOME}/Docs"]}],
                "terminals": [{"address": "t9", "where": "", "busy_pids": [41], "self": False}],
                "killed": [],
            }
        )
        self.assertEqual(
            busy.splitlines(),
            [
                "Processes with files open:",
                "  pid 41 zsh: ~/Docs",
                "Terminals working in the vault:",
                "  t9, busy pids 41",
            ],
        )
        self.assertNotIn("quit them", busy)
        self.assertEqual(text({"ok": False, "command": "verify", "error": "nothing unlocked", "hint": "unlock"}), "")
        problems = text({"ok": False, "command": "lock", "error": "x", "hint": "y", "problems": ["can't read /p"]})
        self.assertIn("  - can't read /p", problems)

    def test_paths_outside_home_are_shown_in_full(self) -> None:
        out = text(
            {
                "ok": True,
                "command": "migrate",
                "name": "d",
                "files": 0,
                "path": "/Users/exampleother/D",
                "plain_copy": "/Volumes/X/D.plain",
                "image": "/i",
                "next": "",
            }
        )
        self.assertIn("/Users/exampleother/D", out)
        self.assertIn("/Volumes/X/D.plain", out)


class OutputModeTest(unittest.TestCase):
    def run_cli(self, argv: list[str], *, tty: bool) -> str:
        out = io.StringIO()
        out.isatty = lambda: tty  # type: ignore[method-assign]  # stand in for a terminal
        outcome_data: dict[str, object] = {"history_lines": 0, "paste_files": 0, "problems": [], "dry_run": True}
        with (
            redirect_stdout(out),
            mock.patch.object(cli, "load_config"),
            mock.patch.object(cli.vault, "sweep", return_value=cli.vault.Outcome(outcome_data)),
        ):
            self.assertEqual(cli.main(argv, deps=mock.Mock()), 0)
        return out.getvalue()

    def test_a_terminal_gets_text_and_a_pipe_gets_json(self) -> None:
        self.assertEqual(self.run_cli(["sweep", "--dry-run"], tty=True), "Nothing to sweep\n")
        self.assertEqual(json.loads(self.run_cli(["sweep", "--dry-run"], tty=False))["command"], "sweep")

    def test_flags_override_the_terminal_check_in_either_position(self) -> None:
        self.assertEqual(json.loads(self.run_cli(["sweep", "--dry-run", "--json"], tty=True))["dry_run"], True)
        self.assertEqual(json.loads(self.run_cli(["--json", "sweep", "--dry-run"], tty=True))["dry_run"], True)
        self.assertEqual(self.run_cli(["sweep", "--dry-run", "--text"], tty=False), "Nothing to sweep\n")

    def test_json_and_text_together_are_refused_on_either_side_of_the_command(self) -> None:
        for argv in (
            ["status", "--json", "--text"],
            ["--json", "--text", "status"],
            ["--json", "status", "--text"],
            ["--text", "status", "--json"],
        ):
            with (
                self.subTest(argv=argv),
                redirect_stdout(io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                cli.build_parser().parse_args(argv)
        self.assertEqual(cli.build_parser().parse_args(["--json", "status", "--json"]).output, "json")
        self.assertEqual(cli.build_parser().parse_args(["--text", "status"]).output, "text")
        self.assertIsNone(cli.build_parser().parse_args(["status"]).output)


class TerminalSafetyTest(unittest.TestCase):
    def test_filesystem_error_shows_the_path_and_escapes_diagnostics(self) -> None:
        path = f"{HOME}/docs\x1b[2J\rFORGED"
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "load_config", side_effect=PermissionError(errno.EPERM, "Not permitted", path)),
            mock.patch("os.path.expanduser", return_value=HOME),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(cli.main(["status", "--text"], deps=mock.Mock()), 1)
        self.assertIn("~/docs\\x1b[2J\\x0dFORGED", out.getvalue())
        self.assertIn(f"fix the permissions on {HOME}/docs\\x1b[2J\\x0dFORGED", err.getvalue())
        self.assertNotIn("\x1b", err.getvalue())
        self.assertNotIn("\r", err.getvalue())

    def test_control_and_bidi_characters_in_outside_data_are_escaped(self) -> None:
        hostile = "/tmp/a\x1b[2J\x1b[HFORGED\rLocked: all\nWarning: none\u202egnp.exe\x9b"
        out = text(
            {
                "ok": True,
                "command": "status",
                "folders": [
                    {"name": "docs", "path": hostile, "image": True, "unlocked": False, "mountpoint_mode": "0o0"}
                ],
                "terminals": [{"address": "t1\x07", "where": "\x1b]0;title\x07", "busy_pids": [1], "self": False}],
                "warnings": ["bad\x1b[31m"],
            }
        )
        for raw in ("\x1b", "\r", "\x07", "\u202e", "\x9b"):
            self.assertNotIn(raw, out)
        self.assertEqual(len(out.splitlines()), 5)
        self.assertIn("/tmp/a\\x1b[2J\\x1b[HFORGED\\x0dLocked: all\\x0aWarning: none\\u202egnp.exe\\x9b", out)

    def test_ordinary_text_passes_through_unchanged(self) -> None:
        self.assertEqual(
            render.clean("~/Documents/Finances — Café 2026/ü.csv"), "~/Documents/Finances — Café 2026/ü.csv"
        )

    def test_stderr_diagnostics_are_escaped(self) -> None:
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            cli._warn("x\x1b[2Jy")  # pyright: ignore[reportPrivateUsage]  # the stderr writer under test
        self.assertEqual(err.getvalue(), "finvault: warning: x\\x1b[2Jy\n")


if __name__ == "__main__":
    unittest.main()

"""Checksum lists built from folders made in each test."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from finvault import manifest as mf
from finvault.errors import FinvaultError
from tests.helpers import TempDirTest


class ManifestTest(TempDirTest):
    def test_v2_requires_dates_and_v1_still_checks_content(self) -> None:
        root = self.build_tree()
        current = mf.build_manifest(root)
        data = current.to_json()
        self.assertEqual(data["schema_version"], 2)
        dates = data.pop("times")
        self.assertEqual(set(dates), {"a.txt", "history", "history/old.txt"})  # type: ignore[arg-type]
        with self.assertRaises(FinvaultError):
            mf.Manifest.from_json(data, mf.manifest_path(root))
        data["schema_version"] = 1
        legacy = mf.Manifest.from_json(data, mf.manifest_path(root))
        self.assertTrue(mf.compare(legacy, current).ok())
        Path(root, "a.txt").write_text("changed")
        self.assertEqual(mf.compare(legacy, mf.build_manifest(root)).changed, ["a.txt"])

    def test_damaged_list_points_to_plain_copy_and_rollback(self) -> None:
        root = self.build_tree()
        Path(root + ".plain").mkdir()
        mf.save_manifest(root, mf.build_manifest(root))
        path = Path(mf.manifest_path(root))
        for bad in ("{", json.dumps({"schema_version": 1}), json.dumps({"schema_version": 2, "files": {}})):
            path.write_text(bad)
            with self.subTest(bad=bad), self.assertRaises(FinvaultError) as ctx:
                mf.load_manifest(root)
            self.assertIn(root + ".plain", ctx.exception.hint)
            self.assertIn("README: Rollback", ctx.exception.hint)
            self.assertNotIn("migrate again", ctx.exception.hint)

    def test_unreadable_creation_date_has_a_recovery_hint(self) -> None:
        root = self.build_tree()
        with mock.patch.object(mf, "macattrs", create=True) as attrs, self.assertRaises(FinvaultError) as ctx:
            attrs.birthtime_ns.side_effect = OSError("unavailable")
            mf.build_manifest(root)
        self.assertIn("creation date", ctx.exception.message)
        self.assertIn("permissions", ctx.exception.hint)

    def build_tree(self) -> str:
        self.write("root/a.txt", "a")
        self.write("root/history/old.txt", "old")
        os.symlink("a.txt", self.path("root", "link"))
        return self.path("root")

    def test_compare_reports_missing_changed_and_added(self) -> None:
        root = self.build_tree()
        before = mf.build_manifest(root)
        Path(root, "a.txt").write_text("edited")
        os.unlink(os.path.join(root, "link"))
        self.write("root/new.txt", "new")
        diff = mf.compare(before, mf.build_manifest(root))
        self.assertEqual((diff.missing, diff.changed, diff.added), (["link"], ["a.txt"], ["new.txt"]))

    def test_without_drops_top_level_names_like_build_exclude(self) -> None:
        root = self.build_tree()
        full = mf.build_manifest(root)
        excluded = mf.build_manifest(root, exclude=frozenset({"history"}))
        self.assertTrue(mf.compare(full.without(frozenset({"history"})), excluded).ok())
        self.assertFalse(mf.compare(full, excluded).ok())
        self.assertIs(full.without(frozenset()), full)

    def test_saved_manifest_round_trips(self) -> None:
        root = self.build_tree()
        m = mf.build_manifest(root)
        mf.save_manifest(root, m)
        self.assertTrue(mf.compare(m, mf.load_manifest(root)).ok())
        self.assertTrue(mf.compare(m, mf.build_manifest(root, volume_root=True)).ok())

    def test_save_does_not_follow_a_preexisting_temp_symlink(self) -> None:
        root = self.build_tree()
        note = Path(self.write("note", "keep"))
        metadata = Path(root, ".finvault")
        metadata.mkdir()
        link = metadata / "manifest.json.tmp"
        link.symlink_to(note)
        manifest = mf.build_manifest(root, volume_root=True)
        mf.save_manifest(root, manifest)
        self.assertEqual(note.read_text(), "keep")
        self.assertTrue(link.is_symlink())
        self.assertEqual(mf.load_manifest(root), manifest)

    def test_save_refuses_a_linked_metadata_folder(self) -> None:
        root = self.build_tree()
        outside = Path(self.tmp, "elsewhere")
        outside.mkdir()
        Path(root, ".finvault").symlink_to(outside)
        with self.assertRaises(FinvaultError) as ctx:
            mf.save_manifest(root, mf.Manifest())
        self.assertIn("symlink", ctx.exception.message)
        self.assertTrue(ctx.exception.hint)
        self.assertEqual(os.listdir(outside), [])

    def test_a_folder_that_cant_be_read_fails_the_walk(self) -> None:
        root = self.build_tree()
        os.chmod(self.path("root", "history"), 0o000)
        try:
            with self.assertRaises(FinvaultError) as ctx:
                mf.build_manifest(root)
        finally:
            os.chmod(self.path("root", "history"), 0o700)
        self.assertIn("history", ctx.exception.message)


if __name__ == "__main__":
    unittest.main()

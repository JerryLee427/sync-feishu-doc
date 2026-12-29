import hashlib
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from feishu_sync.local import apply_backfill
from feishu_sync.source import prepare


def _change(lines: str, old: str, new: str) -> dict:
    return {
        "block_id": f"lines:{lines}",
        "expected_hash": hashlib.sha256(old.encode("utf-8")).hexdigest(),
        "old": old,
        "new": new,
    }


class BackfillTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.path = self.root / "样稿.md"

    def report(self, original: bytes, *plan: dict) -> dict:
        self.path.write_bytes(original)
        return {
            "source": {"path": str(self.path)},
            "source_version": {"kind": "sha256", "value": hashlib.sha256(original).hexdigest()},
            "status": "remote_changed",
            "pending_update": False,
            "source_changes": {},
            "outside_changes": [],
            "backfill_plan": list(plan),
        }

    def assert_no_temporary_files(self):
        self.assertEqual(list(self.root.glob(".feishu-backfill-*")), [])

    def test_duplicate_content_matches_by_position(self):
        original = b"# Intro\n\nSame\n\nSame\n"
        report = self.report(original, _change("5-6", "Same\n", "Updated\n"))
        apply_backfill(self.path, report)
        self.assertEqual(self.path.read_bytes(), b"# Intro\n\nSame\n\nUpdated\n")
        self.assert_no_temporary_files()

    def test_bom_crlf_unicode_order_and_permissions(self):
        original = "# 标题\r\n\r\n第一轮\r\n\r\n第二轮🔍\r\n".encode("utf-8-sig")
        report = self.report(original)
        manifest = prepare(self.path, self.root / "preview")
        self.assertEqual(manifest["source_version"], report["source_version"])
        first, second = manifest["blocks"]
        self.assertEqual([first["id"], second["id"]], ["lines:3-4", "lines:5-6"])
        report["backfill_plan"] = [
            {"block_id": block["id"], "expected_hash": block["hash"],
             "old": block["markdown"], "new": replacement}
            for block, replacement in ((second, "第二轮更新🌿\n"), (first, "第一轮已验\n"))
        ]
        self.path.chmod(0o640)
        apply_backfill(self.path, report)
        expected = "# 标题\r\n\r\n第一轮已验\r\n\r\n第二轮更新🌿\r\n".encode("utf-8-sig")
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)

    def test_cr_and_no_final_line_ending(self):
        report = self.report(b"A\r\rB", _change("3-3", "B", "D"))
        apply_backfill(self.path, report)
        self.assertEqual(self.path.read_bytes(), b"A\r\rD")

    def test_mixed_newlines_preserved_per_line(self):
        original = b"A\r\n\r\nB\n"
        report = self.report(original, _change("1-2", "A\n", "C\n"), _change("3-4", "B\n", "D\n"))
        apply_backfill(self.path, report)
        self.assertEqual(self.path.read_bytes(), b"C\r\n\r\nD\n")

    def test_guard_failures_leave_all_blocks_intact(self):
        original = b"A\n\nB\n"
        first = _change("1-2", "A\n", "C\n")
        second = _change("3-4", "B\n", "D\n")
        for invalid in (
            first,
            _change("2-3", "\nB", "\nD"),
            dict(second, block_id="lines:0-4"),
            dict(second, block_id="lines:4-3"),
            dict(second, block_id="lines:3-5"),
            dict(second, expected_hash="bad"),
            dict(second, old="B"),
            dict(second, new="D"),
            dict(second, new="D\nE"),
            dict(second, new="D\r\n"),
        ):
            with self.subTest(invalid=invalid):
                report = self.report(original, first, invalid)
                with self.assertRaises((ValueError, RuntimeError)):
                    apply_backfill(self.path, report)
                self.assertEqual(self.path.read_bytes(), original)
                self.assert_no_temporary_files()

    def test_report_requires_exact_path_and_clean_backfill_conditions(self):
        original = b"A"
        report = self.report(original, _change("1-1", "A", "B"))
        other = self.root / "other.md"
        other.write_bytes(original)
        with self.assertRaises(ValueError):
            apply_backfill(other, report)
        for fields in (
            {"status": "conflict"},
            {"pending_update": True},
            {"source_changes": {"blocks": [{}]}},
            {"outside_changes": [{}]},
            {"source_version": {"kind": "through_sequence", "value": 4}},
            {"backfill_plan": []},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                apply_backfill(self.path, dict(report, **fields))
        self.assertEqual(other.read_bytes(), original)
        self.assertEqual(self.path.read_bytes(), original)

    def test_link_and_non_regular_sources_rejected(self):
        original = b"A"
        report = self.report(original, _change("1-1", "A", "B"))
        link = self.root / "link.md"
        link.symlink_to(self.path)
        directory_link = self.root / "linkdir"
        directory_link.symlink_to(self.root, target_is_directory=True)
        fifo = self.root / "pipe.md"
        os.mkfifo(fifo)
        for path in (link, directory_link / self.path.name, fifo, self.root):
            with self.subTest(path=path), self.assertRaises(ValueError):
                apply_backfill(path, dict(report, source={"path": str(path)}))
        self.assertEqual(self.path.read_bytes(), original)

    def test_edit_outside_planned_block_invalidates_file_version(self):
        report = self.report(b"A\n\nB", _change("3-3", "B", "C"))
        self.path.write_bytes(b"Edited\n\nB")
        with self.assertRaises(RuntimeError):
            apply_backfill(self.path, report)
        self.assertEqual(self.path.read_bytes(), b"Edited\n\nB")
        self.assert_no_temporary_files()

    def test_concurrent_inplace_edit_and_replacement_with_identical_bytes(self):
        def edit_inplace():
            self.path.write_bytes(b"Edited externally")
            return b"Edited externally"

        def replace_with_same_content():
            other = self.root / "editor.md"
            other.write_bytes(b"A")
            other.replace(self.path)
            return b"A"

        for edit in (edit_inplace, replace_with_same_content):
            with self.subTest(edit=edit.__name__):
                report = self.report(b"A", _change("1-1", "A", "B"))
                expected = []
                with patch("feishu_sync.local.os.fsync", side_effect=lambda _fd: expected.append(edit())):
                    with self.assertRaises(RuntimeError):
                        apply_backfill(self.path, report)
                self.assertEqual(self.path.read_bytes(), expected[0])
                self.assert_no_temporary_files()

    def test_failed_atomic_replace_removes_temporary_file(self):
        report = self.report(b"A", _change("1-1", "A", "B"))
        with patch("feishu_sync.local.os.replace", side_effect=OSError("denied")):
            with self.assertRaisesRegex(OSError, "denied"):
                apply_backfill(self.path, report)
        self.assertEqual(self.path.read_bytes(), b"A")
        self.assert_no_temporary_files()

    def test_deadline_checked_before_committing_prepared_file(self):
        report = self.report(b"A", _change("1-1", "A", "B"))

        def deadline_elapsed():
            self.assertEqual(self.path.read_bytes(), b"A")
            temporary, = self.root.glob(".feishu-backfill-*")
            self.assertEqual(temporary.read_bytes(), b"B")
            return False

        with patch("feishu_sync.local.os.replace") as replace:
            with self.assertRaisesRegex(RuntimeError, "运行期限已到"):
                apply_backfill(self.path, report, may_write=deadline_elapsed)
            replace.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"A")
        self.assert_no_temporary_files()


if __name__ == "__main__":
    unittest.main()

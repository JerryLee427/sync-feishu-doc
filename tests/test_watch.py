import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, call, patch

from feishu_sync import __main__, local, watch


URL = "https://example-tenant.feishu.cn/docx/ExampleDocument"
MARKDOWN = Path("source.md")
PAGES = Path("fresh-page.json")
WORK = Path("run")


def report(status="unchanged", **overrides):
    return {
        "status": status,
        "target": URL,
        "source": {"path": str(MARKDOWN.resolve()), "page_id": None},
        "source_version": {"kind": "sha256", "value": "digest"},
        "base_revision_id": 12,
        "revision_id": 12,
        "changes": [],
        "source_changes": {},
        "outside_changes": [],
        "pending_update": False,
        "backfill_plan": [],
        **overrides,
    }


SOURCE_CHANGED = report("source_changed", source_changes={"blocks": [{"after": "private source text"}]})
REMOTE_CHANGED = report(
    "remote_changed", revision_id=13, changes=[{"kind": "replace", "block_id": "lines:3-3"}],
    backfill_plan=[{"block_id": "lines:3-3", "old": "private old text", "new": "private new text"}],
)
PREVIEW = {"status": "preview", "revision_id": 12, "preview_token": "fake-preview-token"}


class Clock:
    def __init__(self):
        self.elapsed = 0
        self.wall = 0
        self.sleeps = []

    def monotonic(self):
        return self.elapsed

    def time(self):
        return 1000 + self.wall

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.advance(seconds)

    def advance(self, seconds):
        self.elapsed += seconds
        self.wall += seconds


class Output(io.StringIO):
    flushes = 0

    def flush(self):
        self.flushes += 1
        return super().flush()


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.pull = self.enterContext(patch.object(watch.sync, "pull", return_value=report()))
        self.update = self.enterContext(patch.object(watch.sync, "update", return_value=PREVIEW))
        self.backfill = self.enterContext(patch.object(local, "apply_backfill"))
        self.clock = Clock()
        self.enterContext(patch.object(watch, "time", self.clock))
        self.output = self.enterContext(redirect_stdout(Output()))

    def summaries(self):
        rows = [json.loads(line) for line in self.output.getvalue().splitlines()]
        for row in rows:
            self.assertEqual(row["report"], str((WORK / "changes.json").resolve()))
            self.assertNotIn("private", json.dumps({key: value for key, value in row.items() if key != "report"}))
        self.assertEqual(self.output.flushes, len(rows))
        return rows

    def test_default_single_check_reads_without_writing_or_waiting(self):
        watch.watch(MARKDOWN, URL, WORK, once=True)
        self.assertEqual([row["status"] for row in self.summaries()], ["unchanged"])
        self.pull.assert_called_once_with(MARKDOWN, URL, WORK, automatic=True)
        self.update.assert_not_called()
        self.backfill.assert_not_called()
        self.assertEqual(self.clock.sleeps, [])

    def test_interval_runs_after_completion_and_skips_round_at_deadline(self):
        starts = []

        def timed_check(*args, **kwargs):
            starts.append(self.clock.monotonic())
            self.clock.advance(2)
            return report()

        self.pull.side_effect = timed_check
        watch.watch(MARKDOWN, URL, WORK, duration=17, interval=5)
        self.assertEqual(starts, [0, 7, 14])
        self.assertEqual(self.clock.sleeps, [5, 5, 1])
        self.assertEqual([row["status"] for row in self.summaries()], ["unchanged"] * 3)

    def test_conflict_pending_outside_changes_and_check_changes_stop(self):
        for mode, current in (
            ("both", report("conflict")),
            ("both", report("source_changed", pending_update=True)),
            ("both", dict(REMOTE_CHANGED, outside_changes=[{"summary": "private remote text"}])),
            ("check", SOURCE_CHANGED),
            ("check", REMOTE_CHANGED),
            ("check", report(baseline_advanced=True)),
            ("push", REMOTE_CHANGED),
            ("both", dict(REMOTE_CHANGED, backfill_plan=[])),
        ):
            with self.subTest(mode=mode, status=current["status"]):
                self.pull.return_value = current
                self.pull.reset_mock()
                self.output.seek(0)
                self.output.truncate(0)
                self.output.flushes = 0
                watch.watch(MARKDOWN, URL, WORK, mode=mode)
                self.pull.assert_called_once()
                self.assertEqual(self.summaries()[0]["status"], "review")
                self.assertEqual(self.clock.sleeps, [])
        self.update.assert_not_called()
        self.backfill.assert_not_called()

    def test_markdown_push_requires_preview_and_confirms_new_version(self):
        self.pull.return_value = SOURCE_CHANGED
        self.update.side_effect = [PREVIEW, {"status": "confirmed", "revision_id": 13}]
        watch.watch(MARKDOWN, URL, WORK, mode="push", once=True)
        self.assertEqual(self.update.call_args_list, [
            call(MARKDOWN, URL, WORK, automatic=True),
            call(MARKDOWN, URL, WORK, apply=True, automatic=True, preview_token=PREVIEW["preview_token"],
                 may_write=ANY),
        ])
        row, = self.summaries()
        self.assertEqual((row["status"], row["revision_id"]), ("updated", 13))
        self.backfill.assert_not_called()

    def test_unsafe_or_stale_preview_stops_without_applying(self):
        self.pull.return_value = SOURCE_CHANGED
        self.update.side_effect = ValueError("private unsupported Markdown")
        watch.watch(MARKDOWN, URL, WORK, mode="both")
        self.assertEqual(self.summaries()[0]["status"], "review")
        self.update.assert_called_once_with(MARKDOWN, URL, WORK, automatic=True)

    def test_changed_remote_revision_mid_preview_stops(self):
        self.pull.return_value = SOURCE_CHANGED
        self.update.return_value = dict(PREVIEW, revision_id=13)
        watch.watch(MARKDOWN, URL, WORK, mode="push", once=True)
        self.assertEqual(self.summaries()[0]["status"], "review")
        self.update.assert_called_once()

    def test_pages_single_round_previews_push_without_applying(self):
        self.pull.return_value = SOURCE_CHANGED
        watch.watch(PAGES, URL, WORK, mode="both", once=True)
        row, = self.summaries()
        self.assertEqual(row["status"], "ready_to_push")
        self.assertEqual(row["preview_token"], PREVIEW["preview_token"])
        self.update.assert_called_once_with(PAGES, URL, WORK, automatic=True)

    def test_pages_single_round_defers_backfill_to_live_driver(self):
        self.pull.return_value = REMOTE_CHANGED
        watch.watch(PAGES, URL, WORK, mode="both", once=True)
        self.assertEqual(self.summaries()[0]["status"], "ready_to_backfill")
        self.pull.assert_called_once()
        self.backfill.assert_not_called()
        self.update.assert_not_called()

    def test_check_gives_an_explicit_reason_for_aligned_baseline_advancement(self):
        self.pull.return_value = report(revision_id=13, baseline_advanced=True)
        watch.watch(PAGES, URL, WORK, once=True)
        row, = self.summaries()
        self.assertEqual((row["status"], row["reason"], row["revision_id"]), ("review", "baseline_advanced", 13))
        self.update.assert_not_called()
        self.backfill.assert_not_called()

    def test_markdown_backfill_rechecks_both_versions_then_verifies(self):
        self.pull.side_effect = [REMOTE_CHANGED, REMOTE_CHANGED, report(revision_id=13)]
        watch.watch(MARKDOWN, URL, WORK, mode="both", once=True)
        self.assertEqual([row["status"] for row in self.summaries()], ["backfilled"])
        self.backfill.assert_called_once_with(MARKDOWN, REMOTE_CHANGED, may_write=ANY)
        self.assertEqual(self.pull.call_args_list, [call(MARKDOWN, URL, WORK, automatic=True)] * 3)

    def test_changed_source_version_or_plan_prevents_backfill(self):
        for fresh in (
            dict(REMOTE_CHANGED, revision_id=14),
            dict(REMOTE_CHANGED, source_version={"kind": "sha256", "value": "another"}),
            dict(REMOTE_CHANGED, backfill_plan=[{"block_id": "lines:9-9"}]),
        ):
            with self.subTest(fresh=fresh):
                self.output.seek(0)
                self.output.truncate(0)
                self.output.flushes = 0
                self.pull.side_effect = [REMOTE_CHANGED, fresh]
                watch.watch(MARKDOWN, URL, WORK, mode="both")
                self.assertEqual(self.summaries()[0]["status"], "review")
                self.backfill.assert_not_called()

    def test_backfill_without_unchanged_readback_stops(self):
        self.pull.side_effect = [REMOTE_CHANGED, REMOTE_CHANGED, SOURCE_CHANGED]
        watch.watch(MARKDOWN, URL, WORK, mode="both")
        self.backfill.assert_called_once()
        self.assertEqual(self.summaries()[0]["status"], "review")
        self.assertEqual(self.clock.sleeps, [])

    def test_wall_deadline_blocks_write_when_monotonic_clock_did_not_advance(self):
        self.pull.return_value = SOURCE_CHANGED

        def preview_before_resume(*args, **kwargs):
            self.clock.wall += 3600
            return PREVIEW

        self.update.side_effect = preview_before_resume
        watch.watch(MARKDOWN, URL, WORK, mode="both", duration=60)
        self.update.assert_called_once_with(MARKDOWN, URL, WORK, automatic=True)
        self.assertEqual(self.summaries()[0]["reason"], "deadline_elapsed")
        self.assertEqual(self.clock.sleeps, [])

    def test_markdown_update_receives_deadline_guard_for_its_commit(self):
        self.pull.return_value = SOURCE_CHANGED

        def update(*args, **options):
            if not options.get("apply"):
                return PREVIEW
            self.assertTrue(options["may_write"]())
            self.clock.wall += 60
            self.assertFalse(options["may_write"]())
            raise RuntimeError("commit deadline")

        self.update.side_effect = update
        with self.assertRaisesRegex(RuntimeError, "commit deadline"):
            watch.watch(MARKDOWN, URL, WORK, mode="push", duration=60)
        self.assertEqual(self.update.call_count, 2)
        self.assertEqual(self.clock.sleeps, [])

    def test_markdown_backfill_receives_deadline_guard_for_its_commit(self):
        self.pull.return_value = REMOTE_CHANGED

        def backfill(path, current, *, may_write):
            self.assertTrue(may_write())
            self.clock.wall += 60
            self.assertFalse(may_write())
            raise RuntimeError("commit deadline")

        self.backfill.side_effect = backfill
        watch.watch(MARKDOWN, URL, WORK, mode="both", duration=60)
        self.assertEqual(self.summaries()[0]["reason"], "backfill_refused")
        self.backfill.assert_called_once()
        self.assertEqual(self.pull.call_count, 2)

    def test_wall_clock_rollback_does_not_extend_monotonic_deadline(self):
        self.pull.return_value = SOURCE_CHANGED

        def preview_with_clock_rollback(*args, **kwargs):
            self.clock.wall -= 3600
            self.clock.elapsed += 60
            return PREVIEW

        self.update.side_effect = preview_with_clock_rollback
        watch.watch(MARKDOWN, URL, WORK, mode="push", duration=60)
        self.update.assert_called_once()
        self.assertEqual(self.summaries()[0]["reason"], "deadline_elapsed")

    def test_static_pages_cannot_loop_and_other_file_types_are_refused(self):
        for source, options in ((PAGES, {}), (Path("data.csv"), {"once": True}), (MARKDOWN, {"interval": 0}),
                                (MARKDOWN, {"duration": -1})):
            with self.subTest(source=source, options=options), self.assertRaises(ValueError):
                watch.watch(source, URL, WORK, **options)
        self.pull.assert_not_called()

    def test_cli_review_exits_success_with_one_json_line(self):
        self.pull.return_value = SOURCE_CHANGED
        code = __main__.main(["watch", str(MARKDOWN), "--doc", URL, "--work", str(WORK), "--once"])
        self.assertEqual(code, 0)
        self.assertEqual([row["status"] for row in self.summaries()], ["review"])

    def test_cli_interrupted_sleep_never_starts_second_round(self):
        with patch.object(self.clock, "sleep", side_effect=KeyboardInterrupt), redirect_stderr(io.StringIO()):
            code = __main__.main(["watch", str(MARKDOWN), "--doc", URL, "--work", str(WORK)])
        self.assertEqual(code, 130)
        self.pull.assert_called_once()
        self.assertEqual([row["status"] for row in self.summaries()], ["unchanged"])

    def test_cli_update_passes_automatic_flag_and_keeps_apply_explicit(self):
        base = ["update", str(PAGES), "--doc", URL, "--work", str(WORK), "--automatic"]
        self.assertEqual(__main__.main(base), 0)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(__main__.main([*base, "--apply"]), 1)
            self.assertEqual(__main__.main([*base, "--preview-token", PREVIEW["preview_token"]]), 1)
        self.assertEqual(__main__.main([*base, "--apply", "--preview-token", PREVIEW["preview_token"]]), 0)
        self.assertEqual(self.update.call_args_list, [
            call(PAGES, URL, WORK, apply=False, automatic=True, preview_token=None),
            call(PAGES, URL, WORK, apply=True, automatic=True, preview_token=PREVIEW["preview_token"]),
        ])

    def test_cli_deadline_is_optional_and_restricted_to_automatic_apply(self):
        base = ["update", str(PAGES), "--doc", URL, "--work", str(WORK)]
        deadline = ["--deadline-ms", "1001000"]
        with redirect_stderr(io.StringIO()):
            self.assertEqual(__main__.main([*base, *deadline]), 1)
            self.assertEqual(__main__.main([*base, "--apply", *deadline]), 1)
            self.assertEqual(__main__.main([*base, "--automatic", *deadline]), 1)
        self.update.assert_not_called()
        options = ["--apply", "--automatic", "--preview-token", PREVIEW["preview_token"], *deadline]
        with patch.object(__main__, "time", self.clock):
            self.assertEqual(__main__.main([*base, *options]), 0)
            may_write = self.update.call_args.kwargs["may_write"]
            self.assertTrue(may_write())
            self.clock.advance(1)
            self.assertFalse(may_write())


class WatchRoundTripTest(unittest.TestCase):
    def test_markdown_push_and_backfill_share_a_single_confirmed_baseline(self):
        from tests.test_sync import DOC, MARKDOWN as body, Feishu

        remote = Feishu()
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path, work = folder / "source.md", folder / "work"
        self.enterContext(patch("feishu_sync.sync.lark.fetch", remote.fetch))
        self.enterContext(patch("feishu_sync.sync.lark.append", remote.append))
        self.enterContext(patch("feishu_sync.sync.lark.update_text", remote.update_text))
        path.write_text(body, encoding="utf-8")
        watch.sync.push(path, DOC, work, apply=True)

        path.write_text(body.replace("后续文字", "本地改动"), encoding="utf-8")
        output = self.enterContext(redirect_stdout(Output()))
        watch.watch(path, DOC, work, mode="both", once=True)
        self.assertEqual(len(remote.updates), 1)
        self.assertIn("本地改动", remote.content)

        remote.content = remote.content.replace("本地改动", "飞书改动")
        remote.revision += 1
        watch.watch(path, DOC, work, mode="both", once=True)
        self.assertEqual(path.read_text(encoding="utf-8"), body.replace("后续文字", "飞书改动"))
        self.assertEqual(len(remote.updates), 1)

        watch.watch(path, DOC, work, once=True)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["status"] for row in rows], ["updated", "backfilled", "unchanged"])
        self.assertEqual([row["revision_id"] for row in rows], [3, 4, 4])

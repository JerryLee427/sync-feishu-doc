"""Run a bounded foreground check or synchronization of an existing document pair."""

import json
import time
from collections.abc import Callable
from pathlib import Path

from . import sync


MODES = ("check", "push", "both")
DEFAULT_INTERVAL = 300
DEFAULT_DURATION = 3600
_BACKFILL_GUARDS = (
    "status", "target", "source", "base_revision_id", "revision_id", "source_version", "backfill_plan",
    "pending_update", "source_changes", "outside_changes",
)


def _needs_review(report: dict) -> bool:
    return bool(report.get("pending_update") or report.get("outside_changes") or report["status"] == "conflict")


def _unchanged(report: dict) -> bool:
    return (
        report["status"] == "unchanged" and not _needs_review(report)
        and not report.get("changes") and not report.get("source_changes")
    )


def _result(status: str, report: dict, work: Path, *, reason: str | None = None) -> dict:
    summary = {
        "status": status,
        "revision_id": report["revision_id"],
        "report": str((work / "changes.json").resolve()),
    }
    if reason is not None:
        summary["reason"] = reason
    return summary


def _foreground_round(path: Path, url: str, work: Path, mode: str, may_write: Callable[[], bool]) -> dict:
    report = sync.pull(path, url, work, automatic=True)
    status = report["status"]
    is_pages = path.suffix.lower() == ".json"

    if _needs_review(report):
        return _result("review", report, work, reason="conflict_pending_or_outside_changes")
    if _unchanged(report):
        if mode == "check" and report.get("baseline_advanced"):
            return _result("review", report, work, reason="baseline_advanced")
        return _result("unchanged", report, work)
    if mode == "check":
        return _result("review", report, work, reason="changes_detected")

    if status == "source_changed" and not report.get("changes"):
        if not may_write():
            return _result("review", report, work, reason="deadline_elapsed")
        try:
            preview = sync.update(path, url, work, automatic=True)
        except (ValueError, RuntimeError):
            return _result("review", report, work, reason="update_preview_failed")
        token = preview.get("preview_token")
        if (
            preview["status"] != "preview" or preview["revision_id"] != report["revision_id"]
            or not isinstance(token, str) or not token
        ):
            return _result("review", report, work, reason="update_preview_changed")
        if not may_write():
            return _result("review", report, work, reason="deadline_elapsed")
        if is_pages:
            return dict(_result("ready_to_push", report, work), preview_token=token)
        applied = sync.update(path, url, work, apply=True, automatic=True, preview_token=token, may_write=may_write)
        if applied["status"] != "confirmed":
            return _result("review", report, work, reason="update_unconfirmed")
        return _result("updated", applied, work)

    if status == "remote_changed" and mode == "both" and report.get("backfill_plan"):
        if not may_write():
            return _result("review", report, work, reason="deadline_elapsed")
        if is_pages:
            return _result("ready_to_backfill", report, work)
        from . import local

        fresh = sync.pull(path, url, work, automatic=True)
        if any(key not in fresh or key not in report or fresh[key] != report[key] for key in _BACKFILL_GUARDS):
            return _result("review", fresh, work, reason="backfill_plan_changed")
        if not may_write():
            return _result("review", fresh, work, reason="deadline_elapsed")
        try:
            local.apply_backfill(path, fresh, may_write=may_write)
        except (ValueError, RuntimeError):
            return _result("review", fresh, work, reason="backfill_refused")
        verified = sync.pull(path, url, work, automatic=True)
        if _unchanged(verified) and all(verified.get(key) == fresh[key] for key in ("target", "source")):
            return _result("backfilled", verified, work)
        return _result("review", verified, work, reason="backfill_unconfirmed")

    return _result("review", report, work, reason="unsupported_or_unapproved_changes")


def watch(
    path: Path,
    url: str,
    work: Path,
    *,
    mode: str = "check",
    interval: int = DEFAULT_INTERVAL,
    duration: int = DEFAULT_DURATION,
    once: bool = False,
) -> None:
    """Run one immediate round or repeat after each interval until the deadline."""
    if mode not in MODES:
        raise ValueError("定时同步模式须为 check、push 或 both。")
    if type(interval) is not int or type(duration) is not int or min(interval, duration) <= 0:
        raise ValueError("检查间隔与运行时长须为正整数秒。")
    suffix = path.suffix.lower()
    if suffix not in {".md", ".markdown", ".json"}:
        raise ValueError("定时同步源文件须为 .md、.markdown 或 Pages 快照 .json。")
    if suffix == ".json" and not once:
        raise ValueError("静态 Pages 快照仅支持 watch --once，请先在 Codex 刷新快照。")

    monotonic_deadline = time.monotonic() + duration
    wall_deadline = time.time() + duration

    def remaining() -> float:
        return min(monotonic_deadline - time.monotonic(), wall_deadline - time.time())

    def before_deadline() -> bool:
        return remaining() > 0

    while before_deadline():
        summary = _foreground_round(path, url, work, mode, before_deadline)
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")), flush=True)
        if once or summary["status"] == "review":
            return
        seconds_left = remaining()
        if seconds_left <= 0:
            return
        time.sleep(min(interval, seconds_left))

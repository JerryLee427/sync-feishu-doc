"""Apply a verified Feishu text backfill to its local Markdown source."""

from codecs import BOM_UTF8
from collections.abc import Callable
import hashlib
import os
from pathlib import Path
import re
import stat
from uuid import uuid4


_LINE_RANGE = re.compile(r"lines:([1-9][0-9]*)-([1-9][0-9]*)")
_NEWLINE = re.compile(r"\r\n|\r|\n")
_UNSAFE_TEXT = re.compile(r"[\x00-\x08\x0b-\x1f\x85\u2028\u2029\ufeff]")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stamp(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _snapshot(directory: int, name: str) -> tuple[bytes, os.stat_result]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("回填目标须是普通 Markdown 文件。")
        with os.fdopen(fd, "rb", closefd=False) as source:
            data = source.read()
        named = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if _stamp(info) != _stamp(os.fstat(fd)) or _stamp(info) != _stamp(named):
            raise RuntimeError("读取时源文件已变化，请重新回读。")
    finally:
        os.close(fd)
    return data, info


def _updated_bytes(original: bytes, plan: list[dict]) -> bytes:
    text = original.decode("utf-8-sig")
    # Match source._local_blocks, including the possible final empty line.
    lines = _NEWLINE.split(text)
    endings = _NEWLINE.findall(text) + [""]
    replacements = []
    for entry in plan:
        if not isinstance(entry, dict):
            raise ValueError("回填计划中的块无效。")
        block_id = entry.get("block_id")
        match = _LINE_RANGE.fullmatch(block_id) if isinstance(block_id, str) else None
        if match is None:
            raise ValueError("回填计划缺少有效的 Markdown 行范围。")
        start, end = map(int, match.groups())
        if end < start or end > len(lines):
            raise ValueError("回填计划中的行范围越界。")
        original_lines = lines[start - 1:end]
        old = "\n".join(original_lines)
        if entry.get("old") != old or entry.get("expected_hash") != _sha256(old.encode("utf-8")):
            raise RuntimeError("回填计划中的块与当前原文不符，请重新回读。")
        new = entry.get("new")
        if not isinstance(new, str) or new == old or _UNSAFE_TEXT.search(new):
            raise ValueError("回填正文无效。")
        new_lines = new.split("\n")
        if len(new_lines) != len(original_lines) or any(
            before != after and (not before.strip() or not after.strip())
            for before, after in zip(original_lines, new_lines)
        ):
            raise ValueError("回填须保留块的行数与空行。")
        replacements.append((start - 1, end, new_lines))

    previous_end = 0
    for start, end, new_lines in sorted(replacements, key=lambda part: part[0]):
        if start < previous_end:
            raise ValueError("回填计划中的行范围重复或重叠。")
        lines[start:end] = new_lines
        previous_end = end
    bom = BOM_UTF8 if original.startswith(BOM_UTF8) else b""
    return bom + "".join(line + ending for line, ending in zip(lines, endings, strict=True)).encode("utf-8")


def apply_backfill(path: Path, report: dict, *, may_write: Callable[[], bool] | None = None) -> None:
    """Apply all reviewed, same-shape block edits or leave the file intact."""
    path = path.absolute()
    binding = report.get("source")
    if (not isinstance(binding, dict) or binding.get("path") != str(path)
            or path.suffix.lower() == ".json" or path.resolve(strict=True) != path):
        raise ValueError("回填路径须为报告绑定的本地 Markdown 源文件，且不得经过符号链接。")
    version, plan = report.get("source_version"), report.get("backfill_plan")
    if (report.get("status") != "remote_changed" or report.get("pending_update") is not False
            or report.get("source_changes") != {} or report.get("outside_changes") != []
            or not isinstance(version, dict) or version.get("kind") != "sha256"
            or not isinstance(plan, list) or not plan):
        raise ValueError("当前同步报告不满足自动回填条件。")

    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        original, info = _snapshot(directory, path.name)
        if version.get("value") != _sha256(original):
            raise RuntimeError("源文件版本已变化，请重新回读。")
        updated = _updated_bytes(original, plan)
        temporary = f".feishu-backfill-{uuid4().hex}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(updated)
                output.flush()
                os.fchmod(fd, stat.S_IMODE(info.st_mode))
                os.fsync(fd)
            latest, latest_info = _snapshot(directory, path.name)
            if (latest != original or _stamp(latest_info) != _stamp(info)
                    or path.resolve(strict=True) != path
                    or not os.path.samestat(os.fstat(directory), path.parent.stat())
                    or _stamp(os.stat(path.name, dir_fd=directory, follow_symlinks=False)) != _stamp(info)):
                raise RuntimeError("回填提交前源文件已变化，请重新回读。")
            if may_write is not None and not may_write():
                raise RuntimeError("运行期限已到，未写入 Markdown 源文件。")
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(directory)

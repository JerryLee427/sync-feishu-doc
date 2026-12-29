"""Plan first imports and reconcile Feishu readbacks."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Iterator
from xml.etree.ElementTree import Element

from . import assets, backfill, compare, edits, lark, source


DEFAULT_BATCH_SIZE = 30
MAX_BATCH_BYTES = 200 * 1024
STATE_FILE = "state.json"
UPDATE_FILE = "update.json"


@dataclass(frozen=True)
class Batch:
    indices: tuple[int, ...]
    xml: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.xml.encode("utf-8")).hexdigest()


def _write_json(path: Path, data: dict) -> None:
    """Publish a complete local record before moving on to the next network call."""
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", delete=False,
    ) as output:
        temp = Path(output.name)
        try:
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
            os.replace(temp, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def _workspace(path: Path) -> Iterator[Path]:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("请使用仅自己可访问的专用目录。新目录将自动创建。")
    path = path.resolve()
    fd = os.open(path / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("工作目录的锁路径须是普通文件。")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("此工作目录已被另一条同步命令使用。") from None
        yield path
    finally:
        os.close(fd)


def prepare(path: Path, out: Path) -> dict:
    with _workspace(out) as folder:
        if any(entry.name != ".lock" for entry in folder.iterdir()):
            raise ValueError("导出目录须为空，已有文件不会被覆盖。")
        with tempfile.TemporaryDirectory(dir=folder) as staged:
            draft = Path(staged)
            manifest = source.prepare(path.resolve(strict=True), draft)
            _write_json(draft / "manifest.json", manifest)
            for entry in draft.iterdir():
                entry.rename(folder / entry.name)
    return {"status": "prepared", "title": manifest["title"], "warnings": manifest["warnings"]}


def _batches(manifest: dict, size: int) -> list[Batch]:
    if size < 1:
        raise ValueError("批次大小须为正整数。")
    result, indices, fragments, used = [], [], [], 0
    for index, block in enumerate(manifest["blocks"]):
        fragment = block["xml"]
        if not fragment.strip():
            continue
        length = len(fragment.encode("utf-8"))
        if length > MAX_BATCH_BYTES:
            raise ValueError(f"第 {index + 1} 个源块超过单批容量，可先在源文档中拆分。")
        if indices and (len(indices) == size or used + length > MAX_BATCH_BYTES):
            result.append(Batch(tuple(indices), "".join(fragments)))
            indices, fragments, used = [], [], 0
        indices.append(index)
        fragments.append(fragment)
        used += length
    if indices:
        result.append(Batch(tuple(indices), "".join(fragments)))
    if not result:
        raise ValueError("源稿没有可导入的正文。")
    return result


def _identity(path: Path, manifest: dict) -> dict:
    return {"page_id": manifest["page_id"]} if manifest["page_id"] else {"path": str(path)}


def _source_blocks(manifest: dict) -> dict[str, dict]:
    return {
        item["id"]: {
            "hash": item["hash"],
            "markdown": item["markdown"],
            "assets": [{
                key: asset.get(key) for key in ("kind", "source", "alt", "sha256", "source_sha256")
            } for asset in item["assets"]],
        }
        for item in manifest["blocks"]
    }


def _same_assets(old: list[dict], new: list[dict]) -> bool:
    if len(old) != len(new):
        return False
    for before, after in zip(old, new):
        if any(before.get(key) != after.get(key) for key in ("kind", "source", "alt")):
            return False
        # Older snapshots recorded only the pixels used in the actual import.
        key = "source_sha256" if before.get("source_sha256") and after.get("source_sha256") else "sha256"
        if before[key] != after[key]:
            return False
    return True


def _same_source_block(old: dict | None, new: dict | None) -> bool:
    return (
        old is not None and new is not None
        and old["hash"] == new["hash"]
        and old["markdown"] == new["markdown"]
        and _same_assets(old["assets"], new["assets"])
    )


def _source_changes(previous: dict, latest: dict) -> dict:
    old, new = _source_blocks(previous), _source_blocks(latest)
    changes = {
        "blocks": [
            {"id": block_id, "before": old.get(block_id), "after": new.get(block_id)}
            for block_id in dict.fromkeys([*old, *new])
            if not _same_source_block(old.get(block_id), new.get(block_id))
        ],
    }
    if previous["title"] != latest["title"]:
        changes["title"] = {"before": previous["title"], "after": latest["title"]}
    if list(old) != list(new):
        changes["order"] = {"before": list(old), "after": list(new)}
    return changes if len(changes) > 1 or changes["blocks"] else {}


def _read_state(work: Path) -> dict | None:
    path = work / STATE_FILE
    if path.is_symlink():
        raise ValueError("状态文件须是工作目录内的普通文件。")
    if not path.exists():
        if any(entry.name != ".lock" for entry in work.iterdir()):
            raise ValueError("工作目录含有其他文件，请使用独立的同步目录。")
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(state, dict)
            or state.get("version") != 1
            or not {"target", "source", "manifest", "append", "batch_size",
                    "snapshot", "confirmed", "pending", "batches"} <= state.keys()
            or not isinstance(state["batches"], list) or not state["batches"]
            or not isinstance(state["manifest"], dict) or not isinstance(state["snapshot"], dict)
            or type(state["confirmed"]) is not int
            or not 0 <= state["confirmed"] <= len(state["batches"])
            or (state["pending"] is not None and (
                not isinstance(state["pending"], dict)
                or "sha256" not in state["pending"]
                or state["confirmed"] == len(state["batches"])
            ))
        ):
            raise ValueError
    except (ValueError, OSError):
        raise ValueError("无法读取该目录的同步状态。请保留目录排查，避免重复写入。") from None
    return state


def _readback_content(snapshot: dict) -> list[Element]:
    return compare.document_elements(snapshot)


def _signature(element: Element) -> tuple:
    # Preserve the already committed blocks and their identities, including formatting.
    return (
        element.tag,
        element.attrib,
        element.text or "",
        tuple((_signature(child), child.tail or "") for child in element),
    )


def _resource_refs(snapshot: dict) -> dict:
    return {name: value for name, value in (snapshot.get("reference_map") or {}).items() if name != "comments"}


def _same_document(old: dict, new: dict) -> bool:
    return _resource_refs(old) == _resource_refs(new) and (
        list(map(_signature, _readback_content(old))) == list(map(_signature, _readback_content(new)))
    )


def _title_only_change(old: dict, new: dict) -> bool:
    if new["revision_id"] <= old["revision_id"] or _resource_refs(old) != _resource_refs(new):
        return False
    before, after = _readback_content(old), _readback_content(new)
    original, renamed = before[0], after[0]
    return (
        original.tag == renamed.tag == "title" and bool(original.get("id"))
        and original.attrib == renamed.attrib and not len(original) and not len(renamed)
        and original.text != renamed.text
        and list(map(_signature, before[1:])) == list(map(_signature, after[1:]))
    )


def _body_empty(blocks: list[Element]) -> bool:
    return all(
        block.tag == "p"
        and all(child.tag == "br" for child in block)
        and not "".join(block.itertext()).strip()
        for block in blocks
    )


def _matches(expected: list[Element], actual: list[Element]) -> bool:
    return len(expected) == len(actual) and all(
        compare.same(want, got) for want, got in zip(expected, actual)
    )


def _tail_duplicate(batches: list[Batch], current: dict) -> bool:
    body = _readback_content(current)[1:]
    expected = []
    for batch in batches:
        expected += compare.elements(batch.xml)
        if len(expected) > len(body):
            return False
        if all(compare.possible_duplicate(want, got) for want, got in zip(expected, body[-len(expected):])):
            return True
    return False


def _confirm(state: dict, batch: Batch, actual: dict) -> bool:
    before = state["snapshot"]
    if actual["revision_id"] <= before["revision_id"]:
        return False
    prefix, received = _readback_content(before), _readback_content(actual)
    expected = compare.elements(batch.xml)
    if len(received) == 1 + len(expected) and _body_empty(prefix[1:]):
        # The editor can remove initial empty placeholders when the first text is inserted.
        prefix = prefix[:1]
    if len(received) != len(prefix) + len(expected):
        return False
    if [_signature(block) for block in received[:len(prefix)]] != [_signature(block) for block in prefix]:
        return False
    added = received[len(prefix):]
    ids = [compare.block_id(element) for element in received]
    if not all(ids) or len(ids) != len(set(ids)) or not _matches(expected, added):
        return False
    cursor = 0
    for index in batch.indices:
        block = state["manifest"]["blocks"][index]
        end = cursor + len(compare.elements(block["xml"]))
        block["remote_ids"] = ids[len(prefix) + cursor:len(prefix) + end]
        cursor = end
    state.update(snapshot=actual, confirmed=state["confirmed"] + 1, pending=None)
    return True


def _summary(state: dict, status: str, warnings: list[str]) -> dict:
    title = "".join(_readback_content(state["snapshot"])[0].itertext())
    if title.strip().lower() in {"", "无标题", "untitled"}:
        warnings = [*warnings, "目标飞书文档尚未命名，可在飞书中设置文档标题。"]
    return {
        "status": status,
        "target": state["target"],
        "source_title": state["manifest"]["title"],
        "target_title": title,
        "revision_id": state["snapshot"]["revision_id"],
        "batch_count": len(state["batches"]),
        "confirmed_batches": state["confirmed"],
        "warnings": warnings,
    }


def _check_binding(state: dict, target: str, identity: dict) -> None:
    if state["target"] != target:
        raise ValueError("工作目录已绑定另一份飞书文档。")
    if state["source"] != identity:
        raise ValueError("工作目录已绑定另一份源文档。")


def push(
    path: Path, url: str, work: Path, *, apply: bool = False, append: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict:
    target = lark.canonical_url(url)
    path = path.resolve(strict=True)
    with _workspace(work) as folder:
        state = _read_state(folder)
        if state and state["target"] != target:
            raise ValueError("工作目录已绑定另一份飞书文档。")
        write_state = folder / STATE_FILE
        with tempfile.TemporaryDirectory(prefix="feishu-sync-") as temp:
            draft = Path(temp)
            reuse = state and (apply or not state.get("preview"))
            manifest = source.prepare(path, draft, confirmed=state["manifest"] if reuse else None)
            identity = _identity(path, manifest)
            batches = _batches(manifest, batch_size)
            plan = [{
                "sha256": batch.sha256,
                "source_ids": [manifest["blocks"][index]["id"] for index in batch.indices],
            } for batch in batches]
            warnings = manifest["warnings"].copy()
            if state:
                _check_binding(state, target, identity)
                if state.get("preview") and not apply:
                    # An explicit new preview can establish a fresh guarded version.
                    state = None
            if state:
                if state["batch_size"] != batch_size or state["append"] != append:
                    raise ValueError("请用首次导入的批次大小和追加选项重新执行。")
                if _source_changes(state["manifest"], manifest):
                    if state.get("preview"):
                        raise RuntimeError("源稿自预览后已变更，请先重新预览。")
                    raise RuntimeError("源稿已变更。完成首推后可用 pull 检查双方改动。")
                if (
                    state["confirmed"] < len(state["batches"])
                    and state["batches"] != plan
                ):
                    if state.get("preview"):
                        raise RuntimeError("当前转换结果与预览不同，请先重新预览。")
                    raise RuntimeError("当前转换结果与开始同步时不同。请保留工作记录供核对。")
            current = lark.fetch(target)
            if state is None:
                if not append and not _body_empty(_readback_content(current)[1:]):
                    raise RuntimeError("目标已有正文。选择空白文档，或用 --append 在文末追加。")
                if append and _tail_duplicate(batches, current):
                    raise RuntimeError("飞书文末已有与拟导入批次相同的内容。请核对原同步记录。")
                state = {
                    "version": 1, "target": target, "source": identity, "manifest": manifest,
                    "append": append, "batch_size": batch_size, "snapshot": current, "confirmed": 0,
                    "pending": None, "batches": plan, "preview": True,
                }
            elif state["pending"]:
                pending = state["pending"]
                batch = batches[state["confirmed"]]
                pending_error = "上一批已发起写入，回读无法确认完整落盘。请保留状态和文档供核对。"
                if batch.sha256 != pending["sha256"] or pending.get("revision_id") != state["snapshot"]["revision_id"]:
                    raise RuntimeError(pending_error)
                if _confirm(state, batch, current):
                    warnings.append("回读确认了上一批写入。")
                    if apply:
                        _write_json(write_state, state)
                elif current["revision_id"] == pending["revision_id"] and _same_document(state["snapshot"], current):
                    if apply:
                        raise RuntimeError("上一批仍待核对，请先重新预览，再决定是否写入。")
                    state["pending"] = None
                    _write_json(write_state, state)
                    warnings.append("回读确认飞书仍为该批写入前的版本。核对预览后可另行执行 --apply。")
                else:
                    raise RuntimeError(pending_error)
            elif not _same_document(state["snapshot"], current) or (
                state["confirmed"] < len(state["batches"])
                and current["revision_id"] != state["snapshot"]["revision_id"]
            ):
                if state.get("preview"):
                    raise RuntimeError("飞书文档自预览后已变更，请先重新预览。")
                raise RuntimeError("飞书文档已变更。完成首推后可用 pull 检查双方改动。")
            if state["confirmed"] == len(state["batches"]):
                return _summary(state, "confirmed", warnings)
            if not apply:
                if state.get("preview"):
                    _write_json(write_state, state)
                    assets.stage_visualizations(manifest, draft, folder)
                return _summary(state, "preview", warnings)
            if state.get("preview"):
                _write_json(write_state, state)
            remaining = batches[state["confirmed"]:]
            assets.stage_visualizations({
                "blocks": [manifest["blocks"][index] for batch in remaining for index in batch.indices],
            }, draft, folder)
            state["preview"] = False
            for batch in remaining:
                revision = state["snapshot"]["revision_id"]
                state["pending"] = {"sha256": batch.sha256, "revision_id": revision}
                _write_json(write_state, state)
                error_message = ""
                try:
                    receipt = lark.append(target, revision, batch.xml, draft)
                except RuntimeError as error:
                    error_message = str(error)
                    warnings.append(error_message)
                    receipt = None
                current = lark.fetch(target)
                if (
                    (receipt and current["revision_id"] < receipt["document"]["revision_id"])
                    or not _confirm(state, batch, current)
                ):
                    raise RuntimeError("回读无法确认本批完整落盘，已保留待核对状态。" + error_message)
                _write_json(write_state, state)
            return _summary(state, "confirmed", warnings)


def _aligned_block(block: dict, before: list[Element], after: list[Element]) -> bool:
    """Check that the source now expresses the same edit, preserving structure and imagery."""
    tree_tags = {"table", "tr", "th", "td", "ul", "ol", "li", "p", "img"}

    def topology(nodes):
        return [
            (node.tag, node.get("colspan"), node.get("rowspan"))
            for root in nodes for node in root.iter() if node is root or node.tag in tree_tags
        ]

    if topology(before) != topology(after):
        return False
    old_images = [_signature(node) for root in before for node in root.iter("img")]
    actual_images = [node for root in after for node in root.iter("img")]
    if old_images != list(map(_signature, actual_images)):
        return False
    expected = compare.elements(block["xml"])
    expected_images = [node for root in expected for node in root.iter("img")]
    if len(expected_images) != len(actual_images):
        return False
    for wanted, actual in zip(expected_images, actual_images):
        # The remote image is already bound to the verified original upload.
        # Match that resource while comparing the fresh Markdown around it.
        wanted.attrib.pop("path", None)
        wanted.set("src", actual.get("token", ""))
    return _matches(expected, after)


def _aligned_baseline(state: dict, manifest: dict, latest: dict, local: dict, remote: dict) -> bool:
    if "order" in local or "title" in local or remote.get("outside_changes"):
        return False
    changes = remote["changes"]
    edited = {change["id"] for change in local["blocks"]}
    if not edited or edited != {change["block_id"] for change in changes if change["kind"] == "replace"}:
        return False
    if len(changes) != len(edited) or latest["revision_id"] <= state["snapshot"]["revision_id"]:
        return False
    previous, current = map(_readback_content, (state["snapshot"], latest))
    old_ids, new_ids = [list(map(compare.block_id, nodes)) for nodes in (previous, current)]
    if old_ids != new_ids:
        return False
    old_nodes, new_nodes = dict(zip(old_ids, previous)), dict(zip(new_ids, current))
    pairs = list(zip(state["manifest"]["blocks"], manifest["blocks"]))
    edited_keys = {key for before, _ in pairs if before["id"] in edited for key in before.get("remote_ids", [])}
    if any(_signature(old_nodes[key]) != _signature(new_nodes[key]) for key in old_ids if key not in edited_keys):
        return False
    for old, fresh in pairs:
        keys = old.get("remote_ids", [])
        if old["id"] in edited and (
            not _same_assets(old["assets"], fresh["assets"])
            or not _aligned_block(fresh, [old_nodes[key] for key in keys], [new_nodes[key] for key in keys])
        ):
            return False
    _set_baseline(state, manifest, latest)
    return True


def _set_baseline(state: dict, manifest: dict, latest: dict) -> None:
    for old, fresh in zip(state["manifest"]["blocks"], manifest["blocks"], strict=True):
        fresh["remote_ids"] = old.get("remote_ids", [])
    state.update(manifest=manifest, snapshot=latest)


def _verified_input(folder: Path, path: Path, target: str, *, automatic: bool = False) -> tuple[dict, dict]:
    state = _read_state(folder)
    if state is None or state["pending"] or state["confirmed"] != len(state["batches"]):
        raise RuntimeError("请先完成首推并确认全部批次。")
    if state["target"] != target:
        raise ValueError("工作目录已绑定另一份飞书文档。")
    with tempfile.TemporaryDirectory(prefix="feishu-sync-") as temp:
        manifest = source.prepare(path, Path(temp), confirmed=state["manifest"], allow_render=not automatic)
    _check_binding(state, target, _identity(path, manifest))
    return state, manifest


def _source_sha(manifest: dict) -> str:
    blocks = _source_blocks(manifest)
    for block in blocks.values():
        for asset in block["assets"]:
            if asset.get("source_sha256"):
                del asset["sha256"]
    data = json.dumps([manifest["title"], list(blocks.items())], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _read_update(folder: Path, state: dict) -> dict | None:
    path = folder / UPDATE_FILE
    if path.is_symlink():
        raise ValueError("局部更新记录须是工作目录内的普通文件。")
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(record, dict)
            or record.get("status") not in {"preview", "pending", "confirmed"}
            or record.get("target") != state["target"]
            or record.get("source") != state["source"]
            or not isinstance(record.get("plan"), list)
            or not record["plan"]
            or any(
                not isinstance(item, dict)
                or not all(isinstance(item.get(key), str) for key in ("block_id", "source_id", "before", "after"))
                for item in record["plan"]
            )
            or type(record.get("revision_id")) is not int
            or not isinstance(record.get("source_sha256"), str)
        ):
            raise ValueError
    except (OSError, ValueError):
        raise ValueError("无法读取此文档的局部更新记录，请保留文件核对。") from None
    return record


def _pending_update(record: dict | None, state: dict) -> bool:
    return bool(
        record and record["status"] == "pending" and record["revision_id"] >= state["snapshot"]["revision_id"]
    )


def _expected_update(snapshot: dict, plan: list[dict]) -> list[Element]:
    blocks = _readback_content(snapshot)
    pending = {item["block_id"]: item for item in plan}
    if len(pending) != len(plan):
        raise ValueError("局部更新计划包含重复的飞书块 ID。")
    used = set()
    for root in blocks:
        for node in root.iter():
            block_id = node.get("id")
            if block_id in pending:
                edit = pending[block_id]
                if block_id in used or node.tag == "title" or len(node) or node.text != edit["before"]:
                    raise ValueError("飞书局部更新的块 ID 或原文无法核对。")
                node.text = edit["after"]
                used.add(block_id)
    if used != pending.keys():
        raise ValueError("飞书读回内容缺少局部更新计划指定的块。")
    return blocks


def _confirm_update(state: dict, record: dict, manifest: dict, latest: dict) -> bool:
    if latest["revision_id"] <= record["revision_id"] or _source_sha(manifest) != record["source_sha256"]:
        return False
    expected = _expected_update(state["snapshot"], record["plan"])
    if list(map(_signature, expected)) != list(map(_signature, _readback_content(latest))):
        return False
    _set_baseline(state, manifest, latest)
    record.update(status="confirmed", confirmed_revision_id=latest["revision_id"])
    return True


def update(
    path: Path, url: str, work: Path, *, apply: bool = False, automatic: bool = False,
    preview_token: str | None = None, may_write: Callable[[], bool] | None = None,
) -> dict:
    """Plan or apply an in-place edit to already verified Feishu blocks."""
    target, path = lark.canonical_url(url), path.resolve(strict=True)
    guidance = "局部更新尚未得到完整回读确认，请使用 pull 核对。"
    with _workspace(work) as folder:
        state, manifest = _verified_input(folder, path, target, automatic=automatic)
        record = _read_update(folder, state)
        pending = _pending_update(record, state)
        if pending and automatic:
            raise RuntimeError(guidance + "待核对请求需要手动处理。")
        if pending and apply:
            raise RuntimeError(guidance + "确认仍是原版本后，可重新预览。")
        current = lark.fetch(target)
        warnings = manifest["warnings"].copy()
        report = {"target": target, "revision_id": current["revision_id"],
                  "changes": 0, "report": str(folder / UPDATE_FILE), "warnings": warnings}
        if pending and _confirm_update(state, record, manifest, current):
            _write_json(folder / STATE_FILE, state)
            _write_json(folder / UPDATE_FILE, record)
            return dict(report, status="confirmed", changes=len(record["plan"]))
        base = state["snapshot"]
        same_base = _same_document(base, current)
        fingerprint = _source_sha(manifest)
        if pending and (
            not same_base or current["revision_id"] != record["revision_id"]
            or fingerprint != record["source_sha256"]
        ):
            raise RuntimeError(guidance)
        if current["revision_id"] < base["revision_id"] or not same_base:
            raise RuntimeError("飞书正文已偏离已确认的基线，请先使用 pull 核对。")
        local = _source_changes(state["manifest"], manifest)
        if not local:
            if pending:
                raise RuntimeError(guidance)
            return dict(report, status="unchanged", report=None)
        if "order" in local or "title" in local or any(
            not _same_assets(change["before"]["assets"], change["after"]["assets"]) for change in local["blocks"]
        ):
            raise ValueError("局部更新仅支持原有正文的局部文本，标题名称、块顺序和图片须保持一致。")
        if automatic:
            changed = {change["id"] for change in local["blocks"]}
            if any(
                block["id"] in changed and block.get("warnings")
                for snapshot in (state["manifest"], manifest) for block in snapshot["blocks"]
            ):
                raise ValueError("待修改的源块存在格式降级，请手动核对。")
        plan = edits.plan(base, state["manifest"], manifest)
        if not plan:
            raise ValueError("没有可以安全执行的局部文本更新。")
        _expected_update(base, plan)
        preview = {
            "status": "preview", "target": target, "source": state["source"],
            "revision_id": current["revision_id"], "source_sha256": fingerprint, "plan": plan,
        }
        token = None
        if automatic:
            preview["automatic"] = True
            canonical_preview = json.dumps(preview, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            token = hashlib.sha256(canonical_preview.encode("utf-8")).hexdigest()
        if not apply:
            if pending:
                previous = {key: value for key, value in record.items() if key != "automatic"}
                if previous != dict(preview, status="pending"):
                    raise RuntimeError(guidance)
                warnings.append("回读确认飞书仍为原版本，已恢复相同预览。核对后可另行执行 --apply。")
            _write_json(folder / UPDATE_FILE, preview)
            if automatic:
                report["preview_token"] = token
            return dict(report, status="preview", changes=len(plan))
        if record != preview or (automatic and preview_token != token):
            raise RuntimeError("局部更新需要有效预览，源稿或飞书版本变动后请重新预览。")
        replacements = {item["block_id"]: item["after"] for item in plan}
        expired = "本轮写入时限已到，局部更新请求未发出。"
        if may_write is not None and not may_write():
            raise RuntimeError(expired)
        record = dict(preview, status="pending")
        _write_json(folder / UPDATE_FILE, record)
        if may_write is not None and not may_write():
            _write_json(folder / UPDATE_FILE, preview)
            raise RuntimeError(expired)
        try:
            receipt = lark.update_text(target, current["revision_id"], replacements)
        except RuntimeError as error:
            receipt = None
            warnings.append(str(error))
        try:
            latest = lark.fetch(target)
        except RuntimeError as error:
            raise RuntimeError(guidance) from error
        if (receipt is not None and latest["revision_id"] < receipt) or not _confirm_update(
            state, record, manifest, latest
        ):
            raise RuntimeError(guidance)
        _write_json(folder / STATE_FILE, state)
        _write_json(folder / UPDATE_FILE, record)
        return dict(report, status="confirmed", revision_id=latest["revision_id"], changes=len(plan))


def pull(path: Path, url: str, work: Path, *, automatic: bool = False) -> dict:
    target = lark.canonical_url(url)
    path = path.resolve(strict=True)
    with _workspace(work) as folder:
        state, manifest = _verified_input(folder, path, target, automatic=automatic)
        latest = lark.fetch(target)
        source_changes = _source_changes(state["manifest"], manifest)
        remote_changed = not _same_document(state["snapshot"], latest)
        remote = compare.diff(state["snapshot"], latest, state["manifest"]["blocks"])
        record = _read_update(folder, state)
        pending = _pending_update(record, state)
        renamed = False
        if pending:
            advanced = _confirm_update(state, record, manifest, latest)
            if not advanced:
                remote["warnings"].append("上次局部更新仍待确认，请保留同步记录和远端内容供核对。")
        else:
            renamed = remote_changed and _title_only_change(state["snapshot"], latest)
            if renamed:
                state["snapshot"] = latest
            advanced = renamed or bool(source_changes and remote_changed and _aligned_baseline(
                state, manifest, latest, source_changes, remote
            ))
        if advanced:
            _write_json(folder / STATE_FILE, state)
            if pending:
                _write_json(folder / UPDATE_FILE, record)
            remote_changed = False
            if not renamed:
                source_changes = {}
            warnings = ["已在本地确认飞书的新文档名。"] if renamed else []
            remote = {"changes": [], "warnings": warnings, "outside_changes": []}
        if remote_changed:
            status = "conflict" if source_changes else "remote_changed"
        else:
            status = "source_changed" if source_changes else "unchanged"
        pending_update = pending and not advanced
        backfill_plan = []
        if status == "remote_changed" and not (
            pending_update or remote["outside_changes"] or remote["warnings"]
        ):
            backfill_plan = backfill.plan(state, latest, remote)
        report = {
            "status": status, "target": target,
            "source": state["source"],
            "base_revision_id": state["snapshot"]["revision_id"],
            "revision_id": latest["revision_id"],
            "baseline_advanced": advanced,
            "pending_update": pending_update,
            "backfill_plan": backfill_plan,
            "source_changes": source_changes,
            "source_version": manifest["source_version"],
            "latest_document": latest,
            **remote,
        }
        _write_json(folder / "changes.json", report)
        return report

"""Plan block-specific plain-text edits for a previously confirmed import."""

from collections import Counter
from xml.etree import ElementTree as ET

from . import compare


_PLAIN = {"p", *(f"h{level}" for level in range(1, 7))}


def _anchors(snapshot, blocks):
    roots = compare.document_elements(snapshot)
    ids = [key for root in roots for node in root.iter() if (key := node.get("id"))]
    if len(ids) != len(set(ids)):
        raise ValueError("飞书回读包含重复块 ID。")
    positions = {compare.block_id(root): index for index, root in enumerate(roots)}
    wanted = [key for block in blocks for key in block.get("remote_ids", [])]
    if any(not key or key not in positions for key in wanted):
        raise ValueError("已同步块的 ID 无法定位到飞书回读。")
    indices = [positions[key] for key in wanted]
    if any(left >= right for left, right in zip(indices, indices[1:])):
        raise ValueError("已同步块的 ID 重复，或顺序与飞书回读不同。")
    return {key: roots[positions[key]] for key in wanted}


def _paragraphs(before, remote):
    """Map editable source nodes to the corresponding actual paragraphs."""
    if before.tag in _PLAIN:
        return {before: remote}
    if before.tag != "table":
        return {}
    anchors = {}
    for (_, old_row), (_, actual_row) in zip(compare._rows(before), compare._rows(remote)):
        for old_cell, actual_cell in zip(old_row, actual_row):
            if (len(old_cell) == len(actual_cell) == 1
                    and old_cell[0].tag == actual_cell[0].tag == "p"):
                anchors[old_cell[0]] = actual_cell[0]
    return anchors


def _reject_reorder(previous, fresh, movable_tags=("tr",)):
    if len(previous) < 2:
        return
    old = list(map(ET.tostring, previous))
    new = list(map(ET.tostring, fresh))
    if old == new:
        return
    old_count, new_count = Counter(old), Counter(new)
    # A recognizable element moved, even if a different element was edited too.
    moved = any(
        node.tag in movable_tags and old_count[key] == new_count[key] == 1 and key != new[index]
        for index, (node, key) in enumerate(zip(previous, old))
    )
    if moved or old_count == new_count:
        raise ValueError("发现块、表格内容或行内元素重排。")


def _reject_source_reorder(blocks, new_blocks, changed):
    # A Markdown source ID tracks its lines. It remains unchanged when two
    # equal-height blocks swap places.
    replaced = [(old["xml"], new["xml"]) for old, new in changed if old["xml"] != new["xml"]]
    if len(replaced) < 2:
        return
    original, current = zip(*replaced)
    old_count = Counter(block["xml"] for block in blocks)
    new_count = Counter(block["xml"] for block in new_blocks)
    if (Counter(original) == Counter(current)
            or any(key and old_count[key] == new_count[key] == 1 for key in original)):
        raise ValueError("发现顶层源块内容跨位置重排。")


def _text_edits(before, after, paragraphs, source_id):
    if (before.tag != after.tag or before.attrib != after.attrib
            or len(before) != len(after) or before.tail != after.tail):
        raise ValueError("发现结构增删或格式变化，只能增量更新对应块的纯文本。")
    if before.text != after.text:
        remote = paragraphs.get(before)
        if remote is None or len(before) or len(remote):
            raise ValueError("发现富文本或非段落内容变化，只能增量更新纯文本。")
        if not (before.text or "").strip() or not (after.text or "").strip():
            raise ValueError("纯文本增量更新要求原值和新值均非空。")
        if not remote.get("id") or remote.text != before.text:
            raise ValueError("飞书段落 ID 或旧文本与已同步源稿不匹配。")
        yield {"block_id": remote.get("id"), "source_id": source_id,
               "before": before.text, "after": after.text}
    _reject_reorder(before, after)
    for old_child, new_child in zip(before, after):
        yield from _text_edits(old_child, new_child, paragraphs, source_id)


def plan(snapshot: dict, previous: dict, fresh: dict) -> list[dict]:
    """Return ordered edits by exact Feishu block ID, or reject the entire plan."""
    blocks, new_blocks = previous["blocks"], fresh["blocks"]
    source_ids = [block["id"] for block in blocks]
    if source_ids != [block["id"] for block in new_blocks] or len(set(source_ids)) != len(source_ids):
        raise ValueError("源块 ID 重复、增删或重排。")
    changed = [(block, new) for block, new in zip(blocks, new_blocks)
               if any(block[key] != new[key] for key in ("hash", "markdown"))]
    if not changed:
        return []

    _reject_source_reorder(blocks, new_blocks, changed)
    roots = _anchors(snapshot, blocks)
    edits = []
    for block, new in changed:
        before, after = compare.elements(block["xml"]), compare.elements(new["xml"])
        ids = block.get("remote_ids", [])
        if not ids or len(ids) != len(before):
            raise ValueError("有变动的源块缺少完整的飞书块 ID。")
        if len(after) != len(before):
            raise ValueError("发现块增删，只能增量更新对应块的纯文本。")
        _reject_reorder(before, after, _PLAIN)
        start = len(edits)
        for old_node, new_node, key in zip(before, after, ids):
            remote = roots[key]
            if not compare.same(old_node, remote):
                raise ValueError("飞书块 ID 对应的内容或结构与已同步源稿不匹配。")
            targets = _paragraphs(old_node, remote)
            edits.extend(_text_edits(old_node, new_node, targets, block["id"]))
        if len(edits) == start:
            raise ValueError("有变动的源块没有可同步的飞书纯文本变化。")
    return edits

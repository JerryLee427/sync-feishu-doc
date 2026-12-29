"""Plan lossless Markdown replacements from a verified Feishu revision."""

import re
from collections import Counter

from . import compare
from .source import _parse


_PLAIN = {"p", *(f"h{level}" for level in range(1, 7))}
_MARKUP = re.compile(r"[\x00-\x1f\x7f`*_$~\[\]<>\\|]")
_PIPE = re.compile(r"(?<!\\)\|")


def _xml(node):
    return (node.tag, node.attrib, node.text, node.tail, tuple(map(_xml, node)))


def _syntax(node, replacement=None):
    content = replacement[1] if replacement and any(node is key for key in replacement[0]) else node.content
    return (node.type, node.tag, node.attrs, content,
            tuple(_syntax(child, replacement) for child in node.children))


def _single_node(markdown):
    tree = _parse(markdown)
    if len(tree.children) != 1:
        raise ValueError
    return tree[0]


def _inline_replacement(node, before, after):
    if (not before or not after or before == after or after.strip() != after or _MARKUP.search(after)
            or len(node.children) != 1 or node[0].type != "inline"):
        raise ValueError
    inline = node[0]
    if (inline.content != before or len(inline.children) != 1
            or inline[0].type != "text" or inline[0].content != before):
        raise ValueError
    return (inline, inline[0]), after


def _literal_replace(markdown, start, length, after):
    return markdown[:start] + after + markdown[start + length:]


def _paragraph(source, before, after, parsed, markdown):
    if (before.tag not in _PLAIN or len(before) or len(after)
            or source.text != before.text or parsed.tag != before.tag or not before.text
            or markdown.count(before.text) != 1):
        raise ValueError
    change = _inline_replacement(parsed, before.text, after.text)
    patched = _literal_replace(markdown, markdown.index(before.text), len(before.text), after.text)
    return before, after, patched, change


def _table(source, before, after, parsed, markdown):
    """Locate one ordinary cell by its row and column, leaving all other bytes alone."""
    if parsed.tag != "table" or after.tag != "table":
        raise ValueError
    found = []
    for row, (expected, current, latest) in enumerate(zip(
        compare._rows(source), compare._rows(before), compare._rows(after), strict=True
    )):
        for col, (source_cell, old_cell, new_cell) in enumerate(zip(
            expected[1], current[1], latest[1], strict=True
        )):
            if _xml(old_cell) == _xml(new_cell):
                continue
            if (len(source_cell) != 1 or len(old_cell) != 1 or len(new_cell) != 1
                    or any(cell[0].tag != "p" or len(cell[0]) for cell in (source_cell, old_cell, new_cell))
                    or not old_cell[0].get("id") or source_cell[0].text != old_cell[0].text):
                raise ValueError
            found.append((row, col, old_cell[0], new_cell[0]))
    if len(found) != 1:
        raise ValueError
    row_number, col, old, new = found[0]
    row = [node for node in parsed.walk() if node.type == "tr"][row_number]
    change = _inline_replacement(row[col], old.text, new.text)
    lines = markdown.splitlines(keepends=True)
    start_line, end_line = row.map
    if end_line - start_line != 1:
        raise ValueError
    line = lines[start_line]
    pipes = [match.start() for match in _PIPE.finditer(line)]
    if (len(pipes) != len(row.children) + 1
            or line[:pipes[0]].strip() or line[pipes[-1] + 1:].strip()):
        raise ValueError
    begin, end = pipes[col] + 1, pipes[col + 1]
    cell = line[begin:end]
    if cell.strip(" \t") != old.text:
        raise ValueError
    offset = sum(map(len, lines[:start_line])) + begin + len(cell) - len(cell.lstrip(" \t"))
    patched = _literal_replace(markdown, offset, len(old.text), new.text)
    return old, new, patched, change


def _targets(before, after):
    indexed = {compare.block_id(node): (node, new) for node, new in zip(before, after, strict=True)}
    for nodes in (before, after):
        ids = [key for root in nodes for node in root.iter() if (key := node.get("id"))]
        if len(ids) != len(set(ids)):
            raise ValueError
    if not all(indexed) or len(indexed) != len(before):
        raise ValueError
    return indexed


def _reject_moved_text(before, after, changed):
    if len(changed) < 2:
        return
    old = Counter((node.tag, node.text) for node in before if node.tag in _PLAIN)
    new = Counter((node.tag, node.text) for node in after if node.tag in _PLAIN)
    if (Counter(was for was, _ in changed) == Counter(now for _, now in changed)
            or any(old[was] == new[was] == 1 for was, _ in changed)):
        raise ValueError


def _plan(state, latest, remote):
    base = state["snapshot"]
    if (remote.get("warnings") or remote.get("outside_changes") or remote.get("source_changes")
            or state.get("pending") or remote.get("status") not in {None, "remote_changed"}
            or not base.get("document_id") or base["document_id"] != latest.get("document_id")
            or base["revision_id"] >= latest["revision_id"]
            or (base.get("reference_map") or {}) != (latest.get("reference_map") or {})
            or any(marker in doc["content"] for marker in ("<!--", "<?") for doc in (base, latest))):
        return []
    by_source = {change["block_id"]: change for change in remote["changes"] if change["kind"] == "replace"}
    if not by_source or len(by_source) != len(remote["changes"]):
        return []

    before, after = map(compare.document_elements, (base, latest))
    indexed = _targets(before, after)
    patches, changed_texts, edits = [], [], []
    blocks = state["manifest"]["blocks"]
    if len({block["id"] for block in blocks}) != len(blocks):
        return []
    mapped = [key for block in blocks for key in block.get("remote_ids", [])]
    mapped_set = set(mapped)
    if [key for key in indexed if key in mapped_set] != mapped:
        return []
    for block in blocks:
        key, markdown = block["id"], block["markdown"]
        if key not in by_source:
            continue
        change = by_source.pop(key)
        ids = block["remote_ids"]
        if (block.get("warnings") or block.get("assets") or len(ids) != 1
                or not block.get("hash") or block["hash"] != change["expected_hash"]
                or markdown != change["old_markdown"] or ids != change["remote_ids"]):
            return []
        original, = compare.elements(block["xml"])
        old_remote, new_remote = indexed[ids[0]]
        if not compare.same(original, old_remote):
            return []
        tree = _single_node(markdown)
        replace = _table if original.tag == "table" else _paragraph
        old, new, patched, change = replace(original, old_remote, new_remote, tree, markdown)
        if _syntax(tree, change) != _syntax(_single_node(patched)):
            return []
        if old is old_remote:
            changed_texts.append(((old.tag, old.text), (new.tag, new.text)))
        edits.append((old, new.text))
        patches.append({"block_id": key, "expected_hash": block["hash"], "old": markdown, "new": patched})

    if by_source:
        return []
    _reject_moved_text(before, after, changed_texts)
    for node, text in edits:
        node.text = text
    return patches if list(map(_xml, before)) == list(map(_xml, after)) else []


def plan(state: dict, latest: dict, remote: dict) -> list[dict]:
    """Return a complete guarded replacement plan or leave the revision for review."""
    try:
        return _plan(state, latest, remote)
    except (IndexError, KeyError, RecursionError, TypeError, ValueError):
        return []

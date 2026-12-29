"""Compare Feishu DocxXML and propose reviewable edits to the source Markdown."""

import re
from itertools import groupby
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET


_HEADINGS = {f"h{level}" for level in range(1, 10)}
_MARKS = {"strong": "b", "b": "b", "em": "em", "i": "em", "del": "del",
          "s": "del", "strike": "del", "u": "u", "code": "code"}
_INLINE = set(_MARKS) | {"a", "span", "br", "latex"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]+\Z")
_HASHED_IMAGE = re.compile(r"[a-f0-9]{64}\.[a-z0-9]+\Z")
_BREAK = (("br", ""),)


def elements(xml: str) -> list[ET.Element]:
    """Parse a complete rootless DocxXML fragment, including an empty fragment."""
    if not isinstance(xml, str):
        raise ValueError("DocxXML 必须是文本")
    try:
        root = ET.fromstring("<fragment>" + xml + "</fragment>")
    except ET.ParseError as error:
        raise ValueError(f"DocxXML 不完整或格式无效（{error}）") from error
    if (root.text or "").strip() or any((node.tail or "").strip() for node in root):
        raise ValueError("DocxXML 顶层含有未归入文档块的文本")
    return list(root)


def _resource(node: ET.Element) -> str:
    for name in ("token", "file-token", "src"):
        value = node.get(name, "")
        if isinstance(value, str) and _TOKEN.fullmatch(value):
            return value
    return ""


def document_elements(document: dict) -> list[ET.Element]:
    """Resolve temporary image references from the same fetch response."""
    roots = elements(document["content"])
    images = (document.get("reference_map") or {}).get("img") or {}
    for root in roots:
        for image in root.iter("img"):
            reference = images.get(image.get("ref"), {})
            image_token = _resource(image)
            if isinstance(reference, dict):
                reference_token = _resource(ET.Element("img", reference))
                filename = reference.get("name")
                # An image name can only testify about the resource in that same reference.
                if (not image.get("name") and isinstance(filename, str)
                        and (not image_token or not reference_token or image_token == reference_token)):
                    image.set("name", filename)
                image_token = image_token or reference_token
            if image_token:
                image.set("token", image_token)
    return roots


def _inline_runs(node: ET.Element) -> tuple:
    """Keep text, links and style across any UI-specific inline segmentation."""
    pieces, space = [], False
    for marks, text in _segments(node):
        if marks == _BREAK:
            pieces.append((marks, "\n"))
            space = False
            continue
        literal = any(mark in {"code", "latex"} for mark, _ in marks)
        for part in [text] if literal else re.findall(r"\s+|\S+", text):
            if not literal and part.isspace():
                space = bool(pieces and pieces[-1][0] != _BREAK)
            else:
                if space:
                    pieces.append(((), " "))
                pieces.append((marks, part))
                space = False
    if pieces == [(_BREAK, "\n")]:
        return ()
    return tuple((marks, "".join(text for _, text in items))
                 for marks, items in groupby(pieces, key=lambda piece: piece[0]))


def _segments(node, marks=()):
    if node.text:
        yield marks, node.text
    for child in node:
        tag = child.tag
        if tag == "br":
            yield _BREAK, "\n"
        elif tag in _INLINE:
            value = (child.get("href", "") if tag == "a" else
                     _attrs(child, "text-color", "background-color") if tag == "span" else "")
            mark = (_MARKS.get(tag, tag), value)
            yield from _segments(child, marks if tag == "span" and not value
                                 else tuple(sorted({*marks, mark})))
        else:
            yield (("block", ""),), repr(_signature(child))
        if child.tail:
            yield marks, child.tail


def _attrs(node, *names):
    return tuple((key, node.get(key)) for key in names if node.get(key))


def _children(node):
    """Allow an implicit paragraph in list items and table cells."""
    paragraph = ET.Element("p")
    paragraph.text = node.text
    output = []
    for child in node:
        if child.tag in _INLINE:
            paragraph.append(child)
        else:
            if _inline_runs(paragraph):
                output.append(paragraph)
            output.append(child)
            paragraph = ET.Element("p")
            paragraph.text = child.tail
    if _inline_runs(paragraph):
        output.append(paragraph)
    return output or [ET.Element("p")]


def _rows(table):
    rows = []
    for child in table:
        if child.tag == "colgroup":
            continue
        if child.tag == "tr":
            rows.append((any(cell.tag == "th" for cell in child), child))
        elif child.tag in {"thead", "tbody", "tfoot"}:
            for row in child:
                if row.tag != "tr":
                    raise ValueError("表格分组包含无法识别的行")
                rows.append((child.tag == "thead" or any(cell.tag == "th" for cell in row), row))
        else:
            raise ValueError("表格包含无法识别的结构")
    if any(not len(row) or any(cell.tag not in {"th", "td"} for cell in row)
           for _, row in rows):
        raise ValueError("表格包含无法识别的单元格")
    return rows


def _signature(node: ET.Element, *, initial_upload=False) -> tuple:
    def sub(child):
        return _signature(child, initial_upload=initial_upload)

    tag = node.tag
    if tag in {"p", "title", "checkbox"} or tag in _HEADINGS:
        attrs = _attrs(node, "align", "done", "seq")
        attrs = tuple(pair for pair in attrs if pair != ("align", "left"))
        return tag, attrs, _inline_runs(node)
    if tag == "table":
        return tag, tuple(
            (header, tuple((int(cell.get("colspan", "1")), int(cell.get("rowspan", "1")),
                            tuple(sub(child) for child in _children(cell))) for cell in row))
            for header, row in _rows(node))
    if tag in {"li", "blockquote"}:
        return tag, tuple(sub(child) for child in _children(node))
    if tag in {"ol", "ul"}:
        seq = node.get("seq") or node.get("start") or "1"
        return tag, "1" if seq == "auto" else seq, tuple(map(sub, node))
    if tag == "pre":
        language = node.get("lang", "")
        if language in {"text", "plain", "plaintext"}:
            language = ""
        return tag, language, (node.get("caption") or ""), "".join(node.itertext()).removesuffix("\n")
    if tag == "img":
        asset = _resource(node)
        if initial_upload and (asset or node.get("path", "").startswith("@./assets/")):
            asset = "uploaded"
        caption = node.get("caption") or node.findtext("caption", "")
        dimensions = () if initial_upload else _attrs(node, "width", "height", "align")
        return tag, asset, caption.strip(), dimensions
    if tag == "hr":
        return (tag,)
    return tag, tuple(sorted((key, val) for key, val in node.attrib.items() if key != "id")), (
        node.text or "").strip(), tuple((sub(child), (child.tail or "").strip()) for child in node)


def same(expected: ET.Element, actual: ET.Element) -> bool:
    """Check visible structure and that expected local images became remote resources."""
    return _same(expected, actual, allow_missing_image_name=False)


def possible_duplicate(expected: ET.Element, actual: ET.Element) -> bool:
    """Consider an otherwise matching tail without image names a possible duplicate."""
    return _same(expected, actual, allow_missing_image_name=True)


def _same(expected, actual, *, allow_missing_image_name):
    wanted_images, actual_images = list(expected.iter("img")), list(actual.iter("img"))
    if len(wanted_images) != len(actual_images):
        return False
    for wanted, image in zip(wanted_images, actual_images):
        filename = wanted.get("path", "").rsplit("/", 1)[-1]
        uploaded_name = image.get("name", "")
        if not _resource(image):
            return False
        if (_HASHED_IMAGE.fullmatch(filename) and uploaded_name != filename
                and not (allow_missing_image_name and not uploaded_name)):
            return False
    return _signature(expected, initial_upload=True) == _signature(actual, initial_upload=True)


def _text(value: str) -> str:
    # Escape literal Markdown punctuation, including line-start headings and lists.
    value = re.sub(r"([\\`*_{}\[\]<>&~])", r"\\\1", value)
    return re.sub(r"(?m)^([ \t]*)([#=+\-]|\d+[.)])", lambda match:
                  match[1] + (re.sub(r"([.)])$", r"\\\1", match[2])
                              if match[2][0].isdigit() else "\\" + match[2]), value)


def _code(text: str) -> str:
    count = max((len(ticks) for ticks in re.findall(r"`+", text)), default=0)
    delimiter = "`" * (count + 1)
    padding = " " if text.startswith((" ", "`")) or text.endswith((" ", "`")) else ""
    return f"{delimiter}{padding}{text}{padding}{delimiter}"


def _link(text: str, destination: str) -> str:
    url = urlsplit(destination)
    if (url.scheme not in {"https", "http", "mailto"}
            or (url.scheme in {"https", "http"} and (not url.hostname or url.username is not None))
            or re.search(r"[<>\\\x00-\x20]", destination)):
        raise ValueError("包含无法安全转回 Pages 的链接")
    return f"[{text}](<{destination}>)"


def _inline_markdown(node: ET.Element) -> str:
    # Reconstruct the inline tree so Markdown delimiters remain paired across nested styles.
    text = _text(node.text or "")
    for child in node:
        tag = child.tag
        if tag == "br":
            part = "  \n"
        elif tag == "code":
            if len(child) or "\n" in (child.text or ""):
                raise ValueError("包含多行或嵌套行内代码")
            part = _code(child.text or "")
        elif tag in _MARKS or tag in {"a", "span"}:
            part = _inline_markdown(child)
            if tag == "a":
                part = _link(part, child.get("href", ""))
            elif tag == "span":
                if _attrs(child, "text-color", "background-color"):
                    raise ValueError("包含无法原样转回 Pages 的文字颜色")
            else:
                part = _wrap_markdown(part, _MARKS[tag])
        else:
            raise ValueError(f"包含需要人工检查的行内格式 <{tag}>")
        text += part + _text(child.tail or "")
    return text


def _wrap_markdown(text, mark):
    if mark == "u":
        return f"<u>{text}</u>"
    stripped = text.strip()
    if not stripped:
        return text
    delim = {"b": "**", "em": "*", "del": "~~"}[mark]
    offset = len(text) - len(text.lstrip())
    return f"{text[:offset]}{delim}{stripped}{delim}{text[offset + len(stripped):]}"


def _markdown(node: ET.Element) -> str:
    tag = node.tag
    if node.get("align") not in {None, "", "left"} or tag in _HEADINGS and node.get("seq"):
        raise ValueError("包含需要人工检查的对齐方式或标题编号")
    if tag in _HEADINGS and int(tag[1:]) <= 6:
        return "#" * int(tag[1:]) + " " + _inline_markdown(node)
    if tag in {"p", "title"}:
        return _inline_markdown(node)
    if tag == "hr":
        return "---"
    if tag == "table":
        return _table_markdown(node)
    raise ValueError(f"包含需要人工检查的块 <{tag}>")


def _table_markdown(table):
    rows = _rows(table)
    if not rows or not rows[0][0] or any(header for header, _ in rows[1:]):
        raise ValueError("表格需要一个首行表头才能转成 Pages Markdown")
    width = len(rows[0][1])
    alignments = [set() for _ in range(width)]
    converted = []
    for _, row in rows:
        values = []
        if len(row) != width:
            raise ValueError("表格含有不同数量的单元格")
        for column, cell in enumerate(row):
            if not all(cell.get(key) in {None, "", "1"} for key in ("colspan", "rowspan")):
                raise ValueError("合并单元格需要人工检查")
            paragraphs = _children(cell)
            if any(child.tag != "p" for child in paragraphs):
                raise ValueError("复杂表格单元格需要人工检查")
            for child in [cell, *paragraphs]:
                if align := child.get("align") or child.get("text-align"):
                    alignments[column].add(align)
            parts = (_inline_markdown(child).strip().replace("  \n", "<br>").replace("\n", " ")
                     for child in paragraphs)
            values.append("<br>".join(parts).replace("|", r"\|"))
        converted.append("| " + " | ".join(values) + " |")
    markers = {frozenset(): "---", frozenset({"left"}): ":---",
               frozenset({"center"}): ":---:", frozenset({"right"}): "---:"}
    try:
        separators = [markers[frozenset(column)] for column in alignments]
    except KeyError as error:
        raise ValueError("表格各列的对齐方式需要人工核对") from error
    converted.insert(1, "| " + " | ".join(separators) + " |")
    return "\n".join(converted)


def block_id(node: ET.Element) -> str | None:
    """Get the block ID or anchor a grouped list at its first list item."""
    if node.tag in {"ol", "ul"} and len(node) and node[0].tag == "li":
        return node.get("id") or node[0].get("id")
    return node.get("id")


def _index(nodes):
    result = {}
    for node in nodes:
        key = block_id(node)
        if not key or key in result:
            raise ValueError("飞书回读缺少唯一的顶层块 ID")
        result[key] = node
    return result


def _proposed_markdown(block, previous, current):
    # A whole-block reconstruction cannot recover formatting flattened during import.
    if any(not note.startswith("Interactive visualization flattened to PNG (")
           for note in block.get("warnings", [])):
        raise ValueError("源块转换时有内容降级。请在现有源块中按飞书改动局部编辑，保留原链接和格式。")
    images = iter(block.get("assets") or [])
    output = []
    for before, after in zip(previous, current):
        if before.tag == "img" or after.tag == "img":
            image = next(images, {})
            original = image.get("markdown")
            if not original or not _resource(before) or _signature(before) != _signature(after):
                raise ValueError("图片发生变化或缺少原始引用，请核对原文件")
            output.append(original)
        else:
            output.append(_markdown(after))
    markdown = "\n\n".join(output)
    if not markdown.strip():
        raise ValueError("对应飞书内容已清空，请核对是否保留源块。")
    return markdown


def _summary(node):
    visible = " ".join(" ".join(node.itertext()).split())
    if node.tag == "img":
        visible = node.get("caption") or node.findtext("caption", "")
    return {"id": block_id(node), "tag": node.tag, "text": visible[:200]}


def _outside_changes(before, after):
    changes = []
    for key in dict.fromkeys([*before, *after]):
        previous, current = before.get(key), after.get(key)
        if previous is None or current is None or _signature(previous) != _signature(current):
            changes.append({"before": None if previous is None else _summary(previous),
                            "after": None if current is None else _summary(current)})
    if [key for key in before if key in after] != [key for key in after if key in before]:
        changes.append({"old_order": list(before), "new_order": list(after)})
    return changes


def _outside_positions(index, common, tracked):
    positions = {}
    outside = 0
    for key in index:
        if key in common:
            if key in tracked:
                positions[key] = outside
            else:
                outside += 1
    return positions


def diff(base: dict, latest: dict, blocks: list[dict]) -> dict:
    """Suggest guarded Pages edits for changed in-place blocks of a verified import."""
    if not base.get("document_id") or base["document_id"] != latest.get("document_id"):
        raise ValueError("回读快照与已同步的飞书文档不一致")
    if latest["revision_id"] < base["revision_id"]:
        raise ValueError("飞书回读版本早于已确认的同步版本")

    previous = _index(document_elements(base))
    current = _index(document_elements(latest))
    managed = [key for block in blocks for key in block.get("remote_ids", [])]
    tracked = set(managed)
    old_order = [key for key in previous if key in tracked]
    new_order = [key for key in current if key in tracked]
    if len(tracked) != len(managed) or old_order != managed:
        raise ValueError("同步记录的块与原回读快照不匹配")

    changes = []
    warnings = []
    missing = [key for key in old_order if key not in current]
    common = previous.keys() & current.keys()
    relocated = (new_order != [key for key in old_order if key in current]
                 or _outside_positions(previous, common, tracked)
                 != _outside_positions(current, common, tracked))
    new_keys = list(current)
    inside = []
    if new_order:
        start = new_keys.index(new_order[0])
        end = new_keys.index(new_order[-1])
        inside = [key for key in new_keys[start:end] if key not in previous]
    if missing or relocated or inside:
        changes.append({"kind": "structure", "block_id": None, "expected_hash": None,
                        "old_markdown": None, "new_markdown": None,
                        "old_order": old_order, "new_order": new_order,
                        "removed": [_summary(previous[key]) for key in missing],
                        "inserted": [_summary(current[key]) for key in inside]})
        warnings.append("已同步范围出现增删或重排，需按飞书块位置人工核对。")

    outside = _outside_changes({key: node for key, node in previous.items() if key not in tracked},
                               {key: node for key, node in current.items()
                                if key not in tracked and key not in inside})
    if outside:
        warnings.append("已同步范围之外的飞书内容有变化。")
    for block in blocks:
        keys = block.get("remote_ids", [])
        before = [previous[key] for key in keys]
        after = [current[key] for key in keys if key in current]
        if tuple(map(_signature, before)) == tuple(map(_signature, after)):
            continue
        change = {"kind": "review", "block_id": block["id"], "expected_hash": block["hash"],
                  "remote_ids": keys, "old_markdown": block["markdown"], "new_markdown": None,
                  "remote_blocks": list(map(_summary, after))}
        if len(before) != len(after):
            change["reason"] = "飞书删除或替换了对应的块，请核对位置。"
        elif relocated or inside:
            change["reason"] = "飞书调整了同步范围内的结构，请核对顺序和新增内容。"
        else:
            try:
                change["new_markdown"] = _proposed_markdown(block, before, after)
                change["kind"] = "replace"
            except ValueError as error:
                change["reason"] = str(error)
        changes.append(change)

    return {"changes": changes, "warnings": warnings, "outside_changes": outside}

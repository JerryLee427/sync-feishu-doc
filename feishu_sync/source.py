"""Prepare Pages or Markdown for a Feishu document update."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.rules_inline import image as parse_image
from markdown_it.tree import SyntaxTreeNode

from .assets import resolve_image


_BLOCK_TAGS = {
    "blockquote": "blockquote",
    "bullet_list": "ul",
    "list_item": "li",
    "ordered_list": "ol",
    "paragraph": "p",
    "table": "table",
    "tbody": "tbody",
    "td": "td",
    "th": "th",
    "thead": "thead",
    "tr": "tr",
}
_INLINE_TAGS = {"em": "em", "s": "del", "strong": "b"}
_HTML_TAGS = {"b": "strong"}
_ASSET_PATH = re.compile(r"assets/[A-Za-z0-9_.-]+\.(?:png|jpe?g|gif|webp)", re.I)
_HTML_BREAK = re.compile(r"<br[ \t]*/?>", re.I)
_XML_INCOMPATIBLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_INLINE_MATH = re.compile(r"(?<![\\$])\$(?![\s$])[^$\n]+?(?<!\s)\$(?!\$)")


def _image_with_span(state, silent: bool) -> bool:
    start = state.pos
    if not parse_image(state, silent):
        return False
    if not silent:
        state.tokens[-1].meta["image_span"] = (start, state.pos)
        state.tokens[-1].meta["image_markdown"] = state.src[start:state.pos]
    return True


def _parse(markdown: str) -> SyntaxTreeNode:
    parser = MarkdownIt("commonmark", {"html": True}).enable(["table", "strikethrough"])
    # The adapter decides which URLs can leave the machine. Retain unsafe
    # destinations in the tree so we can report them and strip them explicitly.
    parser.validateLink = lambda _url: True
    parser.inline.ruler.at("image", _image_with_span)
    return SyntaxTreeNode(parser.parse(markdown))


def _inline_text(node: SyntaxTreeNode) -> str:
    if node.type in {"hardbreak", "softbreak"}:
        return " "
    if node.type == "html_inline" and _HTML_BREAK.fullmatch(node.content):
        return " "
    if node.children:
        return "".join(map(_inline_text, node.children))
    if node.type in {"text", "code_inline", "image"}:
        return node.content
    return ""


def _href_policy(href: str) -> str:
    try:
        url = urlsplit(href)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None:
            return "external"
        if url.scheme == "mailto" and url.path:
            return "external"
        if not url.scheme and not url.netloc and not href.startswith(("/", "\\")):
            return "relative"
    except ValueError:
        pass
    return "unsafe"


def _tag(tag: str, value: str = "", **attrs: str | int | None) -> str:
    args = "".join(
        f' {key}="{escape(str(val), quote=True)}"' for key, val in attrs.items() if val is not None
    )
    if tag in {"br", "hr", "img"}:
        return f"<{tag}{args}/>"
    return f"<{tag}{args}>{value}</{tag}>"


@dataclass
class _BlockRenderer:
    resolve_asset: Callable[[str, dict | None], dict]
    state: dict | None
    assets: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    _by_node: dict[SyntaxTreeNode, dict] = field(default_factory=dict)
    needs_safe_portable: bool = False

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def image(self, node: SyntaxTreeNode, *, portable: bool) -> str:
        if node not in self._by_node:
            ref = node.attrGet("src")
            alt = _inline_text(node).strip()
            asset = dict(
                self.resolve_asset(ref, self.state),
                alt=alt, markdown=node.meta.get("image_markdown"),
            )
            path = asset["path"]
            if not isinstance(path, str) or not _ASSET_PATH.fullmatch(path):
                raise ValueError("Image resolver returned an invalid output asset path")
            self._by_node[node] = asset
            self.assets.append(asset)
            for warning in asset.get("warnings", ()):
                self.warn(warning)
        asset = self._by_node[node]
        if portable:
            return _tag("img", src=asset["path"], alt=asset["alt"])
        return _tag("img", path="@./" + asset["path"], caption=asset["alt"] or None)

    def render(
        self, node: SyntaxTreeNode, *, portable: bool = False, deferred: list[str] | None = None
    ) -> str:
        kind = node.type
        if kind == "image":
            if portable or deferred is None:
                return self.image(node, portable=portable)
            deferred.append(self.image(node, portable=False))
            self.warn("Image inside a table, list, quote or formatted text is placed after its block")
            return escape(_inline_text(node) or "[见本块后的图片]")
        if kind in {"text", "text_special", "code_inline"}:
            if kind == "text" and _INLINE_MATH.search(node.content):
                self.warn("Inline math is retained as literal Markdown text in Feishu")
            value = escape(node.content, quote=False)
            return _tag("code", value) if kind == "code_inline" else value
        if kind in {"softbreak", "hardbreak", "hr"}:
            return _tag("hr" if kind == "hr" else "br")
        if kind in {"code_block", "fence"}:
            annotation = node.info.split(None, 1)[0] if node.info.strip() else ""
            if annotation in {"math", "mermaid"}:
                self.warn(f"{annotation} block is retained as code in Feishu")
                annotation = ""
            lang = annotation if re.fullmatch(r"[A-Za-z0-9_+-]{1,30}", annotation) else None
            return _tag("pre", _tag("code", escape(node.content, quote=False)), lang=lang)
        if kind in {"html_inline", "html_block"}:
            if kind == "html_inline" and _HTML_BREAK.fullmatch(node.content):
                return _tag("br")
            self.needs_safe_portable = True
            self.warn("Source HTML is rendered as text")
            value = escape(node.content, quote=False)
            return _tag("p", value) if kind == "html_block" else value

        content = "".join(
            self.render(child, portable=portable, deferred=deferred) for child in node.children
        )
        if kind == "inline":
            return content
        if kind == "link":
            href = node.attrGet("href") or ""
            policy = _href_policy(href)
            if policy == "unsafe":
                self.needs_safe_portable = True
                self.warn("Unsupported or unsafe link destination is retained as link text")
                return content
            if policy == "relative" and not portable:
                self.warn("Internal or relative link is retained as text in Feishu")
                return content
            return _tag("a", content, href=href)
        if kind in _INLINE_TAGS:
            tag = _INLINE_TAGS[kind]
            return _tag(_HTML_TAGS.get(tag, tag) if portable else tag, content)
        if kind == "heading":
            return _tag(node.tag, content)
        if kind in _BLOCK_TAGS:
            tag = _BLOCK_TAGS[kind]
            if kind in {"td", "th"}:
                alignment = (node.attrGet("style") or "").removeprefix("text-align:")
                return _tag(tag, _tag("p", content, align=alignment or None))
            if kind == "ordered_list" and node.attrGet("start"):
                return _tag(tag, content, **{("start" if portable else "seq"): node.attrGet("start")})
            return _tag(tag, content)
        if kind == "root":
            return content
        self.warn(f"Markdown formatting {kind!r} is retained as text")
        return content or escape(node.content, quote=False)

    def top_level(self, node: SyntaxTreeNode) -> str:
        if node.type == "paragraph" and any(child.type == "image" for child in node[0].children):
            # Feishu images occupy their own blocks. Split only at actual image
            # nodes and keep the preceding/following inline text in order.
            out, pending, deferred = [], [], []
            for child in node[0].children:
                if child.type == "image":
                    preceding = "".join(pending)
                    if preceding.strip():
                        out.append(_tag("p", preceding))
                    pending.clear()
                    out.extend(deferred)
                    deferred.clear()
                    out.append(self.image(child, portable=False))
                else:
                    pending.append(self.render(child, deferred=deferred))
            following = "".join(pending)
            if following.strip():
                out.append(_tag("p", following))
            if any(part.startswith("<p>") for part in out):
                self.warn("Inline image is placed between its surrounding paragraphs")
            return "".join(out + deferred)
        deferred = []
        content = self.render(node, deferred=deferred)
        return content + "".join(deferred)

    def portable(self, nodes: list[SyntaxTreeNode], markdown: str, start_line: int) -> str:
        if not self._by_node and not self.needs_safe_portable:
            return markdown
        replacement = None
        if not self.needs_safe_portable:
            replacement = _replace_image_spans(markdown, start_line, nodes, self._by_node)
        if replacement is not None:
            return replacement
        # Markdown permits HTML blocks. Render supported tags ourselves when
        # exact text spans are unavailable, never trust HTML from the input.
        self.warn("Portable Markdown uses safe HTML for a block that could not be rewritten in place")
        return "\n\n".join(self.render(node, portable=True) for node in nodes)


def _replace_image_spans(
    markdown: str, start_line: int, nodes: list[SyntaxTreeNode], assets: dict[SyntaxTreeNode, dict]
) -> str | None:
    lines = markdown.split("\n")
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    edits = []
    consumed: dict[int, int] = {}
    for block in nodes:
        for inline in block.walk():
            if inline.type != "inline" or not inline.map:
                continue
            images = [node for node in inline.walk() if node in assets]
            begin = inline.map[0] - start_line
            parts = inline.content.split("\n")
            if not (0 <= begin and begin + len(parts) <= len(lines)):
                return None
            matches = []
            for row, part in enumerate(parts, begin):
                column = lines[row].find(part, consumed.get(row, 0)) if part else 0
                if column < 0:
                    return None
                consumed[row] = column + len(part)
                matches.append(offsets[row] + column)
            for image in images:
                span = image.meta.get("image_span")
                if not span or len(matches) != len(parts):
                    return None
                left, right = (
                    _physical_offset(inline.content, offset, matches) for offset in span
                )
                asset = assets[image]
                alt = re.sub(r"([\\\[\]|`*_<>!])", r"\\\1", asset["alt"])
                edits.append((left, right, f'![{alt}]({asset["path"]})'))
    if len(edits) != len(assets):
        return None
    end = len(markdown)
    for left, right, replacement in sorted(edits, reverse=True):
        if right > end:
            return None
        markdown = markdown[:left] + replacement + markdown[right:]
        end = left
    return markdown


def _physical_offset(inline: str, offset: int, matches: list[int]) -> int:
    before = inline[:offset]
    return matches[before.count("\n")] + len(before.rsplit("\n", 1)[-1])


def _check_markdown(value: str) -> str:
    if not isinstance(value, str) or _XML_INCOMPATIBLE.search(value):
        raise ValueError("Source must be UTF-8 text that can be represented in XML")
    return value


def _render_block(
    block_id: str,
    digest: str,
    markdown: str,
    nodes: list[SyntaxTreeNode],
    resolve_asset: Callable[[str, dict | None], dict],
    *,
    start_line: int = 0,
    state: dict | None = None,
) -> tuple[dict, list[str]]:
    renderer = _BlockRenderer(resolve_asset, state)
    try:
        xml = _check_markdown("".join(renderer.top_level(node) for node in nodes))
    except ValueError as exc:
        raise ValueError(f"Source block {block_id!r}: {exc}") from exc
    portable = renderer.portable(nodes, markdown, start_line)
    return (
        {
            "id": block_id,
            "hash": digest,
            "markdown": markdown,
            "portable_markdown": portable,
            "xml": xml,
            "assets": renderer.assets,
            "warnings": renderer.warnings,
        },
        [f"Block {block_id}: {warning}" for warning in renderer.warnings],
    )


def _pages_content(data: object) -> tuple[dict, int | None]:
    if not isinstance(data, dict):
        raise ValueError("Expected a Pages read_page JSON object")
    if "structuredContent" in data:
        data = data["structuredContent"]
    current_sequence = None
    if isinstance(data, dict) and isinstance(data.get("metadata"), dict):
        current_sequence = _page_sequence(data["metadata"].get("current_sequence"))
    if isinstance(data, dict) and "content" in data:
        if data.get("selection") is not None:
            raise ValueError("Export the full Pages document without a block or search selection")
        data = data["content"]
    if not isinstance(data, dict) or not isinstance(data.get("blocks"), list):
        raise ValueError("Expected complete ordered blocks from Pages read_page")
    if not isinstance(data.get("title"), str) or not isinstance(data.get("page_id"), str):
        raise ValueError("Pages source is missing its title or page_id")
    return data, current_sequence


def _page_sequence(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _page_blocks(content: dict, resolve_asset: Callable[[str, dict | None], dict]):
    ids = set()
    for block in content["blocks"]:
        if not isinstance(block, dict):
            raise ValueError("Bad Pages block")
        if block.get("kind") == "agent_instructions":
            continue
        block_id, digest = block.get("id"), block.get("hash")
        if not isinstance(block_id, str) or not block_id or block_id in ids:
            raise ValueError("Missing or duplicate Pages block ID")
        if not isinstance(digest, str) or not digest or block.get("kind") != "markdown":
            raise ValueError(f"Unexpected Pages block shape for {block_id!r}")
        ids.add(block_id)
        markdown = _check_markdown(block.get("markdown"))
        metadata = block.get("metadata") or {}
        yield _render_block(
            block_id, digest, markdown, _parse(markdown).children, resolve_asset,
            state=metadata.get("visualization_state"),
        )


def _local_blocks(nodes, markdown, heading_index, resolve_asset):
    lines = markdown.split("\n")
    for i, node in enumerate(nodes):
        start = node.map[0] if i else 0
        if i == heading_index:
            # Reference definitions before the title have no Feishu block but
            # are still needed by links in the portable document.
            end = node.map[0]
            nodes_here = []
        else:
            end = nodes[i + 1].map[0] if i + 1 < len(nodes) else len(lines)
            nodes_here = [node]
        if end > start:
            raw = "\n".join(lines[start:end])
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            yield _render_block(
                f"lines:{start + 1}-{end}", digest, raw, nodes_here, resolve_asset,
                start_line=start,
            )
        if i == heading_index:
            start = node.map[1]
            end = nodes[i + 1].map[0] if i + 1 < len(nodes) else len(lines)
            if end > start and any(line.strip() for line in lines[start:end]):
                raw = "\n".join(lines[start:end])
                digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
                yield _render_block(
                    f"lines:{start + 1}-{end}", digest, raw, [], resolve_asset,
                )


def _confirmed_visualizations(confirmed: dict | None) -> dict[str, dict]:
    return {
        asset["source_sha256"]: asset
        for block in (confirmed or {}).get("blocks", ())
        for asset in block.get("assets", ())
        if asset.get("kind") == "visualize" and isinstance(asset.get("source_sha256"), str)
    }


def prepare(
    source: Path, out: Path, *, title: str | None = None, confirmed: dict | None = None,
    allow_render: bool = True,
) -> dict:
    """Prepare ordered blocks, Markdown and assets.

    With a confirmed manifest, matching visualization paths may be metadata
    only. Restore the confirmed PNGs before submitting these paths.
    Set ``allow_render=False`` to require a matching frame for every visualization.
    """
    original = source.read_bytes()
    raw = _check_markdown(original.decode("utf-8-sig"))
    version = {"kind": "sha256", "value": hashlib.sha256(original).hexdigest()}
    confirmed_visualizations = _confirmed_visualizations(confirmed)

    def resolve_asset(ref: str, state: dict | None) -> dict:
        return resolve_image(
            ref, source.parent, out, state=state,
            confirmed_visualizations=confirmed_visualizations, allow_render=allow_render,
        )

    out.mkdir(parents=True, exist_ok=True)
    if source.resolve() == (out / "document.md").resolve():
        raise ValueError("Output document.md would overwrite the source")
    if source.suffix.lower() == ".json":
        content, current_sequence = _pages_content(json.loads(raw))
        title = content["title"] if title is None else title
        page_id = content["page_id"]
        sequence = _page_sequence(content.get("through_sequence"))
        if sequence is not None:
            version = {"kind": "through_sequence", "value": sequence}
        elif current_sequence is not None:
            version = {"kind": "current_sequence", "value": current_sequence}
        prepared = _page_blocks(content, resolve_asset)
    else:
        page_id = sequence = None
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        tree = _parse(raw)
        heading = tree[0] if tree.children and tree[0].tag == "h1" else None
        heading_title = _inline_text(heading).strip() if heading is not None else None
        heading_index = None
        if heading_title and (title is None or title == heading_title):
            heading_index = 0
        title = (heading_title or source.stem) if title is None else title
        prepared = _local_blocks(tree.children, raw, heading_index, resolve_asset)
        if not tree.children and raw.strip():
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            prepared = [_render_block("lines:1", digest, raw, [], resolve_asset)]
    title = " ".join(_check_markdown(title).split())
    if not title:
        raise ValueError("Document title is empty")
    blocks, warnings = [], []
    for block, notes in prepared:
        blocks.append(block)
        warnings.extend(notes)
    document_heading = re.sub(r"([\\\[\]`*_<>!#])", r"\\\1", title)
    portable = [block["portable_markdown"].rstrip("\n") for block in blocks]
    body = "\n\n".join(block for block in portable if block.strip())
    document = f"# {document_heading}\n\n{body}\n" if body else f"# {document_heading}\n"
    (out / "document.md").write_text(document, encoding="utf-8")
    return {
        "title": title,
        "page_id": page_id,
        "through_sequence": sequence,
        "source_version": version,
        "blocks": blocks,
        "warnings": warnings,
    }

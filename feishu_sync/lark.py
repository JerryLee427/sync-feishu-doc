"""Read and update Feishu documents with the official CLI and user identity."""

import json
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4


_URL = re.compile(
    r"(?i:https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.feishu\.cn)"
    r"/docx/([A-Za-z0-9]+)(?:\?[^#]*)?"
)
_WRITE_RECOVERY = "先回读同一飞书文档核实落盘状态，再决定是否重试。"


def canonical_url(url: str) -> str:
    """Bind the tenant and case-sensitive document token, stripping any query."""
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("目标须为 HTTPS 飞书 /docx/ 文档链接。")
    match = _URL.fullmatch(url)
    if match is None:
        raise ValueError("目标须为 HTTPS 飞书 /docx/ 文档链接。")
    tenant, token = match.groups()
    return f"https://{tenant.lower()}.feishu.cn/docx/{token}"


def _request(
    action: str,
    *options: str,
    stdin: str | None = None,
    cwd: Path | None = None,
    write: bool = False,
) -> dict:
    recovery = _WRITE_RECOVERY if write else ""
    try:
        result = subprocess.run(
            ["lark-cli", *options],
            input=stdin,
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            timeout=180 if write else 60,
        )
    except FileNotFoundError:
        raise RuntimeError("无法启动 lark-cli，请检查安装和工作目录。") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{action}超时。{recovery}") from None
    except (OSError, UnicodeError):
        raise RuntimeError(f"{action}无法取得 CLI 响应。{recovery}") from None

    if result.returncode != 0:
        # The CLI can include the document URL, content, local paths, or tokens in its diagnostics.
        code = ""
        try:
            failure = json.loads(result.stderr or result.stdout)
        except ValueError:
            failure = None
        error = failure.get("error") if isinstance(failure, dict) else None
        if isinstance(error, dict) and type(error.get("code")) is int:
            code = f"，飞书错误码 {error['code']}"
        raise RuntimeError(f"{action}失败（CLI 退出码 {result.returncode}{code}）。{recovery}")

    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"{action}未返回有效 JSON。{recovery}") from None
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or payload.get("identity") != "user"
        or not isinstance(payload.get("data"), dict)
    ):
        raise RuntimeError(f"{action}响应未确认用户身份和成功状态。{recovery}")
    return payload


def _valid_revision(value: object) -> bool:
    return type(value) is int and value > 0


def fetch(url: str) -> dict:
    """Return the complete DocxXML snapshot and its revision from the named document."""
    target = canonical_url(url)
    token = target.rsplit("/", 1)[1]
    payload = _request(
        "飞书读取", "docs", "+fetch", "--as", "user", "--doc-format", "xml", "--doc", target,
        "--detail", "full",
    )
    data = payload["data"]
    doc = data.get("document")
    if not isinstance(doc, dict) or doc.get("document_id") != token:
        raise RuntimeError("飞书读取返回的文档 ID 与目标不符。")
    content = doc.get("content")
    if not _valid_revision(doc.get("revision_id")) or not isinstance(content, str):
        raise RuntimeError("飞书读取缺少有效版本号或正文。")
    for section in (payload, payload.get("meta"), data, doc):
        if isinstance(section, dict) and any(
            section.get(key) for key in ("truncated", "content_truncated", "has_more", "next_page_token", "next_cursor")
        ):
            raise RuntimeError("飞书读取的正文不完整。")
    try:
        root = ET.fromstring(f"<document>{content}</document>")
    except (ET.ParseError, UnicodeError):
        raise RuntimeError("飞书读取的正文不是完整的 DocxXML。") from None
    if (
        not len(root)
        or root[0].tag != "title"
        or root[0].get("id", token) != token
        or len(root.findall("title")) != 1
        or any(node.tag in {"fragment", "excerpt"} for node in root.iter())
        or (root.text or "").strip()
        or any((node.tail or "").strip() for node in root)
    ):
        raise RuntimeError("飞书读取的正文不是完整文档或标题 ID 与目标不符。")
    return doc


def append(url: str, revision: int, xml: str, cwd: Path) -> dict:
    """Append a prepared DocxXML fragment to an explicitly observed revision."""
    target = canonical_url(url)
    if not _valid_revision(revision):
        raise ValueError("追加前须读取有效的飞书文档版本号。")
    if not isinstance(xml, str) or not xml.strip():
        raise ValueError("追加内容不能为空。")
    payload = _request(
        "飞书追加", "docs", "+update", "--as", "user", "--doc-format", "xml", "--doc", target,
        "--command", "append", "--revision-id", str(revision), "--content", "-",
        stdin=xml, cwd=cwd, write=True,
    )
    data = payload["data"]
    if data.get("result") != "success" or data.get("warnings") or payload.get("warnings"):
        raise RuntimeError(f"飞书追加未完全成功，或响应包含警告。{_WRITE_RECOVERY}")
    doc = data.get("document")
    token = target.rsplit("/", 1)[1]
    if (
        not isinstance(doc, dict)
        or doc.get("document_id", token) != token
        or not _valid_revision(doc.get("revision_id"))
        or doc["revision_id"] <= revision
        or ("updated_blocks_count" in data and not _valid_revision(data["updated_blocks_count"]))
    ):
        raise RuntimeError(f"飞书追加缺少匹配的文档版本或写入数量。{_WRITE_RECOVERY}")
    if "url" in doc:
        try:
            returned_target = canonical_url(doc["url"])
        except ValueError:
            returned_target = None
        if returned_target != target:
            raise RuntimeError(f"飞书追加返回的文档地址与目标不符。{_WRITE_RECOVERY}")
    return data


def update_text(url: str, revision: int, replacements: dict[str, str]) -> int:
    """Replace text elements in the specified blocks and return the new revision."""
    token = canonical_url(url).rsplit("/", 1)[1]
    if not _valid_revision(revision):
        raise ValueError("更新前须读取有效的飞书文档版本号。")
    if not isinstance(replacements, dict) or not replacements:
        raise ValueError("须指定至少一个待更新的飞书正文块。")
    requests = []
    for block_id, text in replacements.items():
        if not isinstance(block_id, str) or not re.fullmatch(r"[A-Za-z0-9]+", block_id) or block_id == token:
            raise ValueError("更新须指定有效的飞书正文块 ID。")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("待写入的正文文字不能为空。")
        requests.append({
            "block_id": block_id,
            "update_text_elements": {"elements": [{"text_run": {"content": text}}]},
        })

    # The typed docs command replaces whole blocks. The batch API preserves their IDs.
    path = f"/open-apis/docx/v1/documents/{token}/blocks/batch_update"
    params = json.dumps({"document_revision_id": revision, "client_token": str(uuid4())})
    payload = _request(
        "飞书正文更新", "api", "PATCH", path, "--as", "user", "--params", params, "--data", "-",
        stdin=json.dumps({"requests": requests}, ensure_ascii=False), write=True,
    )
    data = payload["data"]
    new_revision = data.get("document_revision_id")
    if not _valid_revision(new_revision) or new_revision <= revision or data.get("warnings") or payload.get("warnings"):
        raise RuntimeError(f"飞书正文更新响应缺少新版本或包含警告。{_WRITE_RECOVERY}")
    return new_revision

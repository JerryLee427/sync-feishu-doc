import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from feishu_sync import lark


URL = "https://example-tenant.feishu.cn/docx/ExampleToken123"
TOKEN = "ExampleToken123"
XML = '<h2>验收</h2><img path="@./assets/chart.png"/>'
FETCHED = {
    "document_id": TOKEN,
    "revision_id": 12,
    "content": f'<title id="{TOKEN}">测试文档</title><p>原有内容</p>',
}
APPENDED = {
    "document": {"url": URL, "revision_id": 13},
    "result": "success",
    "warnings": [],
}


def response(data: dict, **fields: object) -> subprocess.CompletedProcess:
    payload = {"ok": True, "identity": "user", "data": data, **fields}
    return subprocess.CompletedProcess([], 0, json.dumps(payload), "")


class CanonicalUrlTest(unittest.TestCase):
    def test_normalizes_host_and_removes_query(self):
        self.assertEqual(lark.canonical_url("HTTPS://Example-Tenant.feishu.cn/docx/ExampleToken123?from=share"), URL)

    def test_rejects_other_locations_and_ambiguous_targets(self):
        for candidate in (
            TOKEN,
            URL.replace("https://", "http://"),
            URL.replace(".feishu.cn", ".feishu.cn.invalid"),
            URL.replace(".feishu.cn", ".feishu.cn."),
            URL.replace(".feishu.cn", ".larksuite.com"),
            URL.replace("example-tenant", "another.example-tenant"),
            URL.replace("example-tenant", "-example-tenant"),
            URL.replace("https://", "https://user@example.net@"),
            URL.replace(".feishu.cn", ".feishu.cn:443"),
            URL.replace("/docx/", "/wiki/"),
            URL.replace("/docx/", "/DOCX/"),
            URL.replace("Example", "%45xample"),
            URL.replace("Example", "例"),
            URL + "/extra",
            URL + "#",
            URL + "#section",
            URL + "?from=share#section",
            " " + URL,
            URL + "\n",
        ):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                lark.canonical_url(candidate)


@patch("feishu_sync.lark.subprocess.run")
class LarkTest(unittest.TestCase):
    def test_fetch_returns_checked_snapshot(self, run):
        run.return_value = response({"document": FETCHED})
        self.assertEqual(lark.fetch(URL + "?source=share"), FETCHED)
        run.assert_called_once_with(
            ["lark-cli", "docs", "+fetch", "--as", "user", "--doc-format", "xml", "--doc", URL, "--detail", "full"],
            input=None, cwd=None, capture_output=True, encoding="utf-8", timeout=60,
        )

    def test_fetch_fetches_empty_document_title(self, run):
        doc = {**FETCHED, "content": f'<title id="{TOKEN}"></title>'}
        run.return_value = response({"document": doc})
        self.assertEqual(lark.fetch(URL), doc)

    def test_fetch_rejects_bad_identity_id_revision_or_content(self, run):
        for document, identity in (
            (FETCHED, "bot"),
            ({**FETCHED, "document_id": TOKEN.lower()}, "user"),
            ({**FETCHED, "revision_id": True}, "user"),
            ({**FETCHED, "revision_id": -1}, "user"),
            ({**FETCHED, "revision_id": None}, "user"),
            ({**FETCHED, "content": '<title id="DifferentToken1">测试文档</title>'}, "user"),
            ({**FETCHED, "content": FETCHED["content"][:-4]}, "user"),
            ({**FETCHED, "content": "<fragment><title>测试文档</title></fragment>"}, "user"),
            ({**FETCHED, "content": "<title>测试文档</title><excerpt/>"}, "user"),
            ({**FETCHED, "content": "<p>测试正文</p>"}, "user"),
            ({**FETCHED, "content": "<title>测试文档</title><title>第二个标题</title>"}, "user"),
            ({**FETCHED, "truncated": True}, "user"),
        ):
            with self.subTest(document=document, identity=identity), self.assertRaises(RuntimeError):
                run.return_value = response({"document": document}, identity=identity)
                lark.fetch(URL)

    def test_fetch_rejects_more_pages_but_allows_comment_limits(self, run):
        run.return_value = response({"document": FETCHED}, meta={"has_more": True})
        with self.assertRaisesRegex(RuntimeError, "正文不完整"):
            lark.fetch(URL)
        doc = {**FETCHED, "reference_map": {"comments": {"tips": {"data": "评论截断"}}}}
        run.return_value = response({"document": doc}, meta={"has_more": False})
        self.assertEqual(lark.fetch(URL), doc)

    def test_append_uses_user_and_concrete_revision_and_passes_xml_on_stdin(self, run):
        run.return_value = response(APPENDED)
        cwd = Path("prepared")
        self.assertEqual(lark.append(URL + "?source=share", 12, XML, cwd), APPENDED)
        run.assert_called_once_with(
            ["lark-cli", "docs", "+update", "--as", "user", "--doc-format", "xml", "--doc", URL,
             "--command", "append", "--revision-id", "12", "--content", "-"],
            input=XML, cwd=cwd, capture_output=True, encoding="utf-8", timeout=180,
        )

    def test_append_rejects_missing_revision_and_empty_content_without_process(self, run):
        for revision in (-1, 0, True, "12"):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                lark.append(URL, revision, XML, Path("prepared"))
        with self.assertRaises(ValueError):
            lark.append(URL, 12, " \n", Path("prepared"))
        run.assert_not_called()

    def test_append_requires_clean_and_matching_success(self, run):
        for result in (
            {**APPENDED, "result": "partial_success"},
            {**APPENDED, "warnings": ["sensitive upload warning"]},
            {**APPENDED, "document": {"revision_id": 12}},
            {**APPENDED, "document": {"revision_id": 13, "url": URL.replace(TOKEN, "DifferentToken1")}},
            {**APPENDED, "document": {"revision_id": 13, "document_id": "DifferentToken1"}},
            {**APPENDED, "document": {"revision_id": 13, "url": "invalid"}},
        ):
            with self.subTest(result=result), self.assertRaisesRegex(RuntimeError, "先回读") as error:
                run.return_value = response(result)
                lark.append(URL, 12, XML, Path("prepared"))
            self.assertNotIn("sensitive upload warning", str(error.exception))

    def test_timeout_has_recovery_guidance_and_never_retries(self, run):
        run.side_effect = subprocess.TimeoutExpired(["private arg"], 180, stderr="private output")
        with self.assertRaisesRegex(RuntimeError, "超时.*先回读") as error:
            lark.append(URL, 12, XML, Path("prepared"))
        self.assertNotIn("private", str(error.exception))
        run.assert_called_once()

    def test_malformed_or_failed_cli_does_not_echo_cli_data(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "{private stdout", "private stderr")
        with self.assertRaisesRegex(RuntimeError, "有效 JSON.*先回读") as error:
            lark.append(URL, 12, XML, Path("prepared"))
        self.assertNotIn("private", str(error.exception))
        run.return_value = subprocess.CompletedProcess([], 5, "", json.dumps({
            "ok": False,
            "error": {"code": 99991679, "message": "private resource data"},
        }))
        with self.assertRaisesRegex(RuntimeError, "99991679.*先回读") as error:
            lark.append(URL, 12, XML, Path("prepared"))
        self.assertNotIn("private", str(error.exception))

    def test_update_text_sends_one_revision_guarded_batch_with_literal_text(self, run):
        run.return_value = response({"document_revision_id": 13})
        replacements = {"Block123": "正文与 <标签>\n下一行", "Block456": '  文字中的"引号"  '}
        self.assertEqual(lark.update_text(URL + "?source=share", 12, replacements), 13)
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args[0][:-3], [
            "lark-cli", "api", "PATCH", f"/open-apis/docx/v1/documents/{TOKEN}/blocks/batch_update",
            "--as", "user", "--params",
        ])
        self.assertEqual(args[0][-2:], ["--data", "-"])
        params = json.loads(args[0][-3])
        self.assertEqual(params["document_revision_id"], 12)
        self.assertEqual(UUID(params["client_token"]).version, 4)
        self.assertEqual(json.loads(kwargs["input"]), {"requests": [
            {"block_id": "Block123", "update_text_elements": {
                "elements": [{"text_run": {"content": "正文与 <标签>\n下一行"}}],
            }},
            {"block_id": "Block456", "update_text_elements": {
                "elements": [{"text_run": {"content": '  文字中的"引号"  '}}],
            }},
        ]})
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["timeout"], 180)

    def test_update_text_rejects_invalid_target_revision_or_edits_without_process(self, run):
        for url, revision, replacements in (
            (URL + "#block", 12, {"Block123": "新"}),
            (URL, True, {"Block123": "新"}),
            (URL, -1, {"Block123": "新"}),
            (URL, 12, {}),
            (URL, 12, {TOKEN: "新标题"}),
            (URL, 12, {"../Block123": "新"}),
            (URL, 12, {"汉字123": "新"}),
            (URL, 12, {"Block123": 123}),
            (URL, 12, {"Block123": "  "}),
            (URL, 12, {"Block123": "有效", "": "无效"}),
        ):
            with self.subTest(revision=revision, replacements=replacements), self.assertRaises(ValueError):
                lark.update_text(url, revision, replacements)
        run.assert_not_called()

    def test_update_text_requires_advanced_revision_and_clean_user_response(self, run):
        for data, identity in (
            ({}, "user"),
            ({"document_revision_id": 12}, "user"),
            ({"document_revision_id": True}, "user"),
            ({"document_revision_id": 14, "warnings": ["private warning"]}, "user"),
            ({"document_revision_id": 14}, "bot"),
        ):
            with self.subTest(data=data, identity=identity), self.assertRaisesRegex(RuntimeError, "先回读") as error:
                run.return_value = response(data, identity=identity)
                lark.update_text(URL, 12, {"Block123": "新"})
            self.assertNotIn("private", str(error.exception))

    def test_update_text_timeout_requires_readback_without_retrying(self, run):
        run.side_effect = subprocess.TimeoutExpired(["private arg"], 180, stderr="private output")
        with self.assertRaisesRegex(RuntimeError, "飞书正文更新超时.*先回读") as error:
            lark.update_text(URL, 12, {"Block123": "新"})
        self.assertNotIn("private", str(error.exception))
        run.assert_called_once()

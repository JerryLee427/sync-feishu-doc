import contextlib
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from PIL import Image

from feishu_sync import sync
from feishu_sync.__main__ import main


DOC = "https://test-tenant.feishu.cn/docx/TestDocument"
OTHER = "https://test-tenant.feishu.cn/docx/AnotherDocument"
TITLE = '<title id="TestDocument">测试文档</title>'
PREFIX = '<p id="original">飞书原文。</p>'
MARKDOWN = """# 源稿标题

## 正文标题

中文及 **加粗**。[外链](https://example.com/).

后续文字。
"""


class Feishu:
    def __init__(self):
        self.content = TITLE
        self.revision = 1
        self.fetches = []
        self.writes = []
        self.updates = []
        self.fault = None

    def fetch(self, url):
        self.fetches.append(url)
        if url != DOC:
            raise AssertionError("Unexpected Feishu document")
        return {"document_id": "TestDocument", "revision_id": self.revision, "content": self.content}

    def append(self, url, revision, xml, cwd):
        if url != DOC or revision != self.revision:
            raise AssertionError("Unexpected target or revision")
        self.writes.append((revision, xml))
        if not (cwd / "document.md").is_file():
            raise AssertionError("Append must use the prepared local workspace")
        if self.fault == "before":
            raise RuntimeError("网络中断。")
        elements = list(ET.fromstring(f"<doc>{xml}</doc>"))
        if self.fault == "partial":
            elements = elements[:1]
        for index, node in enumerate(elements):
            node.set("id", f"at{revision}part{index}")
            for nested, paragraph in enumerate(node.iter("p")):
                if paragraph is not node:
                    paragraph.set("id", f"at{revision}part{index}cell{nested}")
            if node.tag == "img":
                image = cwd / node.attrib.pop("path").removeprefix("@./")
                if sha256(image.read_bytes()).hexdigest() != image.stem:
                    raise AssertionError("Append must receive the reviewed image bytes")
                node.set("name", image.name)
                node.set("src", f"image{revision}part{index}")
            self.content += ET.tostring(node, encoding="unicode")
        self.revision += 1
        if self.fault == "interrupt":
            raise KeyboardInterrupt
        if self.fault == "after":
            raise RuntimeError("读取响应超时。")
        return {"document": {"revision_id": self.revision}, "result": "success"}

    def update_text(self, url, revision, replacements):
        if url != DOC or revision != self.revision:
            raise AssertionError("Unexpected target or revision")
        self.updates.append((revision, replacements.copy()))
        if self.fault == "before":
            raise RuntimeError("请求超时。")
        tree = ET.fromstring(f"<document>{self.content}</document>")
        indexed = {node.get("id"): node for node in tree.iter() if node.get("id")}
        entries = list(replacements.items())
        for block_id, text in entries[:1] if self.fault == "partial" else entries:
            indexed[block_id].text = text
        if self.fault == "collateral":
            indexed["original"].set("align", "center")
        self.content = "".join(ET.tostring(block, encoding="unicode") for block in tree)
        self.revision += 1
        if self.fault == "interrupt":
            raise KeyboardInterrupt
        if self.fault == "after":
            raise RuntimeError("等待回复超时。")
        return self.revision


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "sample.md"
        self.source.write_text(MARKDOWN, encoding="utf-8")
        self.work = self.root / "sync"
        self.remote = Feishu()
        self.enterContext(patch("feishu_sync.sync.lark.fetch", self.remote.fetch))
        self.enterContext(patch("feishu_sync.sync.lark.append", self.remote.append))
        self.enterContext(patch("feishu_sync.sync.lark.update_text", self.remote.update_text))

    def push(self, **options):
        return sync.push(self.source, DOC, self.work, **options)

    def state(self):
        return json.loads((self.work / "state.json").read_text(encoding="utf-8"))

    def update(self, **options):
        return sync.update(self.source, DOC, self.work, **options)

    def prepare_visualization_source(self, *markdown_blocks):
        asset_dir = self.root / "assets"
        asset_dir.mkdir(exist_ok=True)
        html = asset_dir / "test_graph.html"
        if not html.exists():
            html.write_text("<p>合成图表</p>", encoding="utf-8")
        self.source = self.root / "page.json"
        self.source.write_text(json.dumps({
            "page_id": "page_test", "title": "图表测试",
            "blocks": [
                {"id": f"source{index}", "hash": sha256(markdown.encode()).hexdigest(),
                 "kind": "markdown", "markdown": markdown}
                for index, markdown in enumerate(markdown_blocks)
            ],
        }, ensure_ascii=False), encoding="utf-8")
        return html

    def simulated_renderer(self):
        render_count = 0

        def render(html, state):
            nonlocal render_count
            render_count += 1
            image = Image.new("RGB", (16, 16), "white")
            image.putpixel((0, 0), (render_count, 0, 0))
            with io.BytesIO() as stream:
                image.save(stream, format="PNG")
                return stream.getvalue(), []

        return patch("feishu_sync.assets._render_with_deadline", side_effect=render)

    def test_prepare_without_feishu_and_preserve_unrelated_output(self):
        output = self.root / "prepared"
        result = sync.prepare(self.source, output)
        self.assertEqual(result["title"], "源稿标题")
        self.assertTrue((output / "document.md").read_text().startswith("# 源稿标题\n"))
        manifest = json.loads((output / "manifest.json").read_text())
        self.assertEqual(len(manifest["blocks"]), 3)
        old_file = output / "unrelated.txt"
        old_file.write_text("existing")
        with self.assertRaisesRegex(ValueError, "目录须为空"):
            sync.prepare(self.source, output)
        self.assertEqual(old_file.read_text(), "existing")
        self.assertEqual(self.remote.fetches, [])

    def test_default_preview_only_reads_exact_document(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["push", str(self.source), "--doc", DOC + "?from=test", "--work", str(self.work)])
        self.assertEqual(code, 0)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["source_title"], "源稿标题")
        self.assertEqual(result["target_title"], "测试文档")
        self.assertEqual(self.remote.fetches, [DOC])
        self.assertEqual(self.remote.writes, [])
        self.assertTrue(self.state()["preview"])
        self.assertEqual(self.state()["snapshot"]["revision_id"], 1)

    def test_apply_rejects_stale_preview_and_accepts_fresh_preview(self):
        self.remote.content += PREFIX
        self.push(append=True)
        self.remote.content = self.remote.content.replace("飞书原文", "新原文")
        self.remote.revision += 1
        with self.assertRaisesRegex(RuntimeError, "自预览后已变更"):
            self.push(apply=True, append=True)
        self.assertEqual(self.remote.writes, [])
        self.assertEqual(self.push(append=True)["revision_id"], 2)
        self.assertEqual(self.push(apply=True, append=True)["confirmed_batches"], 1)
        self.assertEqual(self.remote.writes[0][0], 2)
        self.assertIn("新原文", self.remote.content)

    def test_refuse_nonempty_without_append_and_keep_prefix(self):
        self.remote.content += PREFIX
        with self.assertRaisesRegex(RuntimeError, "目标已有正文"):
            self.push(apply=True)
        self.assertEqual(self.remote.writes, [])
        result = self.push(apply=True, append=True, batch_size=1)
        self.assertEqual(result["confirmed_batches"], 3)
        self.assertTrue(self.remote.content.startswith(TITLE + PREFIX))
        self.assertNotIn("源稿标题", self.remote.content)
        self.assertEqual([revision for revision, _ in self.remote.writes], [1, 2, 3])
        self.assertEqual([entry["remote_ids"] for entry in self.state()["manifest"]["blocks"]],
                         [["at1part0"], ["at2part0"], ["at3part0"]])
        self.assertEqual(self.push(apply=True, append=True, batch_size=1)["confirmed_batches"], 3)
        self.assertEqual(len(self.remote.writes), 3)

    def test_first_import_accepts_removal_of_empty_editor_placeholder(self):
        self.remote.content = '<title id="TestDocument">无标题</title><p id="empty"><br/></p>'
        append = self.remote.append

        def replaces_empty_placeholder(*args):
            result = append(*args)
            self.remote.content = self.remote.content.replace('<p id="empty"><br/></p>', "")
            return result

        with patch("feishu_sync.sync.lark.append", replaces_empty_placeholder):
            result = self.push(apply=True)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["target_title"], "无标题")
        self.assertTrue(result["warnings"])
        self.assertNotIn("源稿标题", self.remote.content)

    def test_refuse_obvious_duplicate_with_new_work_directory(self):
        self.push(apply=True)
        second = self.root / "another"
        with self.assertRaisesRegex(RuntimeError, "文末已有"):
            sync.push(self.source, DOC, second, apply=True, append=True)
        self.assertEqual(len(self.remote.writes), 1)

    def test_reject_changed_target_or_source_binding(self):
        self.push(apply=True)
        previous_fetches = self.remote.fetches.copy()
        with self.assertRaisesRegex(ValueError, "绑定另一份飞书文档"):
            sync.push(self.source, OTHER, self.work, apply=True)
        other_source = self.root / "copy.md"
        other_source.write_text(MARKDOWN, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "绑定另一份源文档"):
            sync.push(other_source, DOC, self.work, apply=True)
        self.assertEqual(self.remote.fetches, previous_fetches)

    def test_readback_recovers_successful_write_with_missing_response(self):
        self.remote.fault = "after"
        result = self.push(apply=True)
        self.assertEqual(result["confirmed_batches"], 1)
        self.assertTrue(any("超时" in text for text in result["warnings"]))
        self.assertIsNone(self.state()["pending"])
        self.assertEqual(len(self.remote.writes), 1)

    def test_resume_after_interruption_without_reappending_confirmed_batch(self):
        self.remote.fault = "interrupt"
        with self.assertRaises(KeyboardInterrupt):
            self.push(apply=True, batch_size=1)
        state = self.state()
        self.assertEqual(state["confirmed"], 0)
        self.assertEqual(state["pending"]["revision_id"], 1)
        self.remote.fault = None
        self.assertEqual(self.push(batch_size=1)["confirmed_batches"], 1)
        self.assertEqual(self.state()["confirmed"], 0)
        self.assertEqual(self.push(apply=True, batch_size=1)["confirmed_batches"], 3)
        self.assertEqual(self.remote.content.count("正文标题"), 1)
        self.assertEqual([revision for revision, _ in self.remote.writes], [1, 2, 3])

    def test_pause_if_previous_write_is_unconfirmed(self):
        for fault in ("before", "partial"):
            with self.subTest(fault=fault):
                self.remote.content, self.remote.revision = TITLE, 1
                self.work = self.root / fault
                self.remote.fault = fault
                written = len(self.remote.writes)
                with self.assertRaisesRegex(RuntimeError, "无法确认"):
                    self.push(apply=True)
                self.assertIsNotNone(self.state()["pending"])
                with self.assertRaisesRegex(RuntimeError, "无法确认|先重新预览"):
                    self.push(apply=True)
                self.assertEqual(len(self.remote.writes), written + 1)

    def test_first_push_repreviews_an_unapplied_batch_without_losing_earlier_progress(self):
        append = self.remote.append

        def interrupt_before_second_batch(url, revision, xml, cwd):
            self.remote.fault = None if revision == 1 else "before"
            return append(url, revision, xml, cwd)

        with patch("feishu_sync.sync.lark.append", interrupt_before_second_batch):
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                self.push(apply=True, batch_size=1)
        self.assertEqual(self.state()["confirmed"], 1)
        self.assertIsNotNone(self.state()["pending"])
        self.remote.fault = None
        with self.assertRaisesRegex(RuntimeError, "先重新预览"):
            self.push(apply=True, batch_size=1)

        self.remote.revision += 1
        with self.assertRaisesRegex(RuntimeError, "无法确认"):
            self.push(batch_size=1)
        self.remote.revision -= 1
        original = self.remote.content
        self.remote.content = original.replace("正文标题", "飞书新标题")
        with self.assertRaisesRegex(RuntimeError, "无法确认"):
            self.push(batch_size=1)
        self.remote.content = original
        self.source.write_text(MARKDOWN.replace("后续文字", "另一源稿"), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "源稿已变更"):
            self.push(batch_size=1)
        self.source.write_text(MARKDOWN, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "批次大小"):
            self.push(batch_size=2)

        self.assertIsNotNone(self.state()["pending"])
        result = self.push(batch_size=1)
        self.assertEqual((result["status"], result["confirmed_batches"]), ("preview", 1))
        self.assertTrue(any("仍为该批写入前的版本" in warning for warning in result["warnings"]))
        self.assertIsNone(self.state()["pending"])
        self.assertEqual([revision for revision, _ in self.remote.writes], [1, 2])
        self.assertEqual(self.push(apply=True, batch_size=1)["confirmed_batches"], 3)
        self.assertEqual([revision for revision, _ in self.remote.writes], [1, 2, 2, 3])
        self.assertEqual(self.remote.content.count("正文标题"), 1)

    def test_first_push_will_not_repreview_a_partially_applied_batch(self):
        self.remote.fault = "partial"
        with self.assertRaisesRegex(RuntimeError, "无法确认"):
            self.push(apply=True)
        with self.assertRaisesRegex(RuntimeError, "无法确认"):
            self.push()
        self.assertIsNotNone(self.state()["pending"])
        self.assertEqual(len(self.remote.writes), 1)

    def test_pull_returns_remote_changes_and_preserves_source(self):
        self.push(apply=True)
        self.remote.content = self.remote.content.replace("后续文字", "飞书新文字")
        self.remote.revision += 1
        result = sync.pull(self.source, DOC, self.work)
        change, = result["changes"]
        self.assertEqual(result["status"], "remote_changed")
        self.assertEqual(change["new_markdown"], "飞书新文字。")
        self.assertEqual(self.source.read_text(), MARKDOWN)
        self.assertFalse(result["pending_update"])
        self.assertEqual(result["source_version"], {"kind": "sha256", "value": sha256(self.source.read_bytes()).hexdigest()})
        item, = result["backfill_plan"]
        self.assertEqual(item["block_id"], change["block_id"])
        self.assertEqual(item["expected_hash"], change["expected_hash"])
        self.assertIn("后续文字。", item["old"])
        self.assertEqual(item["new"], item["old"].replace("后续文字。", "飞书新文字。"))
        report = json.loads((self.work / "changes.json").read_text())
        self.assertEqual(report, result)
        self.assertIn("飞书新文字", report["latest_document"]["content"])

    def test_pull_preserves_both_differences_on_conflict(self):
        self.push(apply=True)
        self.remote.content = self.remote.content.replace("后续文字", "飞书新文字")
        self.remote.revision += 1
        self.source.write_text(MARKDOWN.replace("后续文字", "本地新文字"), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "源稿已变更"):
            self.push(apply=True)
        result = sync.pull(self.source, DOC, self.work)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["backfill_plan"], [])
        self.assertEqual(result["changes"][0]["new_markdown"], "飞书新文字。")
        self.assertIn("本地新文字", result["source_changes"]["blocks"][0]["after"]["markdown"])
        self.assertEqual(len(self.remote.writes), 1)
        self.assertEqual(self.state()["snapshot"]["revision_id"], 2)

    def test_agreed_pull_updates_baseline_and_supports_a_second_round(self):
        self.push(apply=True)
        self.remote.content = self.remote.content.replace("后续文字", "第一个飞书改动")
        self.remote.revision += 1
        first = sync.pull(self.source, DOC, self.work)
        self.assertEqual(first["status"], "remote_changed")
        self.source.write_text(MARKDOWN.replace("后续文字", "第一个飞书改动"), encoding="utf-8")
        aligned = sync.pull(self.source, DOC, self.work)
        self.assertTrue(aligned["baseline_advanced"])
        self.assertEqual(aligned["status"], "unchanged")
        self.assertEqual(aligned["changes"], [])
        self.assertEqual(aligned["base_revision_id"], 3)
        self.assertEqual(self.push(apply=True)["confirmed_batches"], 1)
        self.assertEqual(len(self.remote.writes), 1)

        self.remote.content = self.remote.content.replace("第一个飞书改动", "第二个飞书改动")
        self.remote.revision += 1
        second = sync.pull(self.source, DOC, self.work)
        self.assertEqual(second["status"], "remote_changed")
        self.assertEqual(second["changes"][0]["new_markdown"], "第二个飞书改动。")
        self.assertIn("第一个飞书改动", second["changes"][0]["old_markdown"])
        self.assertNotEqual(first["changes"][0]["expected_hash"], second["changes"][0]["expected_hash"])

    def test_equal_text_does_not_advance_if_the_remote_prefix_changed(self):
        self.remote.content += PREFIX
        self.push(apply=True, append=True)
        self.remote.content = self.remote.content.replace("飞书原文", "新原文").replace("后续文字", "双方一致")
        self.remote.revision += 1
        self.source.write_text(MARKDOWN.replace("后续文字", "双方一致"), encoding="utf-8")
        report = sync.pull(self.source, DOC, self.work)
        self.assertEqual(report["status"], "conflict")
        self.assertFalse(report["baseline_advanced"])
        self.assertEqual(report["backfill_plan"], [])
        self.assertTrue(report["outside_changes"])

    def test_pull_records_a_renamed_feishu_title_and_retains_local_edits(self):
        self.push(apply=True)
        self.remote.content = self.remote.content.replace("测试文档", "新飞书文档名")
        self.remote.revision += 1
        self.source.write_text(MARKDOWN.replace("后续文字", "接下来更新"), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "先使用 pull"):
            self.update()
        report = sync.pull(self.source, DOC, self.work)
        self.assertEqual(report["status"], "source_changed")
        self.assertTrue(report["baseline_advanced"])
        self.assertIn("新文档名", report["warnings"][0])
        self.assertIn("接下来更新", report["source_changes"]["blocks"][0]["after"]["markdown"])
        self.assertEqual(self.state()["manifest"]["title"], "源稿标题")
        self.assertEqual(self.state()["snapshot"]["revision_id"], 3)
        self.assertEqual(self.update()["status"], "preview")
        self.assertEqual(self.update(apply=True)["status"], "confirmed")
        self.assertIn("<title id=\"TestDocument\">新飞书文档名</title>", self.remote.content)

    def test_pull_does_not_absorb_rename_combined_with_body_or_resource_change(self):
        self.push(apply=True)
        original = self.remote.content
        self.remote.revision += 1
        self.remote.content = original.replace("测试文档", "另一个名字").replace("后续文字", "飞书新正文")
        report = sync.pull(self.source, DOC, self.work)
        self.assertEqual(report["status"], "remote_changed")
        self.assertFalse(report["baseline_advanced"])

        self.remote.content = original.replace("测试文档", "另一个名字")

        def altered_resource_fetch(url):
            result = self.remote.fetch(url)
            result["reference_map"] = {"file": {"one": {"token": "newasset"}}}
            return result

        with patch("feishu_sync.sync.lark.fetch", altered_resource_fetch):
            report = sync.pull(self.source, DOC, self.work)
        self.assertFalse(report["baseline_advanced"])
        self.assertEqual(self.state()["snapshot"]["revision_id"], 2)

    def test_pull_does_not_absorb_rename_during_pending_update(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "新的正文"), encoding="utf-8")
        self.update()
        self.remote.fault = "before"
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update(apply=True)
        self.remote.content = self.remote.content.replace("测试文档", "新飞书文档名")
        self.remote.revision += 1
        report = sync.pull(self.source, DOC, self.work)
        self.assertFalse(report["baseline_advanced"])
        self.assertEqual(self.state()["snapshot"]["revision_id"], 2)

    def test_agreed_pull_matches_visualization_by_source_identity(self):
        self.prepare_visualization_source("旧字。\n\n![图](visualize:test_graph)")
        with self.simulated_renderer() as render:
            self.push()
            self.assertEqual(self.push(apply=True)["confirmed_batches"], 1)
            self.assertEqual(sync.pull(self.source, DOC, self.work)["status"], "unchanged")
            self.remote.content = self.remote.content.replace("旧字", "新字")
            self.remote.revision += 1
            self.prepare_visualization_source("新字。\n\n![图](visualize:test_graph)")
            aligned = sync.pull(self.source, DOC, self.work)
            self.assertTrue(aligned["baseline_advanced"])
            self.assertEqual(aligned["status"], "unchanged")
            self.assertEqual(self.push(apply=True)["status"], "confirmed")
            self.assertEqual(len(self.remote.writes), 1)
            self.assertEqual(render.call_count, 1)

    def test_preview_freezes_the_png_across_apply_and_recovery(self):
        self.prepare_visualization_source("前段。", "![图](visualize:test_graph)", "后段。")
        append = self.remote.append

        def interrupt_on_image(url, revision, xml, cwd):
            self.remote.fault = "interrupt" if "<img " in xml else None
            return append(url, revision, xml, cwd)

        with self.simulated_renderer() as render:
            self.push(batch_size=1)
            png, = (self.work / "assets").glob("*.png")
            with patch("feishu_sync.sync.lark.append", interrupt_on_image):
                with self.assertRaises(KeyboardInterrupt):
                    self.push(apply=True, batch_size=1)
            self.assertEqual(self.state()["confirmed"], 1)
            png.unlink()
            self.remote.fault = None
            self.assertEqual(self.push(apply=True, batch_size=1)["confirmed_batches"], 3)
            self.assertEqual(render.call_count, 1)
            self.assertEqual([revision for revision, _ in self.remote.writes], [1, 2, 3])

    def test_apply_checks_cached_png_and_rejects_changed_visualization(self):
        html = self.prepare_visualization_source("![图](visualize:test_graph)")
        with self.simulated_renderer() as render:
            self.push()
            png, = (self.work / "assets").glob("*.png")
            original = png.read_bytes()
            png.write_bytes(b"bad image")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                self.push(apply=True)
            self.assertEqual(render.call_count, 1)
            png.write_bytes(original)
            html.write_text("<p>另一张图</p>", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "源稿自预览后已变更"):
                self.push(apply=True)
            self.assertEqual(len(self.remote.writes), 0)

    def test_duplicate_detection_stops_when_feishu_image_name_is_absent(self):
        self.prepare_visualization_source("![图](visualize:test_graph)")
        with self.simulated_renderer():
            self.push(apply=True)
            self.remote.content = re.sub(r' name="[^"]+"', "", self.remote.content)
            with self.assertRaisesRegex(RuntimeError, "文末已有"):
                sync.push(self.source, DOC, self.root / "other-work", append=True, apply=True)
            self.assertEqual(len(self.remote.writes), 1)

    def test_incorrect_prefix_cannot_be_confirmed(self):
        self.remote.content += PREFIX
        append = self.remote.append

        def changed_prefix(*args):
            result = append(*args)
            self.remote.content = self.remote.content.replace("飞书原文", "并发修改")
            return result

        with patch("feishu_sync.sync.lark.append", changed_prefix):
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                self.push(apply=True, append=True)
        self.assertEqual(self.state()["confirmed"], 0)
        self.assertIsNotNone(self.state()["pending"])

    def test_missing_new_ids_cannot_be_confirmed(self):
        append = self.remote.append

        def missing_id(*args):
            result = append(*args)
            self.remote.content = self.remote.content.replace(' id="at1part0"', "")
            return result

        with patch("feishu_sync.sync.lark.append", missing_id):
            with self.assertRaisesRegex(RuntimeError, "无法确认"):
                self.push(apply=True)
        self.assertIsNotNone(self.state()["pending"])

    def test_an_existing_source_output_does_not_become_a_sync_state(self):
        sync.prepare(self.source, self.work)
        with self.assertRaisesRegex(ValueError, "工作目录含有其他文件"):
            self.push(apply=True)
        self.assertEqual(self.remote.fetches, [])
        self.assertTrue((self.work / "manifest.json").exists())

    def test_update_preview_and_apply_only_the_selected_duplicate_and_table_cell(self):
        source = MARKDOWN + "\n| 项目 | 值 |\n| --- | --- |\n| 合计 | 3 |\n"
        self.remote.content += '<p id="original">后续文字。</p>'
        self.source.write_text(source, encoding="utf-8")
        self.push(apply=True, append=True)
        self.source.write_text(source.replace("后续文字", "新正文").replace("| 3 |", "| 4 |"), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "需要有效预览"):
            self.update(apply=True)
        displayed = io.StringIO()
        with contextlib.redirect_stdout(displayed):
            self.assertEqual(main(["update", str(self.source), "--doc", DOC, "--work", str(self.work)]), 0)
        preview = json.loads(displayed.getvalue())
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["changes"], 2)
        self.assertNotIn("新正文", displayed.getvalue())
        record = json.loads((self.work / "update.json").read_text(encoding="utf-8"))
        self.assertEqual(record["plan"][0]["before"], "后续文字。")
        self.assertEqual(record["plan"][1]["after"], "4")
        self.assertEqual(self.remote.updates, [])
        self.assertEqual(self.update(apply=True)["status"], "confirmed")
        self.assertIn('<p id="original">后续文字。</p>', self.remote.content)
        self.assertEqual(self.remote.updates, [(2, {"at1part2": "新正文。", "at1part3cell3": "4"})])
        self.assertEqual(self.state()["snapshot"]["revision_id"], 3)
        unchanged = self.update(apply=True)
        self.assertEqual(unchanged["status"], "unchanged")
        self.assertIsNone(unchanged["report"])
        self.assertEqual(len(self.remote.updates), 1)

    def test_update_rejects_changes_after_preview(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "原预览"), encoding="utf-8")
        self.update()
        self.source.write_text(MARKDOWN.replace("后续文字", "新预览"), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "需要有效预览"):
            self.update(apply=True)
        self.update()
        self.remote.revision += 1
        with self.assertRaisesRegex(RuntimeError, "需要有效预览"):
            self.update(apply=True)
        self.remote.content = self.remote.content.replace("后续文字", "飞书用户修改")
        with self.assertRaisesRegex(RuntimeError, "先使用 pull"):
            self.update()
        self.assertEqual(self.remote.updates, [])

    def test_unchanged_update_does_not_report_a_previously_stale_preview(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "协作改动"), encoding="utf-8")
        self.update()
        self.remote.content = self.remote.content.replace("后续文字", "协作改动")
        self.remote.revision += 1
        self.assertTrue(sync.pull(self.source, DOC, self.work)["baseline_advanced"])
        result = self.update()
        self.assertEqual(result["status"], "unchanged")
        self.assertIsNone(result["report"])
        self.assertEqual(self.remote.updates, [])

    def test_update_stops_on_format_change_without_creating_a_plan(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("**加粗**", "**新加粗**"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "富文本"):
            self.update()
        self.assertFalse((self.work / "update.json").exists())
        self.assertEqual(self.remote.updates, [])

    def test_update_confirms_precise_readback_after_timeout(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("## 正文标题", "## 改动标题"), encoding="utf-8")
        self.update()
        self.remote.fault = "after"
        confirmed = self.update(apply=True)
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertTrue(any("超时" in warning for warning in confirmed["warnings"]))
        self.assertIn('<h2 id="at1part0">改动标题</h2>', self.remote.content)
        self.assertEqual(len(self.remote.updates), 1)

    def test_interrupted_update_can_be_confirmed_by_pull(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "新的正文"), encoding="utf-8")
        self.update()
        self.remote.fault = "interrupt"
        with self.assertRaises(KeyboardInterrupt):
            self.update(apply=True)
        self.assertEqual(self.state()["snapshot"]["revision_id"], 2)
        report = sync.pull(self.source, DOC, self.work, automatic=True)
        self.assertTrue(report["baseline_advanced"])
        self.assertFalse(report["pending_update"])
        self.assertEqual(self.state()["snapshot"]["revision_id"], 3)
        self.assertEqual(self.update(apply=True)["status"], "unchanged")
        self.assertEqual(len(self.remote.updates), 1)

    def test_update_does_not_confirm_or_retry_unexpected_dom_change(self):
        self.remote.content += PREFIX
        self.push(apply=True, append=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "新正文"), encoding="utf-8")
        self.update()
        self.remote.fault = "collateral"
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update(apply=True)
        report = sync.pull(self.source, DOC, self.work)
        self.assertFalse(report["baseline_advanced"])
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update(apply=True)
        self.assertEqual(self.state()["snapshot"]["revision_id"], 2)
        self.assertEqual(len(self.remote.updates), 1)

    def test_update_explicitly_repreviews_unapplied_write_only_with_identical_inputs(self):
        self.remote.content += PREFIX
        self.push(apply=True, append=True)
        proposed = MARKDOWN.replace("后续文字", "重试正文")
        self.source.write_text(proposed, encoding="utf-8")
        self.update()
        self.remote.fault = "before"
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update(apply=True)
        with self.assertRaisesRegex(RuntimeError, "重新预览"):
            self.update(apply=True)
        self.assertEqual(len(self.remote.updates), 1)

        self.remote.revision += 1
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update()
        self.remote.revision -= 1
        old_content = self.remote.content
        self.remote.content = old_content.replace("飞书原文", "已改原文")
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update()
        self.remote.content = old_content
        self.source.write_text(proposed.replace("重试正文", "另一方案"), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update()
        self.source.write_text(proposed, encoding="utf-8")

        plan = sync.edits.plan

        def different_plan(*args):
            return [dict(edit, after="不同的计划") for edit in plan(*args)]

        with patch("feishu_sync.sync.edits.plan", different_plan):
            with self.assertRaisesRegex(RuntimeError, "pull"):
                self.update()
        preview = self.update()
        self.assertEqual(preview["status"], "preview")
        self.assertTrue(any("已恢复相同预览" in warning for warning in preview["warnings"]))
        self.assertEqual(len(self.remote.updates), 1)
        self.remote.fault = None
        self.assertEqual(self.update(apply=True)["status"], "confirmed")
        self.assertEqual(self.remote.updates[0], self.remote.updates[1])

    def test_pull_cli_distinguishes_source_and_outside_changes(self):
        self.remote.content += PREFIX
        self.push(apply=True, append=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "本地新改动"), encoding="utf-8")
        args = ["pull", str(self.source), "--doc", DOC, "--work", str(self.work)]
        displayed = io.StringIO()
        with contextlib.redirect_stdout(displayed):
            self.assertEqual(main(args), 0)
        before = json.loads(displayed.getvalue())
        self.assertEqual(before["status"], "source_changed")
        self.assertEqual((before["changes"], before["source_changes"], before["outside_changes"]), (0, 1, 0))

        self.remote.content = self.remote.content.replace("飞书原文", "飞书新原文")
        self.remote.revision += 1
        displayed = io.StringIO()
        with contextlib.redirect_stdout(displayed):
            self.assertEqual(main(args), 0)
        after = json.loads(displayed.getvalue())
        self.assertEqual((after["changes"], after["source_changes"], after["outside_changes"]), (0, 1, 1))

    def test_automatic_update_requires_an_automatic_preview(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "定时更新"), encoding="utf-8")
        self.update()
        with self.assertRaisesRegex(RuntimeError, "需要有效预览"):
            self.update(apply=True, automatic=True)
        self.assertEqual(self.remote.updates, [])
        first = self.update(automatic=True)
        self.assertEqual(first["status"], "preview")
        self.source.write_text(MARKDOWN.replace("后续文字", "另一轮定时更新"), encoding="utf-8")
        second = self.update(automatic=True)
        self.assertNotEqual(first["preview_token"], second["preview_token"])
        with self.assertRaisesRegex(RuntimeError, "需要有效预览"):
            self.update(apply=True, automatic=True, preview_token=first["preview_token"])
        self.assertEqual(self.remote.updates, [])
        applied = self.update(apply=True, automatic=True, preview_token=second["preview_token"])
        self.assertEqual(applied["status"], "confirmed")
        self.assertEqual(len(self.remote.updates), 1)

    def test_automatic_update_checks_deadline_at_submission_without_leaving_pending(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "定时更新"), encoding="utf-8")
        preview = self.update(automatic=True)
        record = self.work / "update.json"
        saved = record.read_bytes()
        for expire_at in (1, 2):
            with self.subTest(expire_at=expire_at):
                calls = []
                previous_fetches = len(self.remote.fetches)

                def may_write():
                    self.assertEqual(len(self.remote.fetches), previous_fetches + 1)
                    calls.append(json.loads(record.read_bytes())["status"])
                    return len(calls) < expire_at

                with self.assertRaisesRegex(RuntimeError, "时限已到"):
                    self.update(apply=True, automatic=True, preview_token=preview["preview_token"],
                                may_write=may_write)
                self.assertEqual(calls, ["preview", "pending"][:expire_at])
                self.assertEqual(record.read_bytes(), saved)
                self.assertEqual(self.remote.updates, [])

    def test_automatic_update_leaves_a_pending_request_for_manual_review(self):
        self.push(apply=True)
        self.source.write_text(MARKDOWN.replace("后续文字", "定时更新"), encoding="utf-8")
        preview = self.update(automatic=True)
        self.remote.fault = "before"
        with self.assertRaisesRegex(RuntimeError, "pull"):
            self.update(apply=True, automatic=True, preview_token=preview["preview_token"])
        record = (self.work / "update.json").read_bytes()
        report = sync.pull(self.source, DOC, self.work, automatic=True)
        self.assertTrue(report["pending_update"])
        self.assertEqual(report["backfill_plan"], [])
        with self.assertRaisesRegex(RuntimeError, "待核对"):
            self.update(automatic=True)
        self.assertEqual((self.work / "update.json").read_bytes(), record)
        self.assertEqual(len(self.remote.updates), 1)
        self.assertEqual(self.update()["status"], "preview")

    def test_automatic_update_rejects_degradation_only_in_edited_blocks(self):
        text_with_math = MARKDOWN + "\n带小公式 $x$ 的句子。\n"
        self.source.write_text(text_with_math, encoding="utf-8")
        self.push(apply=True)
        self.source.write_text(text_with_math.replace("句子", "段落"), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "存在格式降级"):
            self.update(automatic=True)
        self.assertEqual(self.remote.updates, [])
        self.source.write_text(text_with_math.replace("后续文字", "定时更新"), encoding="utf-8")
        preview = self.update(automatic=True)
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(self.update(apply=True, automatic=True, preview_token=preview["preview_token"])["status"],
                         "confirmed")

    def test_automatic_pull_and_update_never_render_a_changed_widget(self):
        html = self.prepare_visualization_source("![图](visualize:test_graph)", "没有改动。")
        with self.simulated_renderer() as renderer:
            self.push(apply=True)
            self.assertEqual(renderer.call_count, 1)
            self.assertEqual(sync.pull(self.source, DOC, self.work, automatic=True)["status"], "unchanged")
            self.prepare_visualization_source("![图](visualize:test_graph)", "更新文字。")
            self.assertEqual(self.update(automatic=True)["status"], "preview")
            html.write_text("<p>来自新的一份图表</p>", encoding="utf-8")
            with self.assertRaises(ValueError):
                sync.pull(self.source, DOC, self.work, automatic=True)
            with self.assertRaises(ValueError):
                self.update(apply=True, automatic=True)
            self.assertEqual(renderer.call_count, 1)
            self.assertEqual(self.remote.updates, [])

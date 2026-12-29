from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from feishu_sync.source import prepare


class PrepareTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out = self.root / "prepared"

    def markdown(self, value: str, *, title=None):
        path = self.root / "样稿.md"
        path.write_text(value, encoding="utf-8")
        return prepare(path, self.out, title=title)

    def page(self, content, *, wrapped: bool = True, metadata=None):
        path = self.root / "page.json"
        data = {"structuredContent": {"content": content, "metadata": metadata}} if wrapped else content
        path.write_text(json.dumps(data), encoding="utf-8")
        return prepare(path, self.out)

    def picture(self, name: str):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 10), "orange").save(path)
        return path

    @staticmethod
    def xml(result):
        text = "".join(block["xml"] for block in result["blocks"])
        return ET.fromstring("<fragment>" + text + "</fragment>")

    def test_local_title_stable_structure_and_links(self):
        result = self.markdown(
            "# **示例报告**\n\n"
            "## 假设\n\n"
            "中文 **加粗** 与 [外链](https://example.com/?a=1&b=2) 和 [章节](#假设)。\n\n"
            "| 组别 | 指标 |\n| --- | ---: |\n"
            "| [来源](https://example.org/) | 甲\\|乙 |\n\n"
            "3. 条目一\n   - 子项\n4. 条目二\n\n"
            "> 引用原文\n\n"
            "```math\nA = \\pi r^2\n```\n"
        )
        root = self.xml(result)
        self.assertEqual(result["title"], "示例报告")
        self.assertIsNone(result["page_id"])
        self.assertEqual([block.tag for block in root], ["h2", "p", "table", "ol", "blockquote", "pre"])
        self.assertEqual(root.findtext("p/b"), "加粗")
        self.assertEqual(root.find("p/a").attrib, {"href": "https://example.com/?a=1&b=2"})
        self.assertIn("章节", "".join(root.find("p").itertext()))
        self.assertEqual(root.find("table/tbody/tr/td/p/a").get("href"), "https://example.org/")
        self.assertEqual(root.findall("table/tbody/tr/td/p")[1].text, "甲|乙")
        self.assertEqual(root.find("ol").get("seq"), "3")
        self.assertEqual(root.findtext("ol/li/ul/li/p"), "子项")
        self.assertEqual(root.findtext("pre/code"), "A = \\pi r^2\n")
        self.assertEqual(len(result["warnings"]), 2)
        portable = (self.out / "document.md").read_text(encoding="utf-8")
        self.assertTrue(portable.startswith("# 示例报告\n"))
        self.assertEqual(portable.count("示例报告"), 1)
        self.assertIn("[章节](#假设)", portable)

    def test_pages_blocks_and_mixed_image_positions(self):
        self.picture("assets/sample_image.png")
        state = {"file_id": "viz_example", "state": {"modelContent": {"scenario": 2}}}
        blocks = [
            {"id": "s1", "hash": "h1", "kind": "agent_instructions", "markdown": "private rules"},
            {"id": "s2", "hash": "h2", "kind": "markdown", "markdown": "## 概览"},
            {"id": "s3", "hash": "h3", "kind": "markdown",
             "markdown": "之前 ![](library-file\\:sample_image#display=full) 之后",
             "metadata": {"visualization_state": state}},
            {"id": "s4", "hash": "h4", "kind": "markdown", "markdown": ""},
            {"id": "s5", "hash": "h5", "kind": "markdown", "markdown": "收尾"},
        ]
        result = self.page({"page_id": "page_sample", "title": "图像报告",
                            "through_sequence": 21, "blocks": blocks},
                           metadata={"current_sequence": 22})
        self.assertEqual(result["title"], "图像报告")
        self.assertEqual(result["through_sequence"], 21)
        self.assertEqual(result["source_version"], {"kind": "through_sequence", "value": 21})
        self.assertEqual([value["id"] for value in result["blocks"]], ["s2", "s3", "s4", "s5"])
        converted = result["blocks"][1]
        self.assertEqual(converted["markdown"], blocks[2]["markdown"])
        self.assertEqual(converted["hash"], "h3")
        self.assertEqual(result["blocks"][2]["xml"], "")
        asset, = converted["assets"]
        self.assertEqual(asset["alt"], "")
        self.assertEqual(asset["markdown"], "![](library-file\\:sample_image#display=full)")
        self.assertEqual((asset["width"], asset["height"]), (20, 10))
        self.assertTrue((self.out / asset["path"]).is_file())
        root = self.xml(result)
        self.assertEqual([block.tag for block in root], ["h2", "p", "img", "p", "p"])
        self.assertEqual(root[1].text.strip(), "之前")
        self.assertEqual(root[2].attrib, {"path": "@./" + asset["path"]})
        self.assertEqual(root[3].text.strip(), "之后")
        self.assertIn("之前 ![](" + asset["path"] + ") 之后", converted["portable_markdown"])

    def test_pages_warning_is_recorded_on_its_source_block(self):
        original = "详见[原理](#原理)\n\n原值 3"
        result = self.page({"page_id": "page_sample", "title": "报告", "blocks": [
            {"id": "with-link", "hash": "one", "kind": "markdown", "markdown": original},
            {"id": "clean", "hash": "two", "kind": "markdown", "markdown": "第二段正文"},
        ]})
        converted, clean = result["blocks"]
        warning, = converted["warnings"]
        self.assertIn("Internal or relative link", warning)
        self.assertEqual(result["warnings"], [f"Block with-link: {warning}"])
        self.assertEqual(converted["markdown"], original)
        self.assertEqual(converted["xml"], "<p>详见原理</p><p>原值 3</p>")
        self.assertEqual(clean["warnings"], [])

    def test_visualization_uses_saved_state(self):
        state = {"file_id": "chart", "state": {"modelContent": {"scenario": 2}}}
        block = {"id": "1", "hash": "one", "kind": "markdown", "markdown": "![情景](visualize:chart)",
                 "metadata": {"visualization_state": state}}
        content = {"page_id": "page_sample", "title": "情景报告", "blocks": [block]}
        asset = {"path": "assets/chart.png", "kind": "visualize", "state_injected": True,
                 "source": "visualize:chart", "width": 56, "height": 21, "sha256": "hash",
                 "warnings": ["Interactive visualization flattened to PNG (saved widget state)"]}
        with patch("feishu_sync.source.resolve_image", return_value=asset) as resolve:
            result = self.page(content, wrapped=False)
        resolve.assert_called_once_with(
            "visualize:chart", self.root, self.out, state=state, confirmed_visualizations={}, allow_render=True,
        )
        self.assertEqual(self.xml(result)[0].attrib, {"path": "@./assets/chart.png", "caption": "情景"})
        self.assertEqual(result["blocks"][0]["portable_markdown"], "![情景](assets/chart.png)")
        self.assertIn("saved widget state", result["warnings"][0])

    def test_compare_uses_confirmed_visualization_without_browser_or_png(self):
        chart = self.root / "assets" / "chart.html"
        chart.parent.mkdir()
        chart.write_text("<h2>Synthetic chart</h2>", encoding="utf-8")
        chart.with_name("renamed.html").write_bytes(chart.read_bytes())
        snapshot = BytesIO()
        image = Image.new("RGB", (2, 2), "orange")
        image.putpixel((1, 1), (255, 255, 255))
        image.save(snapshot, format="PNG")

        def block(file_id, caption):
            return {
                "id": "only", "hash": "v-" + file_id, "kind": "markdown",
                "markdown": f"![{caption}](visualize:{file_id})",
                "metadata": {"visualization_state": {
                    "file_id": file_id, "state": {"modelContent": {"scenario": 2}},
                }},
            }

        content = {"page_id": "page_sample", "title": "情景报告", "blocks": [block("chart", "原图")]}
        with patch("feishu_sync.assets._render_with_deadline",
                   return_value=(snapshot.getvalue(), ["Synthetic render warning"])):
            confirmed = self.page(content)
        old_asset, = confirmed["blocks"][0]["assets"]
        self.assertTrue((self.out / old_asset["path"]).is_file())

        content["blocks"] = [block("renamed", "新说明")]
        source = self.root / "page.json"
        source.write_text(json.dumps(content), encoding="utf-8")
        check = self.root / "comparison"
        with patch("feishu_sync.assets._render_with_deadline") as render:
            compared = prepare(source, check, confirmed=confirmed, allow_render=False)
            render.assert_not_called()
        asset, = compared["blocks"][0]["assets"]
        self.assertEqual(asset["source"], "visualize:renamed")
        self.assertEqual(asset["alt"], "新说明")
        self.assertEqual(asset["markdown"], "![新说明](visualize:renamed)")
        for key in ("path", "width", "height", "sha256", "source_sha256", "warnings", "scenario"):
            self.assertEqual(asset[key], old_asset[key])
        self.assertFalse((check / asset["path"]).exists())
        self.assertEqual(self.xml(compared)[0].get("caption"), "新说明")

        with patch("feishu_sync.assets._render_with_deadline") as render:
            with self.assertRaisesRegex(ValueError, "人工审阅"):
                prepare(source, self.root / "new-chart", allow_render=False)
            chart.with_name("renamed.html").write_text("<h2>Changed chart</h2>", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "人工审阅"):
                prepare(source, self.root / "changed-chart", confirmed=confirmed, allow_render=False)
            render.assert_not_called()

    def test_pages_sequence_falls_back_without_creating_edit_guard(self):
        content = {"page_id": "page_sample", "title": "报告", "blocks": [
            {"id": "2", "hash": "b", "kind": "markdown", "markdown": "先看到我"},
            {"id": "1", "hash": "a", "kind": "markdown", "markdown": "后看到我"},
        ]}
        result = self.page(content, metadata={"current_sequence": 2})
        self.assertIsNone(result["through_sequence"])
        self.assertEqual(result["source_version"], {"kind": "current_sequence", "value": 2})
        self.assertEqual([block["id"] for block in result["blocks"]], ["2", "1"])
        self.assertEqual([node.text for node in self.xml(result)], ["先看到我", "后看到我"])

        result = self.page(content, wrapped=False)
        digest = hashlib.sha256((self.root / "page.json").read_bytes()).hexdigest()
        self.assertEqual(result["source_version"], {"kind": "sha256", "value": digest})

    def test_pages_table_break_without_arbitrary_html(self):
        source = "| 组别 | 明细 |\n| --- | --- |\n| 样本 | 首行<br/>次行<br>三<br onclick='unsafe()'> |"
        content = {"page_id": "page_sample", "title": "表格", "blocks": [
            {"id": "1", "hash": "h1", "kind": "markdown", "markdown": source},
        ]}
        result = self.page(content)
        detail = self.xml(result).findall("table/tbody/tr/td")[1].find("p")
        self.assertEqual(detail.text, "首行")
        self.assertEqual([node.tail for node in detail.findall("br")],
                         ["次行", "三<br onclick='unsafe()'>"])
        self.assertEqual([node.attrib for node in detail.findall("br")], [{}, {}])
        portable = (self.out / "document.md").read_text(encoding="utf-8")
        self.assertNotIn("<br onclick=", portable)
        self.assertIn("Source HTML is rendered as text", " ".join(result["warnings"]))

    def test_reference_images_rewritten_without_changing_inline_code(self):
        self.picture("space photo.png")
        result = self.markdown(
            "# 标题\n\n"
            "`![样][fig]`\n\n"
            "![样][fig]\n\n"
            "[fig]: <space photo.png>\n"
        )
        root = self.xml(result)
        self.assertEqual(root[0].findtext("code"), "![样][fig]")
        asset = result["blocks"][1]["assets"][0]
        self.assertEqual(root[1].attrib, {"path": "@./" + asset["path"], "caption": "样"})
        portable = (self.out / "document.md").read_text(encoding="utf-8")
        self.assertIn("`![样][fig]`", portable)
        self.assertIn("![样](" + asset["path"] + ")", portable)

    def test_nested_image_follows_own_block_and_keeps_order(self):
        self.picture("local.png")
        self.picture("other.png")
        result = self.markdown(
            "| 内容 | 图 |\n| --- | --- |\n"
            "| 中文\\|标记 | ![表图](local.png) |\n\n"
            "**![内图](local.png)** ![单图](other.png) 尾段"
        )
        root = self.xml(result)
        self.assertEqual([block.tag for block in root], ["table", "img", "p", "img", "img", "p"])
        self.assertEqual([node.get("caption") for node in root.findall("img")],
                         ["表图", "内图", "单图"])
        self.assertEqual([asset["alt"] for block in result["blocks"] for asset in block["assets"]],
                         ["表图", "内图", "单图"])
        self.assertTrue(any("after its block" in warning for warning in result["warnings"]))

    def test_untrusted_markup_and_links_are_neutralized(self):
        result = self.markdown(
            "正文 [有害链接](javascript:alert%281%29) 和 <img path=\"@./secret\"/>。\n\n"
            "<script>doSomething()</script>\n"
        )
        root = self.xml(result)
        self.assertEqual(list(root.iter("img")), [])
        self.assertEqual(list(root.iter("a")), [])
        self.assertIn("<img path=", root[0].text)
        self.assertIn("有害链接", root[0].text)
        portable = (self.out / "document.md").read_text(encoding="utf-8")
        self.assertNotIn("javascript:", portable)
        self.assertNotIn("<script>", portable)
        self.assertIn("Unsupported or unsafe link", " ".join(result["warnings"]))

    def test_failed_asset_stops_before_emitting_document(self):
        for image in ("missing.png", "https://example.com/image.png", "../outside.png"):
            with self.subTest(image=image), self.assertRaisesRegex(ValueError, "Source block"):
                self.markdown(f"# 失败样稿\n\n![图]({image})\n")
            self.assertFalse((self.out / "document.md").exists())

    def test_plain_input_explicit_title_and_unsafe_resolver_output(self):
        result = self.markdown("纯文本", title="另一个标题")
        self.assertEqual(result["title"], "另一个标题")
        self.assertEqual(self.xml(result)[0].text, "纯文本")
        with patch("feishu_sync.source.resolve_image", return_value={"path": "assets/../private.png"}):
            with self.assertRaisesRegex(ValueError, "invalid output asset path"):
                self.markdown("![图](local.png)")

    def test_heading_after_body_remains_body_and_local_version_hashes_bytes(self):
        path = self.root / "样稿.md"
        original = "开场\r\n\r\n# 后续章节\r\n\r\n后文\r\n".encode("utf-8-sig")
        path.write_bytes(original)
        result = prepare(path, self.out)
        self.assertEqual(result["title"], "样稿")
        self.assertEqual([(node.tag, node.text) for node in self.xml(result)],
                         [("p", "开场"), ("h1", "后续章节"), ("p", "后文")])
        self.assertEqual(result["source_version"],
                         {"kind": "sha256", "value": hashlib.sha256(original).hexdigest()})

    def test_rejects_partial_pages_reads(self):
        path = self.root / "page.json"
        path.write_text(json.dumps({
            "content": {"page_id": "page_sample", "title": "不完整", "blocks": []},
            "selection": {"matched_block_count": 1},
        }), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "full Pages"):
            prepare(path, self.out)


if __name__ == "__main__":
    unittest.main()

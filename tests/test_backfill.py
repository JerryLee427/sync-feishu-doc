import copy
import unittest

from feishu_sync import backfill, compare


def document(body, revision=1, **extra):
    return {"document_id": "demoDoc", "revision_id": revision,
            "content": '<title id="demoDoc">测试文档</title>' + body, **extra}


def source(xml, markdown, remote_ids, block_id="source1", digest="digest1", **extra):
    return {"id": block_id, "hash": digest, "xml": xml, "markdown": markdown,
            "remote_ids": remote_ids, **extra}


def state(body, *blocks):
    return {"manifest": {"blocks": list(blocks)}, "snapshot": document(body)}


def diff(previous, latest):
    return compare.diff(previous["snapshot"], latest, previous["manifest"]["blocks"])


class BackfillPlanTest(unittest.TestCase):
    def test_plain_paragraph_and_heading_preserve_indent_markers_and_line_endings(self):
        old = state('<p id="p1">旧段</p><h2 id="h1">旧标题</h2>',
                    source("<p>旧段</p>", "\r\n  旧段\r\n\r\n", ["p1"]),
                    source("<h2>旧标题</h2>", "## 旧标题 ##\n\n", ["h1"], "head1", "headingHash"))
        latest = document('<p id="p1">新段</p><h2 id="h1">新标题</h2>', 2)
        original_state, original_latest = copy.deepcopy(old), copy.deepcopy(latest)
        self.assertEqual(backfill.plan(old, latest, diff(old, latest)), [
            {"block_id": "source1", "expected_hash": "digest1",
             "old": "\r\n  旧段\r\n\r\n", "new": "\r\n  新段\r\n\r\n"},
            {"block_id": "head1", "expected_hash": "headingHash",
             "old": "## 旧标题 ##\n\n", "new": "## 新标题 ##\n\n"},
        ])
        self.assertEqual(old, original_state)
        self.assertEqual(latest, original_latest)

    def test_replace_one_of_identical_table_values_preserving_pipes_links_and_whitespace(self):
        xml = ('<table id="table1"><colgroup><col width="100"/></colgroup><thead><tr>'
               '<th><p id="h1">说明</p></th><th><p id="h2" align="right">旧值</p></th>'
               '<th><p id="h3">对照</p></th></tr></thead><tbody><tr>'
               '<td vertical-align="top"><p id="td1"><a href="https://example.org/">甲|乙</a></p></td>'
               '<td><p id="td2" align="right">8</p></td><td><p id="td3">8</p></td></tr></tbody></table>')
        source_xml = ('<table><thead><tr><th><p>说明</p></th><th><p align="right">旧值</p></th>'
                      '<th><p>对照</p></th></tr></thead><tbody><tr>'
                      '<td><p><a href="https://example.org/">甲|乙</a></p></td>'
                      '<td><p align="right">8</p></td><td><p>8</p></td></tr></tbody></table>')
        markdown = ("\n| 说明 | 旧值 | 对照  |\r\n| --- | ---: | --- |\r\n"
                    "| [甲\\|乙](https://example.org/)  |  8   | 8 |\r\n\r\n")
        previous = state(xml, source(source_xml, markdown, ["table1"]))
        updated = xml.replace('align="right">8<', 'align="right">12<')
        latest = document(updated, 2)
        item, = backfill.plan(previous, latest, diff(previous, latest))
        self.assertEqual(item["old"], markdown)
        self.assertEqual(item["new"], markdown.replace("|  8   |", "|  12   |"))
        latest = document(updated.replace(">8<", ">13<"), 2)
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])

    def test_rejects_new_links_formatting_blocks_control_characters_and_blank_text(self):
        previous = state('<p id="p1">旧值</p>', source("<p>旧值</p>", "旧值", ["p1"]))
        for text in ("", "  ", "[新链接](https://example.org)", "![图](library-file:example)",
                     "&lt;img src=photo&gt;", "**加粗**", chr(96) + "code" + chr(96), "# 标题",
                     "- 项目", "2027. 数值", "首行&#xA;次行"):
            with self.subTest(text=text):
                latest = document(f'<p id="p1">{text}</p>', 2)
                self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])

    def test_rejects_an_unreported_style_change_anywhere_in_entire_document(self):
        previous = state('<p id="extra">既有</p><p id="p1">旧值</p><p id="p2">保留</p>',
                         source("<p>旧值</p>", "旧值", ["p1"]), source("<p>保留</p>", "保留", ["p2"], "next"))
        latest = document('<p id="extra">既有</p><p id="p1">新值</p><p id="p2">保留</p>', 2)
        report = diff(previous, latest)
        self.assertTrue(backfill.plan(previous, latest, report))
        for new_body in (
            '<p id="extra">既有</p><p id="p1" indent="2">新值</p><p id="p2">保留</p>',
            '<p id="extra" align="left">既有</p><p id="p1">新值</p><p id="p2">保留</p>',
            '<p id="extra">既有</p><p id="p1">新值</p><p id="p2">其他</p>',
            '<p id="extra">既有</p><p id="p2">保留</p><p id="p1">新值</p>',
            '<p id="extra">既有</p><p id="p1">新值</p><p id="differentId">保留</p>',
        ):
            with self.subTest(new_body=new_body):
                self.assertEqual(backfill.plan(previous, document(new_body, 2), report), [])

    def test_rejects_conflicting_asset_reference_or_external_content_changes(self):
        previous = state('<p id="extra">外部内容</p><p id="p1">旧值</p><img id="img" ref="ref1"/>',
                         source("<p>旧值</p>", "旧值", ["p1"]))
        previous["snapshot"]["reference_map"] = {"img": {"ref1": {"token": "imageOne"}}}
        latest = document('<p id="extra">外部内容</p><p id="p1">新值</p><img id="img" ref="ref1"/>', 2,
                          reference_map={"img": {"ref1": {"token": "imageTwo"}}})
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])
        latest["reference_map"] = previous["snapshot"]["reference_map"]
        self.assertTrue(backfill.plan(previous, latest, diff(previous, latest)))
        latest["content"] = latest["content"].replace("外部内容", "外面的改动")
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])

    def test_no_partial_plan_when_second_change_is_rich_or_warning_bearing(self):
        previous = state('<p id="p1">旧值</p><p id="p2"><b>旧强调</b></p>',
                         source("<p>旧值</p>", "旧值", ["p1"]),
                         source("<p><b>旧强调</b></p>", "**旧强调**", ["p2"], "two"))
        latest = document('<p id="p1">新值</p><p id="p2"><b>新强调</b></p>', 2)
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])
        previous = state('<p id="p1">外部原理</p>',
                         source("<p>外部原理</p>", "[外部原理](#说明)", ["p1"],
                                warnings=["Internal or relative link is retained as text in Feishu"]))
        latest = document('<p id="p1">新值</p>', 2)
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])

    def test_rejects_wrong_hash_or_remote_id_and_multiple_top_level_mappings(self):
        previous = state('<p id="p1">旧值</p>', source("<p>旧值</p>", "旧值", ["p1"]))
        latest = document('<p id="p1">新值</p>', 2)
        report = diff(previous, latest)
        for key, value in (("expected_hash", "wrongHash"), ("remote_ids", ["unknown"]),
                           ("old_markdown", "wrong Markdown")):
            forged = copy.deepcopy(report)
            forged["changes"][0][key] = value
            self.assertEqual(backfill.plan(previous, latest, forged), [])
        previous = state('<p id="p1">旧值</p><p id="p2">保留</p>',
                         source("<p>旧值</p><p>保留</p>", "旧值\n\n保留", ["p1", "p2"]))
        latest = document('<p id="p1">新值</p><p id="p2">保留</p>', 2)
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])

    def test_identity_and_content_moves_require_review(self):
        previous = state('<p id="p1">甲</p><p id="p2">乙</p>',
                         source("<p>甲</p>", "甲", ["p1"]),
                         source("<p>乙</p>", "乙", ["p2"], "two"))
        for body in ('<p id="p2">乙</p><p id="p1">甲</p>',
                     '<p id="p1">乙</p><p id="p2">甲</p>',
                     '<p id="p1">乙</p><p id="p2">新的甲</p>'):
            with self.subTest(body=body):
                latest = document(body, 2)
                self.assertEqual(backfill.plan(previous, latest, diff(previous, latest)), [])
        latest = document('<p id="p1">乙</p><p id="p2">乙</p>', 2)
        self.assertEqual(backfill.plan(previous, latest, diff(previous, latest))[0]["new"], "乙")

    def test_rejects_old_different_or_unchanged_revisions(self):
        previous = state('<p id="p1">旧值</p>', source("<p>旧值</p>", "旧值", ["p1"]))
        latest = document('<p id="p1">新值</p>', 2)
        report = diff(previous, latest)
        self.assertEqual(backfill.plan(previous, {**latest, "revision_id": 1}, report), [])
        self.assertEqual(backfill.plan(previous, {**latest, "document_id": "other"}, report), [])
        self.assertEqual(backfill.plan(previous, previous["snapshot"], diff(previous, previous["snapshot"])), [])

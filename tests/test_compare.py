import unittest

from feishu_sync.compare import block_id, diff, document_elements, elements, possible_duplicate, same


def element(xml):
    return elements(xml)[0]


def document(content, revision=3, **extra):
    return {"document_id": "exampleDoc", "revision_id": revision,
            "content": '<title id="exampleDoc">测试文档</title>' + content, **extra}


def source(markdown, remote_ids, **extra):
    return {"id": "source-block", "hash": "source-hash",
            "markdown": markdown, "remote_ids": remote_ids, **extra}


class CompareTest(unittest.TestCase):
    def test_parse_multiple_roots_and_reject_incomplete_read(self):
        self.assertEqual([node.tag for node in elements('<title>一</title><p>二</p>')],
                         ["title", "p"])
        for invalid in ('<p>未结束', '<p>正常</p>尾部', '<!DOCTYPE a><p/>'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                elements(invalid)

    def test_normalize_inline_structure_with_visible_spaces(self):
        expected = element('<h2>A <b>标题</b> <a href="https://example.org/a?b=1&amp;c=2">链接</a></h2>')
        actual = '<h2 id="h2"> A<strong> 标题</strong><a href="https://example.org/a?b=1&amp;c=2"> 链接</a> </h2>'
        self.assertTrue(same(expected, element(actual)))
        for changed in (actual.replace("h2", "h3"), actual.replace(" 标题", "标题"),
                        actual.replace("strong", "span"), actual.replace("c=2", "c=3")):
            self.assertFalse(same(expected, element(changed)))

    def test_check_table_cells_and_link_targets_by_position(self):
        expected = ('<table><thead><tr><th><p>名称</p></th><th><p>数量</p></th></tr></thead>'
                    '<tbody><tr><td><p><a href="https://example.org/a">样本</a></p></td>'
                    '<td><p>100</p></td></tr></tbody></table>')
        actual = expected.replace('<table>', '<table id="a"><colgroup><col width="100"/></colgroup>')
        actual = actual.replace('<td>', '<td vertical-align="top">')
        actual = actual.replace('<p>数量</p>', '数量')
        self.assertTrue(same(element(expected), element(actual)))
        for changed in (actual.replace("100", "110"),
                        actual.replace("https://example.org/a", "https://example.org/b"),
                        actual.replace("<td vertical-align=\"top\"><p>100</p></td>", "")):
            self.assertFalse(same(element(expected), element(changed)))

    def test_list_and_break_normalization(self):
        self.assertTrue(same(element('<ol><li><p>项目</p></li></ol>'),
                             element('<ol seq="auto"><li id="test">项目</li></ol>')))
        self.assertTrue(same(element('<p/>'), element('<p><br/></p>')))
        self.assertFalse(same(element('<ol seq="5"><li>项目</li></ol>'),
                              element('<ol seq="auto"><li>项目</li></ol>')))
        self.assertEqual(block_id(element('<ol><li id="first">开始</li></ol>')), "first")

    def test_local_image_requires_uploaded_asset_and_preserved_caption(self):
        expected = element('<img path="@./assets/chart.png" caption="交互图"/>')
        real = element('<img id="i1" token="imageToken" caption="交互图" width="420"/>')
        missing = element('<img id="i1" caption="交互图"/>')
        self.assertTrue(same(expected, real))
        self.assertFalse(same(expected, missing))
        self.assertFalse(same(expected, element('<img token="imageToken"/>')))
        self.assertFalse(same(expected, element('<img src="https://example.org/chart.png" caption="交互图"/>')))

    def test_image_reference_sidecar(self):
        readback = document('<img id="i1" ref="image1"/>',
                            reference_map={"img": {"image1": {"token": "asset_1"}}})
        _, image = document_elements(readback)
        self.assertTrue(same(element('<img path="@./assets/chart.png"/>'), image))
        self.assertFalse(same(element('<img path="@./assets/chart.png"/>'),
                              elements(readback["content"])[1]))

    def test_hashed_image_upload_name_distinguishes_images_with_empty_alt(self):
        filename = "a" * 64 + ".png"
        expected = element(f'<img path="@./assets/{filename}"/>')
        uploaded = f'<img id="i1" src="uploadedAsset" name="{filename}" caption="&#xA;"/>'
        self.assertTrue(same(expected, element(uploaded)))
        self.assertFalse(same(expected, element(uploaded.replace("a" * 64, "b" * 64))))
        no_name = element('<img id="i1" src="uploadedAsset"/>')
        self.assertFalse(same(expected, no_name))
        self.assertTrue(possible_duplicate(expected, no_name))
        self.assertFalse(possible_duplicate(expected, element(uploaded.replace("a" * 64, "b" * 64))))

    def test_swapped_resources_without_names_cannot_be_confirmed(self):
        expected = [element(f'<img path="@./assets/{letter * 64}.png"/>') for letter in "ab"]
        ordered = elements(f'<img src="assetA" name="{"a" * 64}.png"/>'
                           f'<img src="assetB" name="{"b" * 64}.png"/>')
        swapped = elements('<img src="assetB"/><img src="assetA"/>')
        self.assertTrue(all(same(want, have) for want, have in zip(expected, ordered)))
        self.assertFalse(any(same(want, have) for want, have in zip(expected, swapped)))
        self.assertTrue(all(possible_duplicate(want, have) for want, have in zip(expected, swapped)))

    def test_hashed_image_name_resolves_from_same_sidecar_as_its_token(self):
        filename = "c" * 64 + ".png"
        expected = element(f'<img path="@./assets/{filename}"/>')
        readback = document('<img id="i1" ref="image1"/>',
                            reference_map={"img": {"image1": {"token": "asset_1", "name": filename}}})
        self.assertTrue(same(expected, document_elements(readback)[1]))
        mismatch = {**readback, "content": readback["content"].replace('ref="image1"',
                                                                    'src="asset_2" ref="image1"')}
        self.assertFalse(same(expected, document_elements(mismatch)[1]))


class DiffTest(unittest.TestCase):
    def test_preserve_original_widget_and_report_guarded_text_and_link_change(self):
        baseline = document('<p id="p1">原正文</p><img id="i1" token="chart1" caption="情景"/>')
        latest = document('<p id="p1">更新至 <b>2 份</b>，<a href="https://example.org/a(b)">见说明</a>。</p>'
                          '<img id="i1" token="chart1" caption="情景"/>', 4)
        original_picture = '![情景](visualize:exampleChart "提示文本")'
        original = source(f"原正文\n\n{original_picture}", ["p1", "i1"],
                          assets=[{"markdown": original_picture}],
                          warnings=["Interactive visualization flattened to PNG (saved state)"])
        report = diff(baseline, latest, [original])
        self.assertFalse(report["warnings"])
        change, = report["changes"]
        self.assertEqual(change["kind"], "replace")
        self.assertEqual(change["block_id"], "source-block")
        self.assertEqual(change["expected_hash"], "source-hash")
        self.assertEqual(change["old_markdown"], original["markdown"])
        self.assertEqual(change["new_markdown"],
                         f"更新至 **2 份**，[见说明](<https://example.org/a(b)>)。\n\n{original_picture}")

    def test_review_preserves_internal_link_in_unchanged_part_of_same_source_block(self):
        baseline = document('<p id="p1">详见原理</p><p id="p2">原值 3</p>')
        latest = document('<p id="p1">详见原理</p><p id="p2">新值 4</p>', 4)
        markdown = "详见[原理](#原理)\n\n原值 3"
        original = source(markdown, ["p1", "p2"],
                          warnings=["Internal or relative link is retained as text in Feishu"])
        change, = diff(baseline, latest, [original])["changes"]
        self.assertEqual(change["kind"], "review")
        self.assertIsNone(change["new_markdown"])
        self.assertEqual(change["old_markdown"], markdown)
        self.assertEqual(change["remote_blocks"][1]["text"], "新值 4")
        self.assertIn("保留原链接", change["reason"])

    def test_table_edits_suggest_markdown_with_one_header_and_safe_pipe(self):
        body = ('<table id="tab"><thead><tr><th>名称</th><th>值</th></tr></thead>'
                '<tbody><tr><td>乙</td><td>10 | 20</td></tr></tbody></table>')
        result = diff(document(body), document(body.replace("10 | 20", "10 | 30"), 4),
                      [source("| 名称 | 值 |", ["tab"])])
        change, = result["changes"]
        self.assertEqual(change["new_markdown"], "| 名称 | 值 |\n| --- | --- |\n| 乙 | 10 \\| 30 |")

    def test_table_keeps_column_alignment_and_cell_links(self):
        body = ('<table id="tab"><thead><tr><th>组别</th><th><p align="right">数量</p></th></tr></thead>'
                '<tbody><tr><td><p><a href="https://example.org/a">甲</a></p></td>'
                '<td><p align="right">12</p></td></tr></tbody></table>')
        result = diff(document(body), document(body.replace(">12<", ">14<"), 4),
                      [source("| 组别 | 数量 |\n| --- | ---: |\n| 甲 | 12 |", ["tab"])])
        change, = result["changes"]
        self.assertEqual(change["new_markdown"],
                         "| 组别 | 数量 |\n| --- | ---: |\n| [甲](<https://example.org/a>) | 14 |")

    def test_replace_heading_but_block_unsafe_links(self):
        before = document('<h2 id="h1">旧标题</h2>')
        block = source("## 旧标题", ["h1"])
        after = document('<h2 id="h1">新标题</h2>', 4)
        self.assertEqual(diff(before, after, [block])["changes"][0]["new_markdown"], "## 新标题")
        unsafe = document('<h2 id="h1"><a href="javascript:alert(1)">新标题</a></h2>', 4)
        change, = diff(before, unsafe, [block])["changes"]
        self.assertEqual(change["kind"], "review")
        self.assertIsNone(change["new_markdown"])

    def test_insertion_deletion_and_reorder_report_locations(self):
        original = document('<p id="p1">甲</p><p id="p2">乙</p><p id="p3">丙</p>')
        changed = document('<p id="p3">丙</p><p id="n1">新段</p><p id="p1">甲</p>', 4)
        blocks = [source("甲", ["p1"]), source("乙", ["p2"]), source("丙", ["p3"])]
        report = diff(original, changed, blocks)
        self.assertEqual(report["changes"][0]["kind"], "structure")
        self.assertEqual(report["changes"][0]["removed"][0]["text"], "乙")
        self.assertEqual(report["changes"][0]["inserted"][0]["text"], "新段")
        self.assertEqual(report["changes"][1]["kind"], "review")
        self.assertTrue(report["warnings"])

    def test_outside_range_change_is_reported_without_rewrite(self):
        original = document('<p id="out">保留</p><p id="in">同步</p>')
        changed = document('<p id="out">更新原文</p><p id="in">同步</p><p id="extra">其他段落</p>', 4)
        report = diff(original, changed, [source("同步", ["in"])])
        self.assertEqual(report["changes"], [])
        self.assertEqual(len(report["warnings"]), 1)
        self.assertEqual(report["outside_changes"][0]["before"]["text"], "保留")
        self.assertEqual(report["outside_changes"][0]["after"]["text"], "更新原文")
        self.assertEqual(report["outside_changes"][1]["after"]["text"], "其他段落")

    def test_move_across_an_outside_anchor_is_reported(self):
        original = document('<p id="outside">已有</p><p id="p1">甲</p><p id="p2">乙</p>')
        changed = document('<p id="p1">甲</p><p id="outside">已有</p><p id="p2">乙</p>', 4)
        report = diff(original, changed, [source("甲", ["p1"]), source("乙", ["p2"])])
        self.assertEqual(report["changes"][0]["kind"], "structure")

    def test_replaced_picture_never_overwrites_original_page_reference(self):
        before = document('<img id="i1" token="oldAsset"/>')
        after = document('<img id="i1" token="otherAsset"/>', 4)
        markdown = "![](library-file:originalAsset)"
        block = source(markdown, ["i1"], assets=[{"markdown": markdown}])
        change, = diff(before, after, [block])["changes"]
        self.assertEqual(change["old_markdown"], markdown)
        self.assertEqual(change["kind"], "review")
        self.assertIsNone(change["new_markdown"])
        self.assertNotIn("otherAsset", str(change))

    def test_wrong_document_and_stale_or_mismatched_snapshot(self):
        original = document('<p id="p1">甲</p>')
        block = source("甲", ["p1"])
        with self.assertRaises(ValueError):
            diff(original, {**original, "document_id": "otherDoc"}, [block])
        with self.assertRaises(ValueError):
            diff(original, {**original, "revision_id": 2}, [block])
        with self.assertRaises(ValueError):
            diff(original, original, [source("甲", ["missing"])])

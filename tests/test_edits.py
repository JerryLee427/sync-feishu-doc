import unittest

from feishu_sync.edits import plan


def snapshot(content):
    return {"content": '<title id="title">测试</title>' + content}


def block(source_id, xml, ids=(), revision=1):
    return {"id": source_id, "hash": str(revision), "markdown": f"{source_id}@{revision}",
            "xml": xml, "remote_ids": list(ids)}


def manifest(*blocks):
    return {"blocks": list(blocks)}


class EditPlanTest(unittest.TestCase):
    def test_multiple_cells_with_identical_old_text_and_unchanged_rich_cell(self):
        header = "<thead><tr><th><p>项目</p></th><th><p>数量</p></th></tr></thead>"
        link = '<a href="https://example.org/"><b>资料</b></a>'
        body = (f'<tbody><tr><td><p>{link}</p></td><td><p align="right">8</p></td></tr>'
                '<tr><td><p>8</p></td><td><p align="right">8</p></td></tr></tbody>')
        before = "<table>" + header + body + "</table>"
        after = before.replace('<p align="right">8</p>', '<p align="right">12</p>', 1)
        after = after.replace('<p>8</p>', '<p>11</p>', 1)
        remote = ('<table id="t1"><colgroup><col width="120"/><col width="80"/></colgroup>'
                  '<thead><tr><th><p id="head1">项目</p></th><th><p id="head2">数量</p></th></tr></thead>'
                  f'<tbody><tr><td vertical-align="top"><p id="link1">{link}</p></td>'
                  '<td><p id="firstNumber" align="right">8</p></td></tr>'
                  '<tr><td><p id="secondLabel">8</p></td>'
                  '<td><p id="secondNumber" align="right">8</p></td></tr></tbody></table>')
        result = plan(snapshot(remote), manifest(block("source", before, ["t1"])),
                      manifest(block("source", after, revision=2)))
        self.assertEqual(result, [
            {"block_id": "firstNumber", "source_id": "source", "before": "8", "after": "12"},
            {"block_id": "secondLabel", "source_id": "source", "before": "8", "after": "11"},
        ])

    def test_headings_paragraphs_and_unchanged_formatted_neighbors(self):
        before = "<h2>旧 &amp; 版本</h2><p>随附说明</p><p><b>保留</b></p>"
        after = "<h2>新 &amp; 版本</h2><p>另有说明</p><p><b>保留</b></p>"
        remote = ('<h2 id="h1">旧 &amp; 版本</h2>'
                  '<p id="p1">随附说明</p><p id="p2"><b>保留</b></p>')
        self.assertEqual(plan(snapshot(remote), manifest(block("one", before, ["h1", "p1", "p2"])),
                              manifest(block("one", after, revision=2))), [
            {"block_id": "h1", "source_id": "one", "before": "旧 & 版本", "after": "新 & 版本"},
            {"block_id": "p1", "source_id": "one", "before": "随附说明", "after": "另有说明"},
        ])

    def test_leaves_unchanged_images_at_original_ids(self):
        digest = "a" * 64 + ".png"
        image = f'<img path="@./assets/{digest}" caption="图"/>'
        remote = f'<p id="p1">旧</p><img src="file1" id="i1" caption="图" name="{digest}"/>'
        previous = manifest(block("one", "<p>旧</p>" + image, ["p1", "i1"]))
        fresh = manifest(block("one", "<p>新</p>" + image, revision=2))
        self.assertEqual(plan(snapshot(remote), previous, fresh),
                         [{"block_id": "p1", "source_id": "one", "before": "旧", "after": "新"}])
        wrong = manifest(block("one", "<p>新</p>" + image.replace("图", "新版图"), revision=2))
        with self.assertRaises(ValueError):
            plan(snapshot(remote), previous, wrong)

    def test_format_rich_content_blank_and_structure_changes_reject_whole_plan(self):
        before = '<p>常规</p><p><b>强调</b><a href="https://example.org/">链接</a></p>'
        remote = '<p id="p1">常规</p><p id="p2"><b>强调</b><a href="https://example.org/">链接</a></p>'
        previous = manifest(block("both", before, ["p1", "p2"]))
        for after in (
            before.replace("常规", "  "),
            before.replace("<p>常规</p>", '<p align="right">常规</p>'),
            before.replace("<p>常规</p>", '<h2>常规</h2>'),
            before.replace("常规", "告示").replace("强调", "变化"),
            before.replace("常规", "告示").replace("example.org", "example.com"),
            before.replace("常规", "告示").replace("链接", "新标签"),
            before.replace("常规", "告示").replace("<b>强调</b>", "<em>强调</em>"),
            before.replace("常规", "告示").replace('<p><b>强调</b>', '<p>富文本<b>强调</b>'),
            before + "<p>增补</p>",
            "<p>常规</p>",
        ):
            with self.subTest(after=after), self.assertRaises(ValueError):
                plan(snapshot(remote), previous, manifest(block("both", after, revision=2)))

    def test_rejects_changed_rich_table_cell_in_otherwise_editable_table(self):
        before = ("<table><tbody><tr><td><p><b>强调</b></p></td>"
                  "<td><p>1</p></td></tr></tbody></table>")
        remote = ('<table id="t1"><tbody><tr><td><p id="p1"><b>强调</b></p></td>'
                  '<td><p id="p2">1</p></td></tr></tbody></table>')
        updated = before.replace("强调", "修改").replace(">1<", ">2<")
        with self.assertRaises(ValueError):
            plan(snapshot(remote), manifest(block("table", before, ["t1"])),
                 manifest(block("table", updated, revision=2)))

    def test_rejects_table_row_reorder(self):
        first = "<tr><td><p>甲</p></td></tr>"
        second = "<tr><td><p>乙</p></td></tr>"
        before = f"<table><tbody>{first + second}</tbody></table>"
        remote = ('<table id="ta"><tbody><tr><td><p id="p1">甲</p></td></tr>'
                  '<tr><td><p id="p2">乙</p></td></tr></tbody></table>')
        for rows in (second + first, second + first.replace("甲", "丙")):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                plan(snapshot(remote), manifest(block("ta", before, ["ta"])),
                     manifest(block("ta", f"<table><tbody>{rows}</tbody></table>", revision=2)))

    def test_rejects_missing_wrong_and_reused_remote_ids(self):
        remote = '<p id="p1">旧</p><p id="p2">其他</p>'
        fresh = manifest(block("one", "<p>新</p>", revision=2))
        for ids in ([], ["nonexistent"], ["p2"], ["p1", "p1"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                plan(snapshot(remote), manifest(block("one", "<p>旧</p>", ids)), fresh)
        with self.assertRaises(ValueError):
            plan(snapshot(remote.replace('id="p2"', 'id="p1"')),
                 manifest(block("one", "<p>旧</p>", ["p1"])), fresh)
        with self.assertRaises(ValueError):
            plan(snapshot(remote), manifest(block("missing", "<p>旧</p>", ["p1"])), fresh)

    def test_rejects_missing_or_repeated_table_cell_ids(self):
        before = "<table><tbody><tr><td><p>甲</p></td><td><p>乙</p></td></tr></tbody></table>"
        previous = manifest(block("one", before, ["tab"]))
        fresh = manifest(block("one", before.replace("甲", "新版"), revision=2))
        for id_attrs in (("", ' id="cell2"'), (' id="dup"', ' id="dup"')):
            remote = (f'<table id="tab"><tbody><tr><td><p{id_attrs[0]}>甲</p></td>'
                      f'<td><p{id_attrs[1]}>乙</p></td></tr></tbody></table>')
            with self.subTest(id_attrs=id_attrs), self.assertRaises(ValueError):
                plan(snapshot(remote), previous, fresh)

    def test_rejects_displaced_anchors_even_when_past_text_matches(self):
        remote = '<p id="p1">8</p><p id="p2">8</p>'
        previous = manifest(block("one", "<p>8</p>", ["p2"]), block("two", "<p>8</p>", ["p1"]))
        fresh = manifest(block("one", "<p>10</p>", revision=2), block("two", "<p>8</p>"))
        with self.assertRaises(ValueError):
            plan(snapshot(remote), previous, fresh)

    def test_rejects_content_move_between_unchanged_markdown_line_ids(self):
        p1, p2 = "lines:1-1", "lines:3-3"
        previous = manifest(block(p1, "<p>原理</p>", ["p1"]), block(p2, "<p>结果</p>", ["p2"]))
        remote = snapshot('<p id="p1">原理</p><p id="p2">结果</p>')
        for ending in ("原理", "修订后的原理"):
            with self.subTest(ending=ending), self.assertRaisesRegex(ValueError, "重排"):
                fresh = manifest(block(p1, "<p>结果</p>", revision=2),
                                 block(p2, f"<p>{ending}</p>", revision=2))
                plan(remote, previous, fresh)

    def test_allows_single_edit_to_existing_value_and_multiple_duplicate_values(self):
        p1, p2, p3 = "lines:1-1", "lines:3-3", "lines:5-5"
        previous = manifest(block(p1, "<p>原值</p>", ["p1"]), block(p2, "<p>同值</p>", ["p2"]),
                            block(p3, "<p>同值</p>", ["p3"]))
        remote = snapshot('<p id="p1">原值</p><p id="p2">同值</p><p id="p3">同值</p>')
        fresh = manifest(block(p1, "<p>同值</p>", revision=2), block(p2, "<p>同值</p>"),
                         block(p3, "<p>同值</p>"))
        self.assertEqual([item["block_id"] for item in plan(remote, previous, fresh)], ["p1"])
        fresh["blocks"][1] = block(p2, "<p>不同值</p>", revision=2)
        self.assertEqual([item["block_id"] for item in plan(remote, previous, fresh)], ["p1", "p2"])

    def test_same_source_returns_empty_and_unprojected_edits_are_rejected(self):
        before = manifest(block("one", "<p>旧</p>", ["p1"]))
        remote = snapshot('<p id="p1">旧</p>')
        self.assertEqual(plan(remote, before, before), [])
        with self.assertRaises(ValueError):
            plan(remote, before, manifest(block("one", "<p>旧</p>", revision=2)))

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const applyPage = Function(readFileSync(path.join(__dirname, "../skills/feishu-sync/patch.js"), "utf8"))();
const pageId = "page_synthetic";
const block = (id, markdown, kind = "markdown") => ({id, hash: `hash-${id}`, markdown, kind});
const paragraph = block("paragraph", "复核日期为 1 月 3 日。");
const heading = block("heading", "## 初次复核");
const table = block("table", ["| 样品 | 状态 |", "| --- | --- |", "| 甲 | 待审 |", "| **乙** | 待审 |"].join("\n"));
const snapshot = (blocks, content = {}, metadata = {}) => ({
  content: {page_id: pageId, schema_version: 2, title: "合成测试", title_hash: "heading-hash", blocks, ...content},
  metadata: {page_id: pageId, stream_kind: "content", ...metadata},
});
const update = (block, next) => ({block_id: block.id, expected_hash: block.hash, old: block.markdown, new: next});
const receipt = targets => ({structuredContent: {operation_results: targets.map((target, operation_index) => ({
  operation_index, affected_blocks: [{block_id: target.block_id, hash: `new-${target.expected_hash}`}], created_block_ids: [],
}))}});
function mock(result) {
  const calls = [];
  const invoke = method => async request => {
    calls.push({method, request});
    return result ? result(request) : receipt(request.changes ?? request.operations);
  };
  return {calls, tools: {
    mcp__codex_apps__chatgpt_space_patch_page: invoke("patch"),
    mcp__codex_apps__chatgpt_space_edit_page: invoke("edit"),
  }};
}

test("patches exactly the observed block on the normal stream", async () => {
  const {calls, tools} = mock();
  const page = snapshot([paragraph, heading], {through_sequence: 12});
  const plan = [update(paragraph, "复核日期为 1 月 4 日。")];
  const original = structuredClone(page);
  assert.deepEqual(await applyPage({tools, page, plan}), {status: "applied"});
  assert.deepEqual(calls, [{method: "patch", request: {page_id: pageId, stream_kind: "content", changes: [{
    block_id: paragraph.id, expected_hash: paragraph.hash,
    replacements: [{old: paragraph.markdown, new: plan[0].new}],
  }]}}]);
  assert.deepEqual(page, original);
});

test("patches same-level headings with no invented stream when it was omitted", async () => {
  const {calls, tools} = mock();
  const page = snapshot([heading], {}, {stream_kind: undefined});
  assert.equal((await applyPage({tools, page, plan: [update(heading, "## 第二次复核")]})).status, "applied");
  assert.equal(Object.hasOwn(calls[0].request, "stream_kind"), false);
});

test("patches complete changed table rows with the exact table Markdown guard", async () => {
  const {calls, tools} = mock();
  const next = table.markdown.replace("甲 | 待审", "甲 | 已审").replace("**乙** | 待审", "**乙** | 复核中");
  assert.equal((await applyPage({tools, page: snapshot([table]), plan: [update(table, next)]})).status, "applied");
  assert.deepEqual(calls[0].request.changes[0], {block_id: table.id, expected_hash: table.hash,
    expected_table_markdown: table.markdown, replacements: [
      {old: "| 甲 | 待审 |", new: "| 甲 | 已审 |"},
      {old: "| **乙** | 待审 |", new: "| **乙** | 复核中 |"},
    ]});
});

test("updates two ordinary blocks only in one atomic guarded request", async () => {
  const {calls, tools} = mock();
  const page = snapshot([paragraph, heading], {through_sequence: 8});
  const plan = [update(paragraph, "复核日期为 1 月 4 日。"), update(heading, "## 第二次复核")];
  assert.equal((await applyPage({tools, page, plan})).status, "applied");
  assert.deepEqual(calls, [{method: "edit", request: {page_id: pageId, stream_kind: "content", base_sequence: 8,
    operations: plan.map(item => ({op: "replace_block_markdown", block_id: item.block_id, expected_hash: item.expected_hash,
      markdown: item.new}))}}]);
});

test("rejects a plan requiring unsafe partial or unguarded changes", async () => {
  const {calls, tools} = mock();
  const a = update(paragraph, "复核日期为 1 月 4 日。");
  const b = update(heading, "## 第二次复核");
  const c = update(table, table.markdown.replace("甲 | 待审", "甲 | 已审"));
  assert.equal((await applyPage({tools, page: snapshot([paragraph, heading]), plan: [a, b]})).reason, "atomic_edit_unavailable");
  assert.equal((await applyPage({tools, page: snapshot([paragraph, table], {through_sequence: 1}),
    plan: [a, c]})).reason, "atomic_edit_unavailable");
  assert.equal(calls.length, 0);
});

test("rejects stale, repeated or cross-Page plan inputs before any write", async () => {
  const {calls, tools} = mock();
  const instruction = block("instruction", "Existing instructions.", "agent_instructions");
  const valid = update(paragraph, "复核日期为 1 月 4 日。");
  const page = snapshot([paragraph, instruction], {through_sequence: 3});
  for (const plan of [[], [valid, valid], [valid, update(instruction, "Different instructions.")],
    [{...valid, old: "stale text"}], [{...valid, expected_hash: "stale"}], [{...valid, block_id: "foreign"}],
    [{...valid, page_id: "page_elsewhere"}], [{...valid, new: valid.old}], [{...valid, new: " "}]]) {
    assert.equal((await applyPage({tools, page, plan})).status, "review_required");
  }
  assert.equal(calls.length, 0);
});

test("rejects malformed, selected, native-artifact and scratch snapshots", async () => {
  const {calls, tools} = mock();
  const plan = [update(paragraph, "复核日期为 1 月 4 日。")];
  const complete = snapshot([paragraph]);
  for (const page of [undefined, {content: null}, {...complete, view: "excerpts"},
    {...complete, selection: {whole_page_complete: false}}, {...complete, block_excerpts: []},
    snapshot([paragraph], {}, {document_type: "granola_document"}), snapshot([paragraph], {}, {stream_kind: "scratch"}),
    snapshot([paragraph], {}, {page_id: "page_other"}), snapshot([paragraph], {title_hash: ""}),
    snapshot([paragraph, paragraph])]) {
    assert.equal((await applyPage({tools, page, plan})).reason, "invalid_page_snapshot");
  }
  assert.equal(calls.length, 0);
});

test("rejects changes to Markdown structure and ambiguous table rows", async () => {
  const {calls, tools} = mock();
  for (const [target, next] of [
    [paragraph, "两段\n\n正文"], [paragraph, "* 清单"], [paragraph, "---"], [paragraph, "## 标题"],
    [heading, "### 新层级"], [paragraph, "[超链接](https://example.test)"], [paragraph, "https://example.test"],
    [paragraph, "复核口径 $x + y$"],
    [table, table.markdown.replace("状态", "阶段")], [table, table.markdown + "\n| 丙 | 待审 |"],
    [table, table.markdown.replace("甲 | 待审", "甲 | 待审 | 新列")],
    [table, table.markdown.replace("甲 | 待审", "甲 | **已审**")],
    [block("table", table.markdown + "\n| 甲 | 待审 |"), table.markdown.replace("甲 | 待审", "甲 | 已审") + "\n| 甲 | 待审 |"],
  ]) {
    assert.equal((await applyPage({tools, page: snapshot([target]), plan: [update(target, next)]})).reason,
      "unsupported_markdown_change");
  }
  assert.equal(calls.length, 0);
});

test("uses the UTF-8 edit budget and rejects invalid Unicode", async () => {
  const {calls, tools} = mock();
  const large = block("large", "汉".repeat(50000));
  assert.equal((await applyPage({tools, page: snapshot([large]), plan: [update(large, "字".repeat(50000))]})).reason,
    "edit_size_exceeded");
  assert.equal((await applyPage({tools, page: snapshot([paragraph]), plan: [update(paragraph, "单独\ud800代理项")]})).reason,
    "invalid_markdown_encoding");
  assert.equal(calls.length, 0);
});

test("classifies no-ops, conflicts, indeterminate saves and malformed receipts without retrying", async () => {
  const run = async (result, status, reason) => {
    const {calls, tools} = mock(result);
    const actual = await applyPage({tools, page: snapshot([paragraph]), plan: [update(paragraph, "复核日期待定。")]});
    assert.deepEqual(actual, {status, reason});
    assert.equal(calls.length, 1);
  };
  await run(() => ({structuredContent: {operation_results: [{operation_index: 0, status: "applied",
    affected_blocks: [], created_block_ids: [], ignored_reason: "block_deleted"}]}}), "ignored", "block_deleted");
  await run(() => ({isError: true, structuredContent: {error: {code: "edit_conflict", commit_status: "not_committed"}}}),
    "rejected", "edit_conflict");
  await run(() => ({structuredContent: {error: {code: "edit_conflict", commit_status: "unknown"}}}),
    "unknown", "write_outcome_unknown");
  await run(() => { throw Error("timeout"); }, "unknown", "write_outcome_unknown");
  await run(() => ({structuredContent: {operation_results: []}}), "unknown", "invalid_write_receipt");
  await run(() => receipt([{block_id: "foreign", expected_hash: "hash-foreign"}]), "unknown", "unconfirmed_operation_results");
});

test("an atomic receipt with mixed outcomes requires reconciliation", async () => {
  const {calls, tools} = mock(request => {
    const result = receipt(request.operations);
    result.structuredContent.operation_results[1] = {operation_index: 1, ignored_reason: "block_deleted",
      affected_blocks: [], created_block_ids: []};
    return result;
  });
  const page = snapshot([paragraph, heading], {through_sequence: 2});
  const plan = [update(paragraph, "复核日期待定。"), update(heading, "## 第二次复核")];
  assert.deepEqual(await applyPage({tools, page, plan}), {status: "unknown", reason: "unconfirmed_operation_results"});
  assert.equal(calls.length, 1);
});

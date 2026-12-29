const assert = require("node:assert/strict");
const {createHash} = require("node:crypto");
const fs = require("node:fs/promises");
const path = require("node:path");
const test = require("node:test");

const projectDir = path.resolve(__dirname, "..");
const pageId = "page_export_fixture";
const imageRef = "library-file:fixture_image";
const chartRef = "visualize:fixture_chart";
const png = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR8sAAAAASUVORK5CYII=",
  "base64",
);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const digest = bytes => createHash("sha256").update(bytes).digest("hex");

async function fixture(t, blocks, assets) {
  const code = await fs.readFile(path.join(projectDir, "skills/feishu-sync/export.js"), "utf8");
  const exportPage = Function(code)();
  const parent = await fs.mkdtemp("/tmp/feishu-pages-export-test-");
  t.after(() => fs.rm(parent, {recursive: true, force: true}));
  const outDir = path.join(parent, "snapshot");
  const readRefs = [];
  const state = {page_id: pageId, title: "合成文档", title_hash: "title-hash", blocks};
  const tools = {
    async mcp__codex_apps__chatgpt_space_read_page({page_id}) {
      assert.equal(page_id, pageId);
      return {structuredContent: {content: state, metadata: {current_sequence: 5}}};
    },
    // Stub the Python parser's list of resolved image destinations.
    async exec_command() {
      return {exit_code: 0, output: JSON.stringify([...assets.keys()])};
    },
    async mcp__codex_apps__chatgpt_space_read_page_reference({page_id, reference, cursor}) {
      assert.equal(page_id, pageId);
      readRefs.push([reference, cursor]);
      return assets.get(reference)(cursor);
    },
    async mcp__node_repl__js({code}) {
      // Run the generated local file operation with the same per-call size bound.
      assert.ok(Buffer.byteLength(code) <= 64_000, "Node REPL request is too large");
      let output;
      await new AsyncFunction("nodeRepl", code)({
        cwd: projectDir,
        write(text) { output = text; },
      });
      return {content: [{type: "text", text: output}]};
    },
  };
  return {run: () => exportPage({tools, pageId, outDir, projectDir}), outDir, readRefs};
}

function imageResponse(sha256 = digest(png)) {
  return {
    structuredContent: {
      page_id: pageId, reference: imageRef, kind: "image",
      mime_type: "image/png", byte_size: png.length, sha256,
    },
    content: [{type: "image", mimeType: "image/png", data: png.toString("base64")}],
  };
}

test("exports ordered multilingual blocks and complete paged assets", async t => {
  const blocks = [
    {id: "a", hash: "h-a", kind: "markdown", markdown: "汉🙂".repeat(20_000)},
    {id: "b", hash: "h-b", kind: "markdown", markdown: "![](library-file\\:fixture_image)"},
    {id: "c", hash: "h-c", kind: "markdown", markdown: "![图](visualize:fixture_chart)",
      metadata: {visualization_state: {modelContent: {round: 2}}}},
  ];
  // The emoji straddles the bridge's initial 48 KiB chunk boundary.
  const chart = "<div>" + "a".repeat(48 * 1024 - 6) + "🙂" + "汉".repeat(10_000) + "</div>";
  const chartBytes = Buffer.from(chart);
  const chartDigest = digest(chartBytes);
  const pageBreak = 5_000;
  const assets = new Map([
    [imageRef, () => imageResponse()],
    [chartRef, cursor => ({
      structuredContent: {
        page_id: pageId, reference: chartRef, kind: "text", mime_type: "text/html",
        text_representation: "source", byte_size: chartBytes.length, sha256: chartDigest,
        text: cursor ? chart.slice(pageBreak) : chart.slice(0, pageBreak),
        next_cursor: cursor ? null : "next",
      },
    })],
  ]);
  const {run, readRefs} = await fixture(t, blocks, assets);
  const result = await run();
  const snapshot = JSON.parse(await fs.readFile(result.source, "utf8"));
  const folder = path.dirname(result.source);
  assert.deepEqual(snapshot.content.blocks, blocks);
  assert.equal(snapshot.metadata.current_sequence, 5);
  assert.equal(snapshot.content.through_sequence, undefined);
  assert.deepEqual([result.blocks, result.assets, result.version], [3, 2, 5]);
  assert.deepEqual(await fs.readFile(path.join(folder, "assets/fixture_image.png")), png);
  assert.deepEqual(await fs.readFile(path.join(folder, "assets/fixture_chart.html")), chartBytes);
  assert.deepEqual(readRefs, [[imageRef, undefined], [chartRef, undefined], [chartRef, "next"]]);
});

test("an asset digest mismatch cannot publish page.json", async t => {
  const blocks = [{id: "b", hash: "h-b", kind: "markdown", markdown: "![](library-file:fixture_image)"}];
  const {run, outDir} = await fixture(t, blocks, new Map([[imageRef, () => imageResponse("0".repeat(64))]]));
  await assert.rejects(run, /SHA-256/);
  await assert.rejects(fs.stat(path.join(outDir, "page.json")), {code: "ENOENT"});
});

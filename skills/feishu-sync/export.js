// Run this trusted repository source as Function(source)() in Codex Code Mode.
// The returned function accepts the Code Mode tools, a Page ID and a new output directory.
return async function exportPage({tools, pageId, outDir, projectDir, snapshot}) {
  const chunkSize = 48 * 1024; // divisible by four for base64; below Node REPL's request limit
  const imageTypes = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"};
  const nativeImage = /^(library-file|project-file|visualize):([A-Za-z0-9][A-Za-z0-9_-]{0,254})(?:#display=(?:minimal|full))?$/;
  const quote = value => "'" + value.replace(/'/g, "'\\''") + "'";
  const serialize = input => JSON.stringify(JSON.stringify(input));
  const local = async (input, body) => {
    const result = await tools.mcp__node_repl__js({
      title: "保存并校验 Pages 本地快照",
      code: `{
        const fs = await import("node:fs/promises");
        const path = await import("node:path");
        const {createHash} = await import("node:crypto");
        const input = JSON.parse(${serialize(input)});
        const run = async () => { ${body} };
        nodeRepl.write(JSON.stringify(await run()));
      }`,
    });
    if (result.isError || !result.content?.[0]?.text) {
      throw Error("本地 Pages 快照文件操作失败，请检查输出目录与写入权限。");
    }
    return JSON.parse(result.content[0].text);
  };
  const save = async (file, body, encoding, expected) => {
    for (let start = 0; start < body.length || start === 0;) {
      let end = Math.min(start + chunkSize, body.length);
      const args = () => ({file, chunk: body.slice(start, end), encoding, first: start === 0});
      if (encoding === "utf8") {
        // URI percent encoding provides the byte count even on a V8 without TextEncoder.
        while (encodeURIComponent(serialize(args())).replace(/%../g, "x").length > 56000) {
          end = start + Math.floor((end - start) / 2);
        }
        if (end < body.length && /[\uD800-\uDBFF]/.test(body[end - 1])) end--;
      }
      await local(args(), `
        const bytes = Buffer.from(input.chunk, input.encoding);
        await fs.writeFile(input.file, bytes, {flag: input.first ? "wx" : "a", mode: 0o600});
        return true;
      `);
      if (end === body.length) break;
      start = end;
    }
    if (expected) {
      const intact = await local({file, size: expected.byte_size, sha256: expected.sha256}, `
        const bytes = await fs.readFile(input.file);
        return bytes.length === input.size &&
          createHash("sha256").update(bytes).digest("hex") === input.sha256;
      `);
      if (!intact) throw Error("Pages 附件的长度或 SHA-256 与读取结果不一致。");
    }
  };

  if (typeof pageId !== "string" || !pageId || /[\x00-\x20\x7f]/.test(pageId)) {
    throw Error("请传入确切的 Pages 文档 ID。");
  }
  if (typeof outDir !== "string" || !outDir.startsWith("/") || /[\x00-\x1f\x7f]/.test(outDir)) {
    throw Error("输出目录应为绝对路径，并且尚未创建。");
  }
  if (projectDir !== undefined && (typeof projectDir !== "string" || !projectDir.startsWith("/") ||
      /[\x00-\x1f\x7f]/.test(projectDir))) {
    throw Error("项目根目录应为绝对路径。");
  }

  // The foreground watcher can pass the exact full snapshot it just read.
  if (snapshot === undefined) {
    let response = await tools.mcp__codex_apps__chatgpt_space_read_page({page_id: pageId});
    if (response.structuredContent?.error?.code === "page_read_selection_required") {
      response = await tools.mcp__codex_apps__chatgpt_space_read_page({page_id: pageId, view: "full"});
    }
    if (!response.isError) snapshot = response.structuredContent;
  }
  const content = snapshot?.content;
  if (snapshot?.error || snapshot?.selection || snapshot?.excerpt_selection ||
      (snapshot?.metadata?.document_type && snapshot.metadata.document_type !== "page") ||
      (snapshot?.metadata?.stream_kind && snapshot.metadata.stream_kind !== "content") ||
      content?.page_id !== pageId || typeof content.title !== "string" || !Array.isArray(content.blocks) ||
      content.blocks.some(block => !block || typeof block.id !== "string" || !block.id ||
        typeof block.hash !== "string" || !block.hash || typeof block.markdown !== "string" ||
        !["markdown", "agent_instructions"].includes(block.kind)) ||
      new Set(content.blocks.map(block => block.id)).size !== content.blocks.length) {
    throw Error("Pages 未返回指定文档的完整正文块。");
  }
  const {current_sequence, projection_through_sequence, url} = snapshot.metadata ?? {};
  const {markdown, ...canonical} = content; // Full view may additionally duplicate the entire body.

  const {directory, project} = await local({outDir, projectDir}, `
    const {outDir} = input;
    if (path.normalize(outDir) !== outDir || outDir.endsWith("/")) throw Error("Invalid output path");
    const parent = await fs.realpath(path.dirname(outDir));
    const project = await fs.realpath(input.projectDir ?? nodeRepl.cwd);
    const roots = [path.join(project, ".feishu-sync"), await fs.realpath("/tmp")];
    if (!roots.some(root => parent === root || parent.startsWith(root + path.sep))) {
      throw Error("Output must be under the project .feishu-sync/ or system /tmp/");
    }
    const dir = path.join(parent, path.basename(outDir));
    await fs.mkdir(dir, {mode: 0o700});
    await fs.mkdir(path.join(dir, "assets"), {mode: 0o700});
    return {directory: dir, project};
  `);
  const pending = directory + "/.page.pending";
  const filename = directory + "/page.json";
  await save(pending, JSON.stringify({
    content: canonical,
    metadata: {current_sequence, projection_through_sequence, url},
  }), "utf8");

  // Use the converter's parser, which resolves quoted destinations, escaped colons,
  // empty alt text and reference-style images without matching literal code examples.
  const findImages = `
import json
import sys
from pathlib import Path
from feishu_sync.source import _parse

snapshot = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
refs = dict.fromkeys(
    node.attrGet("src")
    for block in snapshot["content"]["blocks"] if block["kind"] == "markdown"
    for node in _parse(block["markdown"]).walk() if node.type == "image"
)
print(json.dumps(list(refs)))
`;
  const plan = await tools.exec_command({
    cmd: "uv run --locked --no-cache python -c " + quote(findImages) + " " + quote(pending),
    workdir: project, max_output_tokens: 24000,
  });
  if (plan.exit_code !== 0) throw Error("本地 Pages 导出命令失败，请检查 uv 项目环境。");
  const unique = new Map();
  for (const href of JSON.parse(plan.output)) {
    const match = nativeImage.exec(href);
    if (!match) {
      // The bridge does not fetch remote images or attachments it cannot export.
      throw Error("Pages 正文含无法本地导出的图片引用，请先转换为受支持的 Pages 图片或交互图。");
    }
    const [, scheme, id] = match;
    const key = (scheme === "visualize" ? "html/" : "image/") + id;
    const reference = scheme + ":" + id;
    if (unique.has(key) && unique.get(key).reference !== reference) {
      throw Error("Pages 的两种图片引用共用同一文件名，无法可靠区分。");
    }
    unique.set(key, {scheme, id, reference});
  }

  for (const {scheme, id, reference} of unique.values()) {
    const isChart = scheme === "visualize";
    const read = cursor => tools.mcp__codex_apps__chatgpt_space_read_page_reference({
      page_id: pageId, reference,
      ...(isChart ? {max_text_bytes: 1048576} : {}),
      ...(cursor ? {cursor} : {}),
    });
    const check = result => {
      const view = result.structuredContent;
      if (result.isError || !view || view.error || view.page_id !== pageId ||
          view.reference !== reference || !Number.isSafeInteger(view.byte_size) || view.byte_size <= 0 ||
          view.byte_size > (isChart ? 1048576 : 10485760) ||
          typeof view.sha256 !== "string" || !/^[a-f0-9]{64}$/.test(view.sha256)) {
        throw Error("Pages 图片或交互图无法按指定引用完整读取。");
      }
      return view;
    };
    const result = await read(null);
    const first = check(result);
    if (isChart) {
      const chunks = [];
      const cursors = new Set();
      let part = first;
      for (;;) {
        if (part.kind !== "text" || part.text_representation === "extracted" || typeof part.text !== "string" ||
            part.sha256 !== first.sha256 || part.byte_size !== first.byte_size) {
          throw Error("Pages 交互图源码分页发生变化或不是原始 HTML。");
        }
        chunks.push(part.text);
        if (part.next_cursor == null) break;
        if (typeof part.next_cursor !== "string" || !part.next_cursor ||
            cursors.has(part.next_cursor) || cursors.size >= 10) {
          throw Error("Pages 交互图返回了无效的续页位置。");
        }
        cursors.add(part.next_cursor);
        part = check(await read(part.next_cursor));
      }
      await save(directory + "/assets/" + id + ".html", chunks.join(""), "utf8", first);
      continue;
    }
    const images = (result.content ?? []).filter(item => item.type === "image");
    const image = images[0];
    const suffix = imageTypes[first.mime_type];
    if (first.kind !== "image" || first.next_cursor != null || images.length !== 1 ||
        !suffix || image.mimeType !== first.mime_type || typeof image.data !== "string" ||
        image.data.length !== 4 * Math.ceil(first.byte_size / 3) ||
        !/^[A-Za-z0-9+/]+={0,2}$/.test(image.data)) {
      throw Error("Pages 图片不是完整的 PNG、JPEG、GIF 或 WebP。");
    }
    await save(directory + "/assets/" + id + "." + suffix, image.data, "base64", first);
  }

  // Publish only after all referenced files have passed the integrity check.
  await local({pending, filename}, `
    await fs.link(input.pending, input.filename);
    await fs.unlink(input.pending);
    return true;
  `);
  return {
    source: filename, blocks: content.blocks.length, assets: unique.size,
    version: content.through_sequence ?? current_sequence ?? null,
  };
};

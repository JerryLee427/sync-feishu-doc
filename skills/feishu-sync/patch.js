// Run this trusted repository source as Function(source)() in Codex Code Mode.
// The caller binds the authorized Page, obtains a fresh full read and verifies any write by reading back.
return async function applyPage({tools, page, plan}) {
  const byteLimit = 256 * 1024;
  const review = reason => ({status: "review_required", reason});
  const unknown = reason => ({status: "unknown", reason});
  const identifier = value => typeof value === "string" && !!value && !/[\x00-\x20\x7f]/.test(value);
  const content = page?.content;
  const metadata = page?.metadata;
  if (page?.error || page?.selection || page?.excerpt_selection || page?.block_excerpts ||
      (page?.view !== undefined && !["full", "editing"].includes(page.view)) ||
      (metadata?.stream_kind !== undefined && metadata.stream_kind !== "content") ||
      (metadata?.document_type !== undefined && metadata.document_type !== "page") ||
      !identifier(content?.page_id) || metadata?.page_id !== content.page_id ||
      ![1, 2].includes(content.schema_version) || typeof content.title !== "string" ||
      !identifier(content.title_hash) || !Array.isArray(content.blocks)) {
    return review("invalid_page_snapshot");
  }

  const blocks = new Map();
  for (const block of content.blocks) {
    if (!identifier(block?.id) || blocks.has(block.id) || !identifier(block.hash) ||
        typeof block.markdown !== "string" || !["markdown", "agent_instructions"].includes(block.kind)) {
      return review("invalid_page_snapshot");
    }
    blocks.set(block.id, block);
  }
  if (!Array.isArray(plan) || plan.length < 1 || plan.length > 2) return review("unsupported_plan_size");

  // Automatic edits cover single-line plain text. Preserve any surrounding Markdown exactly.
  const plain = value => !!value.trim() &&
    !/[\\`*_\[\]<>|~&$@\x00-\x1f\x7f\u2028\u2029]|\b(?:https?:\/\/|ftp:\/\/|www\.)/i.test(value);
  const textBlockType = value => {
    const heading = /^(#{1,9} )(?=\S)/.exec(value);
    if (heading) {
      const text = value.slice(heading[1].length);
      return plain(text) && !/(?:^| )#+ *$/.test(text) ? heading[1] : null;
    }
    if (!plain(value) || /^(?:\s|#|[-+](?:\s|$)|\d{1,9}[.)](?:\s|$))/.test(value) || /^-{3,} *$/.test(value)) {
      return null;
    }
    return "paragraph";
  };

  function tableChanges(old, next) {
    const oldRows = old.split("\n");
    const newRows = next.split("\n");
    if (oldRows.length < 3 || oldRows.length !== newRows.length ||
        oldRows[0] !== newRows[0] || oldRows[1] !== newRows[1]) return null;
    const cells = line => line.startsWith("|") && line.endsWith("|") && !line.includes("\\|")
      ? line.split("|").slice(1, -1) : [];
    const separator = cells(oldRows[1]);
    if (!separator.length || separator.some(cell => !/^ *:?-{3,}:? *$/.test(cell))) return null;
    const changes = [];
    let editedCells = 0;
    for (let row = 0; row < oldRows.length; row++) {
      const before = cells(oldRows[row]);
      const after = cells(newRows[row]);
      if (before.length !== separator.length || after.length !== separator.length) return null;
      if (oldRows[row] === newRows[row]) continue;
      for (let col = 0; col < before.length; col++) {
        if (before[col] === after[col]) continue;
        if (!plain(before[col]) || !plain(after[col]) || ++editedCells > 2) return null;
      }
      const first = old.indexOf(oldRows[row]);
      if (old.indexOf(oldRows[row], first + 1) !== -1) return null;
      changes.push({old: oldRows[row], new: newRows[row]});
    }
    return changes.length ? changes : null;
  }

  const changes = [];
  const seen = new Set();
  for (const item of plan) {
    if (!item || Object.keys(item).length !== 4 || !identifier(item.block_id) ||
        seen.has(item.block_id) || !identifier(item.expected_hash) ||
        typeof item.old !== "string" || typeof item.new !== "string" || !item.old.trim() || !item.new.trim() ||
        item.old === item.new || item.old.length > byteLimit || item.new.length > byteLimit) {
      return review("invalid_plan_item");
    }
    const block = blocks.get(item.block_id);
    if (block?.kind !== "markdown" || block.hash !== item.expected_hash || block.markdown !== item.old) {
      return review("block_guard_mismatch");
    }
    seen.add(block.id);
    const target = {block_id: block.id, expected_hash: block.hash};
    const blockType = textBlockType(item.old);
    if (blockType && blockType === textBlockType(item.new)) {
      changes.push({...target, replacements: [{old: block.markdown, new: item.new}]});
      continue;
    }
    const replacements = tableChanges(block.markdown, item.new);
    if (!replacements) return review("unsupported_markdown_change");
    changes.push({...target, expected_table_markdown: block.markdown, replacements});
  }

  const multiple = changes.length > 1;
  const base = content.through_sequence;
  // Literal patches across blocks can partially commit. Replace two ordinary blocks in one guarded atomic batch.
  if (multiple && (!Number.isSafeInteger(base) || base < 0 || changes.some(change => change.expected_table_markdown))) {
    return review("atomic_edit_unavailable");
  }
  const literals = changes.flatMap(change => [change.expected_table_markdown ?? "",
    ...change.replacements.flatMap(replacement => [replacement.old, replacement.new])]);
  // Code Mode does not always expose TextEncoder.
  try {
    const bytes = literals.reduce((total, literal) => total + encodeURIComponent(literal).replace(/%../g, "x").length, 0);
    if (bytes > byteLimit) return review("edit_size_exceeded");
  } catch {
    return review("invalid_markdown_encoding");
  }

  const target = {page_id: content.page_id};
  if (metadata.stream_kind !== undefined) target.stream_kind = metadata.stream_kind;
  const method = multiple ? "mcp__codex_apps__chatgpt_space_edit_page" : "mcp__codex_apps__chatgpt_space_patch_page";
  if (typeof tools?.[method] !== "function") return review("page_write_tool_unavailable");
  const request = multiple ? {
    ...target, base_sequence: base,
    operations: changes.map(change => ({
      op: "replace_block_markdown", block_id: change.block_id, expected_hash: change.expected_hash,
      markdown: change.replacements[0].new,
    })),
  } : {...target, changes};

  let result;
  try {
    result = await tools[method](request);
  } catch {
    return unknown("write_outcome_unknown");
  }
  const receipt = result?.structuredContent;
  const commit = receipt?.error?.commit_status ?? receipt?.commit_status;
  if (commit === "unknown") return unknown("write_outcome_unknown");
  if (receipt?.error || result?.isError) {
    if (commit !== "not_committed") return unknown("write_outcome_unknown");
    return {status: "rejected", reason: receipt?.error?.code === "edit_conflict" ? "edit_conflict" : "write_rejected"};
  }
  if (commit !== undefined && commit !== "committed") return unknown("invalid_write_receipt");
  const operations = receipt?.operation_results;
  if (!Array.isArray(operations) || operations.length !== changes.length) return unknown("invalid_write_receipt");
  const outcomes = operations.map((operation, i) => {
    if (operation?.operation_index !== i || !Array.isArray(operation.affected_blocks) ||
        !Array.isArray(operation.created_block_ids) || operation.created_block_ids.length) return "unknown";
    const [affected] = operation.affected_blocks;
    if (operation.ignored_reason === "block_deleted" && !affected) return "ignored";
    if (operation.status === "rejected" && !affected) return "rejected";
    if (operation.ignored_reason || operation.error_code || operation.rejection_reason ||
        (operation.status !== undefined && operation.status !== "applied") ||
        operation.affected_blocks.length !== 1 || affected?.block_id !== changes[i].block_id ||
        !identifier(affected.hash) || affected.hash === changes[i].expected_hash) return "unknown";
    return "applied";
  });
  if (outcomes.every(status => status === "applied")) return {status: "applied"};
  if (outcomes.every(status => status === "ignored")) return {status: "ignored", reason: "block_deleted"};
  if (outcomes.every(status => status === "rejected")) return {status: "rejected", reason: "write_rejected"};
  return unknown("unconfirmed_operation_results");
};

// Load this trusted repository source with Function(source)() in Codex Code Mode.
return async function watch({
  tools, projectDir, doc, work, pageId, mode = "check",
  interval = 300, duration = 3600, once = false,
  onEvent = typeof notify === "function" ? notify : undefined,
}) {
  const target = typeof doc === "string" &&
    /^(https:\/\/[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.feishu\.cn)\/docx\/([A-Za-z0-9]+)(?:\?[^#\s\x00-\x1f\x7f]*)?$/i.exec(doc);
  const seconds = n => Number.isSafeInteger(n) && n > 0 && n * 1000 <= 2_147_483_647;
  const clean = value => typeof value === "string" && !!value && !/[\x00-\x1f\x7f]/.test(value);
  if (!target || !clean(doc) || !doc.slice(target[1].length).startsWith("/docx/") ||
      !clean(pageId) || /\s/.test(pageId) || !clean(projectDir) || !projectDir.startsWith("/") ||
      !clean(work) || !work.startsWith("/") || !["check", "push", "both"].includes(mode) ||
      !seconds(interval) || !seconds(duration) || typeof once !== "boolean" ||
      (onEvent !== undefined && typeof onEvent !== "function")) {
    throw Error("请核对仓库、私有工作目录、Pages ID、飞书 /docx/ 链接、同步模式和时长。");
  }
  const url = target[1].toLowerCase() + "/docx/" + target[2];
  const deadline = Date.now() + duration * 1000;
  const pollLimit = Math.ceil(duration / interval);
  const expired = () => Date.now() >= deadline;
  const quote = value => "'" + value.replace(/'/g, "'\\''") + "'";
  const stable = value => JSON.stringify(value, (_key, item) => (
    item && typeof item === "object" && !Array.isArray(item)
      ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item
  ));
  const failure = (reason, status = "error") =>
    Object.assign(Error("前台同步已停止，请核对当前状态。"), {reason, status});
  const emit = async summary => { if (onEvent) await onEvent(summary); };

  let project, workspace, temporary, snapshotPath, fingerprint, generation = 0;
  let polls = 0, last = {status: "stopped", revision_id: null, report: null};

  async function local(input, body) {
    const r = await tools.mcp__node_repl__js({
      title: "核对前台同步的私有文件",
      code: `{
        const fs = await import("node:fs/promises");
        const path = await import("node:path");
        const input = JSON.parse(${JSON.stringify(JSON.stringify(input))});
        const run = async () => { ${body} };
        nodeRepl.write(JSON.stringify(await run()));
      }`,
    });
    if (r.isError || !r.content?.[0]?.text) throw failure("local_file_error");
    return JSON.parse(r.content[0].text);
  }

  async function loadScript(name) {
    const r = await tools.exec_command({
      cmd: "cat skills/feishu-sync/" + name, workdir: project, max_output_tokens: 12000,
    });
    if (r.exit_code !== 0 || !r.output) throw failure("script_load_failed");
    return Function(r.output)();
  }

  async function livePage() {
    let r = await tools.mcp__codex_apps__chatgpt_space_read_page({page_id: pageId});
    if (r.structuredContent?.error?.code === "page_read_selection_required") {
      r = await tools.mcp__codex_apps__chatgpt_space_read_page({page_id: pageId, view: "full"});
    }
    const page = r.structuredContent;
    const {content, metadata} = page ?? {};
    if (r.isError || page?.error || page?.selection || page?.excerpt_selection || page?.block_excerpts ||
        (page?.view !== undefined && !["editing", "full"].includes(page.view)) ||
        (metadata?.stream_kind !== undefined && metadata.stream_kind !== "content") ||
        (metadata?.document_type !== undefined && metadata.document_type !== "page") ||
        (metadata?.page_id !== undefined && metadata.page_id !== pageId) ||
        content?.page_id !== pageId || typeof content.title !== "string" ||
        !Array.isArray(content.blocks) ||
        content.blocks.some(b => !b || !clean(b.id) || !clean(b.hash) || typeof b.markdown !== "string" ||
          !["markdown", "agent_instructions"].includes(b.kind)) ||
        new Set(content.blocks.map(b => b.id)).size !== content.blocks.length) {
      throw failure("page_read_unconfirmed");
    }
    return page;
  }

  function pageKey({content, metadata}) {
    return stable([
      content.title, content.title_hash, content.through_sequence, metadata?.current_sequence,
      content.blocks.map(({id, hash, kind, markdown, metadata}) => [id, hash, kind, markdown, metadata]),
    ]);
  }

  async function removeGeneration(version) {
    await local({temporary, version}, `
      await fs.rm(path.join(input.temporary, String(input.version)), {recursive: true, force: true});
      return true;
    `);
  }

  async function refresh(page, exportPage) {
    const key = pageKey(page);
    if (key === fingerprint) return;
    const oldGeneration = generation;
    const outDir = temporary + "/" + ++generation;
    const result = await exportPage({tools, pageId, outDir, projectDir: project, snapshot: page});
    if (result.source !== outDir + "/page.json") throw failure("snapshot_mismatch");
    snapshotPath = result.source;
    fingerprint = key;
    if (oldGeneration) await removeGeneration(oldGeneration);
  }

  const reportPath = () => workspace + "/changes.json";

  function commandFailure(value, action) {
    const message = typeof value === "string" ? value : value?.message ?? "";
    if (/approval|rejected by (?:user|policy|auto.review)|escalation.{0,30}denied|审批|拒绝授权/i.test(message)) {
      return failure("approval_denied_or_required");
    }
    if (/login|authentication|not authorized|insufficient (?:scope|permission)|需要登录|未登录|未授权|权限不足|CLI 退出码 3|飞书错误码 999916\d{2}/i.test(message)) {
      return failure("lark_login_or_permission");
    }
    if (action === "update" && message.includes("本轮写入时限已到，局部更新请求未发出。")) {
      return failure("deadline_elapsed", "review");
    }
    if (action && message.includes("新增或变更的交互图需要人工审阅")) {
      return failure("visualization_changed", "review");
    }
    return failure("command_failed");
  }

  async function cli(action, direction, previewToken) {
    const flags = action === "watch"
      ? ["--once", "--mode", direction]
      : ["--apply", "--automatic", "--preview-token", previewToken, "--deadline-ms", String(deadline)];
    const args = [action, snapshotPath, "--doc", url, "--work", workspace, ...flags];
    let r, output;
    try {
      r = await tools.exec_command({
        cmd: "uv run --locked --no-cache python -m feishu_sync " + args.map(quote).join(" "),
        workdir: project, yield_time_ms: 1000, max_output_tokens: 2500,
        sandbox_permissions: "require_escalated",
        justification: action === "watch"
          ? "是否允许本轮仅回读指定飞书文档并核对前台同步状态？"
          : "是否允许按已核准的增量预览更新指定飞书文档并回读验证？",
      });
      output = r.output ?? "";
      while (r.session_id != null) {
        r = await tools.write_stdin({session_id: r.session_id, chars: "", yield_time_ms: 5000, max_output_tokens: 2500});
        output += r.output ?? "";
      }
    } catch (error) {
      throw commandFailure(error);
    }
    if (r.exit_code !== 0) throw commandFailure(output, action);
    let result;
    try { result = JSON.parse(output); } catch { throw failure("invalid_command_summary"); }
    const allowed = action === "watch"
      ? ["unchanged", "review", "ready_to_push", "ready_to_backfill"] : ["confirmed"];
    if (!result || !allowed.includes(result.status) || !Number.isSafeInteger(result.revision_id) ||
        result.revision_id <= 0 || (action === "watch" && result.report !== reportPath())) {
      throw failure("command_not_confirmed");
    }
    const summary = {status: result.status, revision_id: result.revision_id, report: reportPath(),
      ...(typeof result.reason === "string" && /^[a-z_]+$/.test(result.reason) ? {reason: result.reason} : {})};
    if (result.status !== "ready_to_push") return {summary};
    if (typeof result.preview_token !== "string" || !/^[a-f0-9]{64}$/.test(result.preview_token)) {
      throw failure("preview_token_missing");
    }
    return {summary, previewToken: result.preview_token};
  }

  async function planFor(summary) {
    const plan = await local({report: reportPath(), url, pageId, revision: summary.revision_id}, `
      const {constants} = await import("node:fs");
      const file = await fs.open(input.report, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
      try {
        const info = await file.stat();
        if (!info.isFile() || info.mode & 0o077) return null;
        const report = JSON.parse(await file.readFile("utf8"));
        if (report.target !== input.url || report.source?.page_id !== input.pageId ||
            report.revision_id !== input.revision || report.status !== "remote_changed" ||
            report.pending_update !== false || !Array.isArray(report.backfill_plan)) return null;
        return report.backfill_plan.map(({block_id, expected_hash, old, new: replacement}) =>
          ({block_id, expected_hash, old, new: replacement}));
      } finally {
        await file.close();
      }
    `);
    if (!Array.isArray(plan) || !plan.length ||
        plan.some(item => !clean(item.block_id) || !clean(item.expected_hash) ||
          typeof item.old !== "string" || !item.old || typeof item.new !== "string" || item.new === item.old) ||
        new Set(plan.map(item => item.block_id)).size !== plan.length) {
      throw failure("invalid_backfill_plan");
    }
    return plan;
  }

  const review = (summary, reason) => ({...summary, status: "review", reason});
  const inTime = () => !expired();

  async function poll(exportPage, applyPage) {
    await refresh(await livePage(), exportPage);
    if (!inTime()) return {...last, status: "stopped", reason: "deadline_elapsed"};
    const {summary, previewToken} = await cli("watch", mode);
    last = summary;
    if (summary.status === "unchanged" || summary.status === "review") return summary;
    if (!inTime()) return review(summary, "deadline_elapsed");

    if (summary.status === "ready_to_push" && mode !== "check") {
      if (pageKey(await livePage()) !== fingerprint) return review(summary, "page_changed_after_preview");
      if (!inTime()) return review(summary, "deadline_elapsed");
      const {summary: applied} = await cli("update", undefined, previewToken);
      if (applied.revision_id <= summary.revision_id) return review(summary, "update_unconfirmed");
      return {...applied, status: "updated"};
    }
    if (summary.status !== "ready_to_backfill" || mode !== "both") {
      return review(summary, "unapproved_direction");
    }

    const plan = await planFor(summary);
    const {summary: rechecked} = await cli("watch", "both");
    last = rechecked;
    if (rechecked.status !== "ready_to_backfill" || rechecked.revision_id !== summary.revision_id ||
        stable(await planFor(rechecked)) !== stable(plan)) return review(rechecked, "backfill_plan_changed");
    const page = await livePage();
    const blocks = new Map(page.content.blocks.map(block => [block.id, block]));
    if (pageKey(page) !== fingerprint || plan.some(item => {
      const block = blocks.get(item.block_id);
      return block?.kind !== "markdown" || block.hash !== item.expected_hash || block.markdown !== item.old;
    })) return review(rechecked, "page_changed_after_preview");
    if (!inTime()) return review(rechecked, "deadline_elapsed");
    let applied;
    try { applied = await applyPage({tools, page, plan}); } catch { applied = {status: "unknown"}; }
    if (applied?.status === "unknown") {
      try {
        await refresh(await livePage(), exportPage);
        const {summary: verified} = await cli("watch", "check");
        return review(verified, "backfill_outcome_unknown");
      } catch (error) {
        return {...review(rechecked, "backfill_outcome_unknown"),
          verification: error?.reason ?? "readback_failed"};
      }
    }
    if (applied?.status !== "applied") return review(rechecked, "backfill_unconfirmed");

    const fresh = await livePage();
    const saved = new Map(fresh.content.blocks.map(block => [block.id, block.markdown]));
    if (plan.some(item => saved.get(item.block_id) !== item.new)) {
      return review(rechecked, "backfill_unconfirmed");
    }
    await refresh(fresh, exportPage);
    const {summary: verified} = await cli("watch", "check");
    if (verified.revision_id === rechecked.revision_id && (verified.status === "unchanged" ||
        (verified.status === "review" && verified.reason === "baseline_advanced"))) {
      return {status: "backfilled", revision_id: verified.revision_id, report: verified.report};
    }
    return review(verified, "backfill_unconfirmed");
  }

  try {
    // Warm a cold Node kernel with an idempotent read. Never retry a file mutation here.
    try { await local({}, "return nodeRepl.cwd;"); } catch { await local({}, "return nodeRepl.cwd;"); }
    ({project, workspace, temporary} = await local({projectDir, work}, `
      const project = await fs.realpath(input.projectDir);
      const workspace = await fs.realpath(input.work);
      const info = await fs.lstat(input.work);
      const config = await fs.readFile(path.join(project, "pyproject.toml"), "utf8");
      if (!info.isDirectory() || info.mode & 0o077 || !/^name = "feishu-sync"$/m.test(config) ||
          !(await fs.stat(path.join(project, "feishu_sync/__main__.py"))).isFile()) {
        throw Error("Unsupported workspace");
      }
      const temporary = await fs.mkdtemp(path.join(await fs.realpath("/tmp"), "feishu-pages-watch-"));
      return {project, workspace, temporary};
    `));
    const exportPage = await loadScript("export.js");
    const applyPage = mode === "both" ? await loadScript("patch.js") : undefined;
    while (polls === 0 || !expired()) {
      polls++;
      last = await poll(exportPage, applyPage);
      await emit(last);
      if (once || last.status === "review" || polls >= pollLimit ||
          Date.now() + interval * 1000 >= deadline) break;
      await new Promise(resolve => setTimeout(resolve, interval * 1000));
    }
    return {...last, polls};
  } catch (error) {
    last = {...last, status: error?.status === "review" ? "review" : "error",
      reason: error?.reason ?? "operation_not_confirmed"};
    await emit(last);
    return {...last, polls};
  } finally {
    if (temporary) {
      try {
        await local({temporary}, `
          await fs.rm(input.temporary, {recursive: true, force: true});
          return true;
        `);
      } catch { /* A private temporary snapshot may remain after cleanup fails. */ }
    }
  }
};

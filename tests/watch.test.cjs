const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const test = require("node:test");

const projectDir = path.resolve(__dirname, "..");
const pageId = "page_watch_fixture";
const doc = "https://tenant.feishu.cn/docx/TestDoc123";
const token = "a".repeat(64);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

async function fixture(t, onCommand, {coldKernel = false, uncertainPatch = false} = {}) {
  const work = await fs.realpath(await fs.mkdtemp("/tmp/feishu-watch-test-"));
  t.after(() => fs.rm(work, {recursive: true, force: true}));
  const report = path.join(work, "changes.json");
  const source = await fs.readFile(path.join(projectDir, "skills/feishu-sync/watch.js"), "utf8");
  const log = {reads: 0, exports: 0, commands: [], patches: [], waits: [], events: [], sessions: 0, warmups: 0};
  let now = 0, sequence = 1, markdown = "原始正文。", session;
  const replace = text => { markdown = text; sequence++; };
  const watch = Function("Date", "setTimeout", source)(
    {now: () => now},
    (fn, ms) => { log.waits.push(ms); now += ms; fn(); },
  );

  const tools = {
    async mcp__codex_apps__chatgpt_space_read_page(args) {
      assert.equal(args.page_id, pageId);
      log.reads++;
      return {structuredContent: {
        metadata: {page_id: pageId, stream_kind: "content", current_sequence: sequence},
        content: {page_id: pageId, title: "合成页", title_hash: "title-hash", schema_version: 2,
          through_sequence: sequence, blocks: [{id: "b1", hash: "hash-" + sequence, kind: "markdown", markdown}]},
      }};
    },
    async mcp__codex_apps__chatgpt_space_patch_page(request) {
      log.patches.push(request);
      const change = request.changes[0];
      assert.equal(request.page_id, pageId);
      assert.equal(change.expected_hash, "hash-" + sequence);
      assert.equal(change.replacements[0].old, markdown);
      replace(change.replacements[0].new);
      if (uncertainPatch) return {structuredContent: {commit_status: "unknown"}};
      return {structuredContent: {commit_status: "committed", operation_results: [{
        operation_index: 0, status: "applied", created_block_ids: [],
        affected_blocks: [{block_id: "b1", hash: "hash-" + sequence}],
      }]}};
    },
    async mcp__node_repl__js({code}) {
      if (code.includes("return nodeRepl.cwd;") && ++log.warmups === 1 && coldKernel) {
        return {isError: true, content: [{type: "text", text: "Kernel startup in progress"}]};
      }
      let output;
      await new AsyncFunction("nodeRepl", code)({cwd: projectDir, write(text) { output = text; }});
      return {content: [{type: "text", text: output}]};
    },
    async exec_command(options) {
      const {cmd, workdir, sandbox_permissions} = options;
      const script = /^cat (skills\/feishu-sync\/(?:export|patch)\.js)$/.exec(cmd);
      if (script) return {exit_code: 0, output: await fs.readFile(path.join(workdir, script[1]), "utf8")};
      if (cmd.startsWith("uv run --locked --no-cache python -c ")) {
        log.exports++;
        return {exit_code: 0, output: "[]"};
      }
      assert.ok(cmd.startsWith("uv run --locked --no-cache python -m feishu_sync "));
      assert.equal(sandbox_permissions, "require_escalated");
      assert.equal(workdir, projectDir);
      const [action, file, docFlag, target, workFlag, folder, ...flags] =
        [...cmd.matchAll(/'([^']*)'/g)].map(match => match[1]);
      assert.equal(docFlag, "--doc");
      assert.equal(target, doc);
      assert.equal(workFlag, "--work");
      assert.equal(folder, work);
      const snapshot = JSON.parse(await fs.readFile(file, "utf8")).content;
      const context = {action, file, flags, snapshot, report, replace, advance(ms) { now += ms; }};
      log.commands.push(context);
      const {split = false, error, ...result} = await onCommand(context);
      if (error) return {exit_code: 1, output: error};
      const output = JSON.stringify({revision_id: 7, report, ...result});
      if (!split) return {exit_code: 0, output};
      session = output.slice(13);
      return {session_id: 17, output: output.slice(0, 13)};
    },
    async write_stdin({session_id, chars}) {
      log.sessions++;
      assert.equal(session_id, 17);
      assert.equal(chars, "");
      return {exit_code: 0, output: session};
    },
  };
  const run = (options = {}, onEvent = () => {}) => watch({
    tools, projectDir, doc, work, pageId, duration: 11, interval: 4, ...options,
    onEvent(summary) { log.events.push(summary); onEvent(summary); },
  });
  return {run, log, replace};
}

test("reads live each round, exports only changed pages, and stops at the time limit", async t => {
  const {run, log, replace} = await fixture(t, async () => ({status: "unchanged"}), {coldKernel: true});
  const result = await run({}, () => {
    if (log.events.length === 2) replace("第三轮读取当前正文。");
  });
  assert.equal(result.status, "unchanged");
  assert.equal(result.polls, 3);
  assert.equal(log.reads, 3);
  assert.equal(log.exports, 2);
  assert.equal(log.warmups, 2);
  assert.deepEqual(log.waits, [4000, 4000]);
  assert.deepEqual(log.commands.map(c => c.flags), Array(3).fill(["--once", "--mode", "check"]));
  assert.equal(log.commands[0].file, log.commands[1].file);
  assert.notEqual(log.commands[1].file, log.commands[2].file);
  assert.equal(log.commands[2].snapshot.blocks[0].markdown, "第三轮读取当前正文。");
  await assert.rejects(fs.stat(path.dirname(path.dirname(log.commands[2].file))), {code: "ENOENT"});
});

test("a changed live Page invalidates an otherwise ready Feishu preview", async t => {
  const {run, log} = await fixture(t, async ({replace}) => {
    replace("预览之后的编辑。");
    return {status: "ready_to_push", preview_token: token};
  });
  const result = await run({mode: "push"});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "page_changed_after_preview");
  assert.equal(log.reads, 2);
  assert.deepEqual(log.commands.map(c => c.action), ["watch"]);
  assert.deepEqual(log.waits, []);
  assert.equal(log.events[0].preview_token, undefined);
});

test("a conflict stops immediately without a follow-up write or poll", async t => {
  const {run, log} = await fixture(t, async () => ({
    status: "review", reason: "conflict_pending_or_outside_changes",
  }));
  const result = await run({mode: "both"});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "conflict_pending_or_outside_changes");
  assert.equal(log.commands.length, 1);
  assert.deepEqual(log.waits, []);
  assert.deepEqual(log.patches, []);
});

test("passes the current preview token to an authorized update and waits for confirmation", async t => {
  const {run, log} = await fixture(t, async ({action, flags}) => {
    if (action === "watch") return {status: "ready_to_push", preview_token: token};
    assert.deepEqual(flags, ["--apply", "--automatic", "--preview-token", token, "--deadline-ms", "11000"]);
    return {status: "confirmed", revision_id: 8, split: true};
  });
  const result = await run({mode: "push", once: true});
  assert.equal(result.status, "updated");
  assert.equal(result.revision_id, 8);
  assert.equal(log.sessions, 1);
  assert.equal(log.patches.length, 0);
  assert.equal(log.events[0].preview_token, undefined);
});

function backfillReport(after) {
  return JSON.stringify({
    status: "remote_changed", target: doc, source: {page_id: pageId}, revision_id: 7,
    pending_update: false,
    backfill_plan: [{block_id: "b1", expected_hash: "hash-1", old: "原始正文。", new: after}],
  });
}

test("rechecks the target plan, patches Pages, and verifies convergence on a fresh export", async t => {
  const after = "飞书侧的更新。";
  const {run, log} = await fixture(t, async ({flags, snapshot, report}) => {
    if (flags[2] === "check") {
      assert.equal(snapshot.blocks[0].markdown, after);
      return {status: "review", reason: "baseline_advanced"};
    }
    await fs.writeFile(report, backfillReport(after), {mode: 0o600});
    return {status: "ready_to_backfill"};
  });
  const result = await run({mode: "both", once: true});
  assert.equal(result.status, "backfilled");
  assert.equal(result.reason, undefined);
  assert.equal(log.patches.length, 1);
  assert.equal(log.reads, 3);
  assert.equal(log.exports, 2);
  assert.deepEqual(log.commands.map(c => c.flags[2]), ["both", "both", "check"]);
  assert.deepEqual(log.patches[0].changes, [{
    block_id: "b1", expected_hash: "hash-1", replacements: [{old: "原始正文。", new: after}],
  }]);
});

test("a different remote plan at the same revision blocks a Pages write", async t => {
  let reads = 0;
  const {run, log} = await fixture(t, async ({report}) => {
    await fs.writeFile(report, backfillReport(++reads === 1 ? "初次回读。" : "再次回读。"), {mode: 0o600});
    return {status: "ready_to_backfill"};
  });
  const result = await run({mode: "both"});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "backfill_plan_changed");
  assert.equal(log.commands.length, 2);
  assert.equal(log.patches.length, 0);
});

test("even a single-round run cannot begin a write after its deadline", async t => {
  const {run, log} = await fixture(t, async ({advance}) => {
    advance(1_000);
    return {status: "ready_to_push", preview_token: token};
  });
  const result = await run({mode: "push", once: true, duration: 1});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "deadline_elapsed");
  assert.deepEqual(log.commands.map(c => c.action), ["watch"]);
});

test("an uncertain Pages save performs both readbacks and never replays the patch", async t => {
  const after = "飞书侧已经写回。";
  const {run, log} = await fixture(t, async ({flags, snapshot, report}) => {
    if (flags[2] === "check") {
      assert.equal(snapshot.blocks[0].markdown, after);
      return {status: "review", reason: "baseline_advanced"};
    }
    await fs.writeFile(report, backfillReport(after), {mode: 0o600});
    return {status: "ready_to_backfill"};
  }, {uncertainPatch: true});
  const result = await run({mode: "both"});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "backfill_outcome_unknown");
  assert.equal(log.patches.length, 1);
  assert.equal(log.reads, 3);
  assert.deepEqual(log.commands.map(c => c.flags[2]), ["both", "both", "check"]);
  assert.deepEqual(log.waits, []);
});

test("a new Feishu revision during post-patch verification requires review", async t => {
  const {run, log} = await fixture(t, async ({flags, report}) => {
    if (flags[2] === "check") return {status: "review", reason: "baseline_advanced", revision_id: 8};
    await fs.writeFile(report, backfillReport("飞书侧的更新。"), {mode: 0o600});
    return {status: "ready_to_backfill"};
  });
  const result = await run({mode: "both"});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "backfill_unconfirmed");
  assert.equal(log.patches.length, 1);
});

test("auth and approval errors are classified without re-running the failed command", async t => {
  for (const [error, reason] of [
    ["Automatic approval review rejected the command", "approval_denied_or_required"],
    ["飞书读取失败（CLI 退出码 3）。", "lark_login_or_permission"],
  ]) {
    const {run, log} = await fixture(t, async () => ({error}));
    const result = await run();
    assert.equal(result.status, "error");
    assert.equal(result.reason, reason);
    assert.equal(log.commands.length, 1);
    assert.deepEqual(log.waits, []);
  }
});

test("late update failures require an explicit unsent receipt to count as a deadline stop", async t => {
  for (const [error, status, reason] of [
    ["本轮写入时限已到，局部更新请求未发出。", "review", "deadline_elapsed"],
    ["写入后回读超时。", "error", "command_failed"],
  ]) {
    const {run, log} = await fixture(t, async ({action, advance}) => {
      if (action === "watch") return {status: "ready_to_push", preview_token: token};
      advance(1_000);
      return {error};
    });
    const result = await run({mode: "push", duration: 1});
    assert.equal(result.status, status);
    assert.equal(result.reason, reason);
    assert.equal(result.revision_id, 7);
    assert.deepEqual(log.commands.map(c => c.action), ["watch", "update"]);
    assert.deepEqual(log.waits, []);
  }
});

test("an automatic check stops for manual review when a visualization changed", async t => {
  const {run, log} = await fixture(t, async () => ({
    error: "Source block fixture: 新增或变更的交互图需要人工审阅。请手动预览并确认后再运行定时同步。",
  }));
  const result = await run({mode: "both"});
  assert.equal(result.status, "review");
  assert.equal(result.reason, "visualization_changed");
  assert.deepEqual(log.commands.map(c => c.action), ["watch"]);
  assert.deepEqual(log.patches, []);
});
